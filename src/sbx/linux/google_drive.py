"""Google Driveの操作（:class:`~sbx.linux.ports.Drive` の実装）

指示と仕様は ``drive.readonly`` で読み込む。報告と成果物は ``drive.file`` で、
自分で作成したフォルダーとファイルにだけ書き込む。

- ライブラリの処理は同期的なので、別のスレッドで実行する。その間もDiscordの投稿を受け取り、
  電源オフの指示に対応できる。同時に実行する処理は1つに限る
- アップロードは、再開できる方式で分割して行う
- 一時的なエラー（5xx、429、通信エラー）は再試行する
- 更新トークンが変わっていれば保存する（:class:`~sbx.linux.drive_auth.TokenKeeper`）

自分で作成したファイルは、作成時に付けた ``appProperties``（``sbx=1``）で判別する。
ファイルの内容は解釈しない。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final, TypeVar

from sbx.linux.config import DriveApiConfig
from sbx.linux.ports import DriveError, DriveFile

log = logging.getLogger(__name__)

FOLDER_MIME: Final = "application/vnd.google-apps.folder"
#: Googleドキュメントなどの形式。内容を直接ダウンロードできない
_GOOGLE_APPS: Final = "application/vnd.google-apps."
APP_PROPERTY: Final = {"sbx": "1"}
_MINE: Final = "appProperties has { key='sbx' and value='1' }"

T = TypeVar("T")

#: Googleが返すエラーの理由（``notFound`` など）。この形式に合わないものはログに出力しない
_REASON: Final = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")


def _describe(exc: Exception) -> str:
    """ログに出力する、例外の種類、HTTPのステータスコード、エラーの理由を返す。

    エラーの本文とURIにはファイルIDが含まれるため、出力しない。
    """
    text = type(exc).__name__
    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None)
    if status is None:
        return text
    text += f" {int(status)}"
    try:
        errors = json.loads(getattr(exc, "content", b""))["error"]["errors"]
        reason = errors[0]["reason"]
    except (ValueError, TypeError, KeyError, IndexError):
        return text
    if isinstance(reason, str) and _REASON.fullmatch(reason):
        text += f" {reason}"
    return text


def quote(value: str) -> str:
    """検索条件に含める文字列をエスケープする。"""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _media(path: Path, mime_type: str, chunk_bytes: int) -> Any:
    from googleapiclient.http import MediaFileUpload

    return MediaFileUpload(str(path), mimetype=mime_type, chunksize=chunk_bytes, resumable=True)


class GoogleDrive:
    """``service`` は ``googleapiclient`` のDrive API v3のクライアント（テストではモック）。"""

    def __init__(
        self,
        service: Any,
        config: DriveApiConfig,
        *,
        after_call: Callable[[], None] = lambda: None,
    ) -> None:
        self.service = service
        self.config = config
        self._after_call = after_call
        self._lock = asyncio.Lock()

    async def _call(self, what: str, work: Callable[[], T]) -> T:
        async with self._lock:
            try:
                return await asyncio.to_thread(work)
            except DriveError:
                raise
            except Exception as exc:
                # トークンやファイルIDを含む内容は出力しない
                raise DriveError(f"{what} failed: {_describe(exc)}") from exc
            finally:
                self._after_call()

    def _upload(self, request: Any) -> dict[str, Any]:
        response = None
        while response is None:
            _, response = request.next_chunk(num_retries=self.config.retries)
        return dict(response)

    # --- Drive ---

    async def read(self, file_id: str) -> DriveFile:
        def work() -> DriveFile:
            files = self.service.files()
            meta = files.get(
                fileId=file_id,
                fields="mimeType,md5Checksum,headRevisionId,parents,trashed",
                supportsAllDrives=True,
            ).execute(num_retries=self.config.retries)
            if str(meta.get("mimeType", "")).startswith(_GOOGLE_APPS):
                raise DriveError("a Google Docs file cannot be read as is")
            content = files.get_media(fileId=file_id, supportsAllDrives=True).execute(
                num_retries=self.config.retries
            )
            version = meta.get("md5Checksum") or meta.get("headRevisionId") or ""
            parents = frozenset() if meta.get("trashed") else frozenset(meta.get("parents") or ())
            return DriveFile(content=bytes(content), version=str(version), parents=parents)

        return await self._call("read", work)

    async def find(self, name: str, parent: str | None, *, folder: bool) -> str | None:
        kind = "=" if folder else "!="
        query = (
            f"name = {quote(name)} and {quote(parent or 'root')} in parents and trashed = false"
            f" and mimeType {kind} '{FOLDER_MIME}' and {_MINE}"
        )

        def work() -> str | None:
            found = (
                self.service.files()
                .list(
                    q=query,
                    spaces="drive",
                    orderBy="createdTime",
                    pageSize=1,
                    fields="files(id)",
                )
                .execute(num_retries=self.config.retries)
            )
            files = found.get("files") or []
            return str(files[0]["id"]) if files else None

        return await self._call("find", work)

    async def create_folder(self, name: str, parent: str | None) -> str:
        body = {
            "name": name,
            "mimeType": FOLDER_MIME,
            "parents": [parent or "root"],
            "appProperties": dict(APP_PROPERTY),
        }

        def work() -> str:
            made = (
                self.service.files()
                .create(body=body, fields="id")
                .execute(num_retries=self.config.retries)
            )
            return str(made["id"])

        return await self._call("create_folder", work)

    async def create_file(self, name: str, parent: str, path: Path, mime_type: str) -> str:
        body = {"name": name, "parents": [parent], "appProperties": dict(APP_PROPERTY)}

        def work() -> str:
            media = _media(path, mime_type, self.config.upload_chunk_bytes)
            try:
                request = self.service.files().create(body=body, media_body=media, fields="id")
                return str(self._upload(request)["id"])
            finally:
                media.stream().close()

        return await self._call("create_file", work)

    async def update_file(self, file_id: str, path: Path, mime_type: str) -> None:
        def work() -> None:
            media = _media(path, mime_type, self.config.upload_chunk_bytes)
            try:
                request = self.service.files().update(fileId=file_id, media_body=media, fields="id")
                self._upload(request)
            finally:
                media.stream().close()

        await self._call("update_file", work)

    async def used_bytes(self) -> int:
        def work() -> int:
            about = (
                self.service.about()
                .get(fields="storageQuota(usage)")
                .execute(num_retries=self.config.retries)
            )
            try:
                return int(about["storageQuota"]["usage"])
            except (KeyError, TypeError, ValueError):
                raise DriveError("storage usage is missing") from None

        return await self._call("used_bytes", work)

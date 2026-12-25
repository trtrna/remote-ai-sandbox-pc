"""Google Driveの操作のテスト（sbx.linux.google_drive）

``googleapiclient`` のクライアントをモックに置き換え、要求の内容と応答の処理を確認する。
"""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("googleapiclient")

import httplib2
from googleapiclient.errors import HttpError

from sbx.linux import google_drive as gd
from sbx.linux.config import DriveApiConfig
from sbx.linux.ports import DriveError, DriveFile

CONFIG = DriveApiConfig(upload_chunk_bytes=256 * 1024, retries=3, http_timeout=timedelta(seconds=9))
FOLDER = "application/vnd.google-apps.folder"


def http_error(status: int) -> HttpError:
    return HttpError(httplib2.Response({"status": status}), b"fake error")


class FakeRequest:
    def __init__(self, service: FakeService, kind: str, kwargs: dict[str, Any], result: Any):
        self.service = service
        self.kind = kind
        self.kwargs = kwargs
        self.result = result
        self.chunks_left = 2

    def _record(self, num_retries: int) -> None:
        self.service.calls.append((self.kind, self.kwargs, num_retries))
        self.service.threads.append(threading.get_ident())
        failure = self.service.fail.get(self.kind)
        if failure is not None:
            raise failure

    def execute(self, num_retries: int = 0) -> Any:
        self._record(num_retries)
        return self.result

    def next_chunk(self, num_retries: int = 0) -> tuple[Any, Any]:
        self._record(num_retries)
        self.chunks_left -= 1
        if self.chunks_left > 0:
            return object(), None
        return None, self.result


class FakeFiles:
    def __init__(self, service: FakeService) -> None:
        self.service = service

    def get(self, **kwargs: Any) -> FakeRequest:
        return FakeRequest(self.service, "get", kwargs, self.service.metadata)

    def get_media(self, **kwargs: Any) -> FakeRequest:
        return FakeRequest(self.service, "get_media", kwargs, self.service.content)

    def list(self, **kwargs: Any) -> FakeRequest:
        return FakeRequest(self.service, "list", kwargs, {"files": self.service.found})

    def create(self, **kwargs: Any) -> FakeRequest:
        return FakeRequest(self.service, "create", kwargs, {"id": "fake-new-id"})

    def update(self, **kwargs: Any) -> FakeRequest:
        return FakeRequest(self.service, "update", kwargs, {"id": kwargs["fileId"]})


class FakeAbout:
    def __init__(self, service: FakeService) -> None:
        self.service = service

    def get(self, **kwargs: Any) -> FakeRequest:
        return FakeRequest(self.service, "about", kwargs, self.service.about_result)


class FakeService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], int]] = []
        self.threads: list[int] = []
        self.fail: dict[str, Exception] = {}
        self.metadata: dict[str, Any] = {
            "mimeType": "text/markdown",
            "md5Checksum": "fake-md5",
            "parents": ["fake-folder"],
        }
        self.content = b"# fake instruction\n"
        self.found: list[dict[str, str]] = []
        self.about_result: dict[str, Any] = {"storageQuota": {"usage": "12345"}}

    def files(self) -> FakeFiles:
        return FakeFiles(self)

    def about(self) -> FakeAbout:
        return FakeAbout(self)


class CountingKeeper:
    def __init__(self) -> None:
        self.kept = 0

    def __call__(self) -> None:
        self.kept += 1


def make(service: FakeService | None = None) -> tuple[gd.GoogleDrive, FakeService, CountingKeeper]:
    service = service or FakeService()
    keeper = CountingKeeper()
    return gd.GoogleDrive(service, CONFIG, after_call=keeper), service, keeper


def names(service: FakeService) -> list[str]:
    return [kind for kind, _, _ in service.calls]


# --- 読む ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_returns_content_and_md5_as_version() -> None:
    drive, service, _ = make()
    got = await drive.read("fake-instruction-id")
    assert got == DriveFile(
        content=b"# fake instruction\n", version="fake-md5", parents=frozenset({"fake-folder"})
    )
    assert names(service) == ["get", "get_media"]
    for _, kwargs, retries in service.calls:
        assert kwargs["fileId"] == "fake-instruction-id"
        # メインのアカウントから共有されたファイルを読み込む
        assert kwargs["supportsAllDrives"] is True
        assert retries == 3


@pytest.mark.asyncio
async def test_read_uses_head_revision_when_there_is_no_md5() -> None:
    service = FakeService()
    service.metadata = {"mimeType": "text/markdown", "headRevisionId": "fake-rev"}
    drive, _, _ = make(service)
    assert (await drive.read("fake-id")).version == "fake-rev"


@pytest.mark.asyncio
async def test_read_without_any_version_gives_an_empty_version() -> None:
    """``ai_task`` は、版を取得できない場合に一時的なエラーとして拒否する。"""
    service = FakeService()
    service.metadata = {"mimeType": "text/markdown"}
    drive, _, _ = make(service)
    assert (await drive.read("fake-id")).version == ""


@pytest.mark.asyncio
async def test_google_docs_format_cannot_be_read() -> None:
    """指示と仕様はテキストファイルに限る。Googleドキュメントは内容を直接ダウンロードできない。"""
    service = FakeService()
    service.metadata = {"mimeType": "application/vnd.google-apps.document"}
    drive, _, _ = make(service)
    with pytest.raises(DriveError):
        await drive.read("fake-id")
    assert names(service) == ["get"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [http_error(404), http_error(500), OSError("fake"), TimeoutError()]
)
async def test_failures_become_drive_errors(failure: Exception) -> None:
    service = FakeService()
    service.fail["get"] = failure
    drive, _, keeper = make(service)
    with pytest.raises(DriveError):
        await drive.read("fake-id")
    # 失敗しても、新しい更新トークンがあれば書き戻す
    assert keeper.kept == 1


@pytest.mark.asyncio
async def test_http_error_message_has_status_and_reason_but_not_the_file_id() -> None:
    """原因を調べられるように、HTTPのステータスコードとエラーの理由をログに出力する。

    ファイルIDを含む、エラーの本文とURIは出力しない。
    """
    body = (
        b'{"error":{"code":404,"message":"File not found: secret-file-id.",'
        b'"errors":[{"reason":"notFound","message":"File not found: secret-file-id."}]}}'
    )
    failure = HttpError(
        httplib2.Response({"status": 404}),
        body,
        uri="https://www.googleapis.com/drive/v3/files/secret-file-id",
    )
    service = FakeService()
    service.fail["get"] = failure
    drive, _, _ = make(service)
    with pytest.raises(DriveError) as caught:
        await drive.read("secret-file-id")
    message = str(caught.value)
    assert "HttpError" in message
    assert "404" in message
    assert "notFound" in message
    assert "secret-file-id" not in message


@pytest.mark.asyncio
async def test_http_error_without_a_json_body_still_has_the_status() -> None:
    service = FakeService()
    service.fail["get"] = http_error(503)
    drive, _, _ = make(service)
    with pytest.raises(DriveError) as caught:
        await drive.read("fake-id")
    assert "503" in str(caught.value)


@pytest.mark.asyncio
async def test_odd_reason_is_not_copied_into_the_message() -> None:
    """理由の名前は英数字だけのときに出す。それ以外は出さない。"""
    body = b'{"error":{"errors":[{"reason":"not found: secret-file-id"}]}}'
    service = FakeService()
    service.fail["get"] = HttpError(httplib2.Response({"status": 404}), body)
    drive, _, _ = make(service)
    with pytest.raises(DriveError) as caught:
        await drive.read("fake-id")
    assert "404" in str(caught.value)
    assert "secret-file-id" not in str(caught.value)


@pytest.mark.asyncio
async def test_calls_run_outside_the_event_loop_thread() -> None:
    drive, service, _ = make()
    await drive.read("fake-id")
    assert threading.get_ident() not in service.threads


@pytest.mark.asyncio
async def test_read_asks_for_parents_and_trashed() -> None:
    """許可したフォルダーの直下にあるかどうかを、親フォルダーで判断する。"""
    drive, service, _ = make()
    await drive.read("fake-id")
    fields = set(service.calls[0][1]["fields"].split(","))
    assert {"parents", "trashed"} <= fields


@pytest.mark.asyncio
async def test_read_without_parents_gives_no_parents() -> None:
    service = FakeService()
    service.metadata = {"mimeType": "text/markdown", "md5Checksum": "fake-md5"}
    drive, _, _ = make(service)
    assert (await drive.read("fake-id")).parents == frozenset()


@pytest.mark.asyncio
async def test_trashed_file_has_no_allowed_parents() -> None:
    """ゴミ箱のファイルは、元のフォルダーが残っていても許可したフォルダーにあるとみなさない。"""
    service = FakeService()
    service.metadata = {
        "mimeType": "text/markdown",
        "md5Checksum": "fake-md5",
        "parents": ["fake-folder"],
        "trashed": True,
    }
    drive, _, _ = make(service)
    assert (await drive.read("fake-id")).parents == frozenset()


# --- 探す ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_find_looks_only_at_what_this_program_made() -> None:
    service = FakeService()
    service.found = [{"id": "fake-folder-id"}]
    drive, _, _ = make(service)
    assert await drive.find("sbx-reports", None, folder=True) == "fake-folder-id"
    (kind, kwargs, retries) = service.calls[0]
    assert kind == "list" and retries == 3
    assert kwargs["q"] == (
        "name = 'sbx-reports' and 'root' in parents and trashed = false"
        f" and mimeType = '{FOLDER}'"
        " and appProperties has { key='sbx' and value='1' }"
    )
    # いくつもあれば一番古いもの
    assert kwargs["orderBy"] == "createdTime"
    assert kwargs["pageSize"] == 1
    assert kwargs["spaces"] == "drive"


@pytest.mark.asyncio
async def test_find_file_in_a_folder_quotes_the_name() -> None:
    drive, service, _ = make()
    assert await drive.find("it's \\ ok.md", "fake-parent", folder=False) is None
    q = service.calls[0][1]["q"]
    assert q.startswith("name = 'it\\'s \\\\ ok.md' and 'fake-parent' in parents")
    assert f"mimeType != '{FOLDER}'" in q


# --- 作成とアップロード ---


@pytest.mark.asyncio
async def test_create_folder_marks_it_as_made_by_this_program() -> None:
    drive, service, _ = make()
    assert await drive.create_folder("t-20261206-0001", "fake-parent") == "fake-new-id"
    kind, kwargs, _ = service.calls[0]
    assert kind == "create"
    assert kwargs["body"] == {
        "name": "t-20261206-0001",
        "mimeType": FOLDER,
        "parents": ["fake-parent"],
        "appProperties": {"sbx": "1"},
    }
    assert kwargs["fields"] == "id"


@pytest.mark.asyncio
async def test_create_folder_at_the_top() -> None:
    drive, service, _ = make()
    await drive.create_folder("sbx-reports", None)
    assert service.calls[0][1]["body"]["parents"] == ["root"]


@pytest.mark.asyncio
async def test_create_file_uploads_in_resumable_chunks(tmp_path: Path) -> None:
    path = tmp_path / "project.zip"
    path.write_bytes(b"fake zip")
    drive, service, keeper = make()
    assert await drive.create_file("project.zip", "fake-folder", path, "application/zip") == (
        "fake-new-id"
    )
    assert names(service) == ["create", "create"]  # next_chunk を終わるまで呼ぶ
    kwargs = service.calls[0][1]
    assert kwargs["body"] == {
        "name": "project.zip",
        "parents": ["fake-folder"],
        "appProperties": {"sbx": "1"},
    }
    media = kwargs["media_body"]
    assert media.resumable() is True
    assert media.chunksize() == 256 * 1024
    assert media.mimetype() == "application/zip"
    assert all(retries == 3 for _, _, retries in service.calls)
    assert keeper.kept == 1


@pytest.mark.asyncio
async def test_update_file_replaces_the_content(tmp_path: Path) -> None:
    path = tmp_path / "t-1.md"
    path.write_text("# 作業完了\n", encoding="utf-8")
    drive, service, _ = make()
    await drive.update_file("fake-file-id", path, "text/markdown")
    kind, kwargs, _ = service.calls[0]
    assert kind == "update"
    assert kwargs["fileId"] == "fake-file-id"
    assert kwargs["media_body"].resumable() is True


@pytest.mark.asyncio
async def test_missing_upload_file_is_a_drive_error(tmp_path: Path) -> None:
    drive, _, _ = make()
    with pytest.raises(DriveError):
        await drive.create_file("x", "fake-folder", tmp_path / "missing", "text/plain")


# --- 使用量 ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_used_bytes_reads_the_storage_quota() -> None:
    drive, service, _ = make()
    assert await drive.used_bytes() == 12345
    assert service.calls[0][1]["fields"] == "storageQuota(usage)"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [{}, {"storageQuota": {}}, {"storageQuota": {"usage": "x"}}])
async def test_unreadable_usage_is_a_drive_error(answer: dict[str, Any]) -> None:
    service = FakeService()
    service.about_result = answer
    drive, _, _ = make(service)
    with pytest.raises(DriveError):
        await drive.used_bytes()

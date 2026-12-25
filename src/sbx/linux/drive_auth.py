"""Google Driveの認証情報の管理

- OAuthクライアント：Google CloudからダウンロードしたJSONファイルをそのまま使う。
  ``LoadCredential=`` で ``supervisor.service`` にだけ渡す
- 更新トークン：``/var/lib/supervisor/drive-token.json``（0600）に保存する。
  新しいトークンを受け取った場合は書き換える

最初の認証は ``sbx-drive-login``（:mod:`sbx.linux.drive_login`）で行う。

更新トークンのファイルには、OAuthクライアントのシークレットを含めない。
認証情報の内容は、ログにも例外にも出力しない。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol

log = logging.getLogger(__name__)

SCOPES: Final = (
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/drive.file",
)
#: ``LoadCredential=`` で渡すファイルの名前（認証情報そのものではない）
CLIENT_CREDENTIAL: Final = "google-oauth-client"
#: 認証に使用するURL（これ以外の接続先は使用しない）
TOKEN_URI: Final = "https://oauth2.googleapis.com/token"  # noqa: S105
AUTH_URI: Final = "https://accounts.google.com/o/oauth2/auth"
TOKEN_FORMAT_VERSION: Final = 1
MAX_TOKEN_FILE_BYTES: Final = 4096

_READ_FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_WRITE_FLAGS: Final = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


class DriveAuthError(RuntimeError):
    """認証情報を読み込めないか、形式が正しくない（内容は出力しない）。"""


@dataclass(frozen=True)
class OAuthClient:
    client_id: str
    client_secret: str
    token_uri: str
    #: ダウンロードしたJSONの内容（``{"installed": {...}}``）
    config: dict[str, Any]


def _text(section: dict[str, Any], key: str) -> str:
    value = section.get(key)
    if not isinstance(value, str) or not value:
        raise DriveAuthError(f"OAuth client has no {key}")
    return value


def parse_client(data: bytes) -> OAuthClient:
    """OAuthクライアントのJSONを読み込む。デスクトップアプリ用の形式だけに対応する。"""
    try:
        parsed = json.loads(data)
    except (UnicodeDecodeError, ValueError):
        raise DriveAuthError("OAuth client is not JSON") from None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("installed"), dict):
        raise DriveAuthError("OAuth client must be a desktop app client (installed)")
    installed = parsed["installed"]
    client_id = _text(installed, "client_id")
    client_secret = _text(installed, "client_secret")
    if installed.get("token_uri") != TOKEN_URI:
        raise DriveAuthError("OAuth client has an unexpected token_uri")
    if installed.get("auth_uri") != AUTH_URI:
        raise DriveAuthError("OAuth client has an unexpected auth_uri")
    return OAuthClient(
        client_id=client_id, client_secret=client_secret, token_uri=TOKEN_URI, config=parsed
    )


# --- 更新トークンのファイル ---


def load_refresh_token(path: Path) -> str:
    """``drive-token.json`` から更新トークンを読み込む。シンボリックリンクはたどらない。"""
    try:
        fd = os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        raise DriveAuthError(f"{path} does not exist: run sbx-drive-login first") from None
    except OSError as exc:
        raise DriveAuthError(f"cannot open {path}: {type(exc).__name__}") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise DriveAuthError(f"{path} is not a regular file")
        body = os.read(fd, MAX_TOKEN_FILE_BYTES + 1)
    finally:
        os.close(fd)
    if len(body) > MAX_TOKEN_FILE_BYTES:
        raise DriveAuthError(f"{path} is too long")
    try:
        data = json.loads(body)
    except (UnicodeDecodeError, ValueError):
        raise DriveAuthError(f"{path} is not JSON") from None
    if not isinstance(data, dict) or data.get("v") != TOKEN_FORMAT_VERSION:
        raise DriveAuthError(f"{path} has an unknown format")
    token = data.get("refresh_token")
    if not isinstance(token, str) or not token:
        raise DriveAuthError(f"{path} has no refresh token")
    scopes = data.get("scopes")
    if not isinstance(scopes, list) or not set(SCOPES) <= set(scopes):
        raise DriveAuthError(f"{path} lacks a scope: run sbx-drive-login again")
    return token


def save_refresh_token(path: Path, refresh_token: str) -> None:
    """更新トークンを0600の権限で保存する。一時ファイルに書き込んでから置き換える。"""
    try:
        current = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(current.st_mode):
            raise DriveAuthError(f"{path} is not a regular file")
    body = json.dumps(
        {"v": TOKEN_FORMAT_VERSION, "refresh_token": refresh_token, "scopes": list(SCOPES)},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    temp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        fd = os.open(temp, _WRITE_FLAGS, 0o600)
    except OSError as exc:
        raise DriveAuthError(f"cannot write {path}: {type(exc).__name__}") from None
    try:
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, body)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise DriveAuthError(f"cannot write {path}: {type(exc).__name__}") from None
    dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class _HasRefreshToken(Protocol):
    refresh_token: str | None


class TokenKeeper:
    """Google Driveを利用した後、更新トークンが変わっていれば保存する。"""

    def __init__(self, path: Path, credentials: _HasRefreshToken, *, saved: str) -> None:
        self.path = path
        self.credentials = credentials
        self.saved = saved

    def keep(self) -> None:
        current = self.credentials.refresh_token
        if not current or current == self.saved:
            return
        try:
            save_refresh_token(self.path, current)
        except DriveAuthError:
            # 保存に失敗しても作業は続ける。次に利用したときに、もう一度保存する
            log.exception("could not write back the new refresh token")
            return
        self.saved = current
        log.info("wrote back a new refresh token")


# --- Googleのライブラリ ---


def credentials(client: OAuthClient, refresh_token: str) -> Any:
    """OAuthクライアントと更新トークンから、``google-auth`` の認証情報を作成する。

    アクセストークンは保存せず、起動のたびに取得する。
    """
    from google.oauth2.credentials import Credentials

    return Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=client.token_uri,
        client_id=client.client_id,
        client_secret=client.client_secret,
        scopes=list(SCOPES),
    )


def build_service(creds: Any, *, http_timeout: float) -> Any:
    """Drive API v3のクライアントを作成する。APIの定義は、ライブラリに含まれるものを使う。"""
    import google_auth_httplib2
    import httplib2
    from googleapiclient.discovery import build

    http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=http_timeout))
    return build("drive", "v3", http=http, cache_discovery=False, static_discovery=True)

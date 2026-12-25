"""Google Driveの認証のテスト（sbx.linux.drive_auth、sbx.linux.drive_login）"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from sbx.linux import drive_auth as da
from sbx.linux import drive_login as dl

FAKE_CLIENT: dict[str, Any] = {
    "installed": {
        "client_id": "fake-client-id.apps.googleusercontent.com",
        "project_id": "fake-project",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
        "client_secret": "fake-client-secret",
        "redirect_uris": ["http://localhost"],
    }
}
FAKE_REFRESH = "fake-refresh-token"


def client_bytes(**changes: Any) -> bytes:
    data = json.loads(json.dumps(FAKE_CLIENT))
    data["installed"].update(changes)
    return json.dumps(data, indent=2).encode()


# --- OAuthクライアント ------------------------------------------------------------------------


def test_scopes_are_drive_readonly_and_drive_file() -> None:
    assert set(da.SCOPES) == {
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/drive.file",
    }


def test_credential_names_follow_the_decision() -> None:
    assert da.CLIENT_CREDENTIAL == "google-oauth-client"


def test_downloaded_client_file_is_read_as_is() -> None:
    client = da.parse_client(client_bytes())
    assert client.client_id == "fake-client-id.apps.googleusercontent.com"
    assert client.client_secret == "fake-client-secret"
    assert client.token_uri == "https://oauth2.googleapis.com/token"
    assert client.config == FAKE_CLIENT


@pytest.mark.parametrize(
    "data",
    [
        b"not json",
        b"[]",
        json.dumps({"web": FAKE_CLIENT["installed"]}).encode(),
        client_bytes(client_id=""),
        client_bytes(client_secret=1),
        # 文書にない通信先に更新トークンを送らない
        client_bytes(token_uri="https://example.com/token"),
        client_bytes(auth_uri="https://example.com/auth"),
    ],
)
def test_wrong_client_file_is_refused_without_its_content(data: bytes) -> None:
    with pytest.raises(da.DriveAuthError) as caught:
        da.parse_client(data)
    assert "fake-client-secret" not in str(caught.value)


# --- 更新トークンのファイル ----------------------------------------------------------------------


def test_refresh_token_is_saved_privately_and_read_back(tmp_path: Path) -> None:
    path = tmp_path / "drive-token.json"
    da.save_refresh_token(path, FAKE_REFRESH)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    data = json.loads(path.read_text(encoding="utf-8"))
    # クライアントのシークレットは書かない（credentials/ にだけ置く）
    assert data == {"v": 1, "refresh_token": FAKE_REFRESH, "scopes": list(da.SCOPES)}
    assert da.load_refresh_token(path) == FAKE_REFRESH
    assert [p.name for p in tmp_path.iterdir()] == ["drive-token.json"]


def test_saving_replaces_the_old_token(tmp_path: Path) -> None:
    path = tmp_path / "drive-token.json"
    da.save_refresh_token(path, FAKE_REFRESH)
    da.save_refresh_token(path, "fake-refresh-token-2")
    assert da.load_refresh_token(path) == "fake-refresh-token-2"
    assert [p.name for p in tmp_path.iterdir()] == ["drive-token.json"]


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        json.dumps({"v": 2, "refresh_token": FAKE_REFRESH, "scopes": list(da.SCOPES)}).encode(),
        json.dumps({"v": 1, "refresh_token": "", "scopes": list(da.SCOPES)}).encode(),
        json.dumps({"v": 1, "refresh_token": FAKE_REFRESH, "scopes": [da.SCOPES[0]]}).encode(),
        b"x" * 5000,
    ],
)
def test_broken_token_file_is_refused_without_the_token(tmp_path: Path, body: bytes) -> None:
    path = tmp_path / "drive-token.json"
    path.write_bytes(body)
    with pytest.raises(da.DriveAuthError) as caught:
        da.load_refresh_token(path)
    assert FAKE_REFRESH not in str(caught.value)


def test_missing_token_file_says_to_run_drive_login(tmp_path: Path) -> None:
    with pytest.raises(da.DriveAuthError, match="sbx-drive-login"):
        da.load_refresh_token(tmp_path / "drive-token.json")


def test_token_file_link_is_not_followed(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    da.save_refresh_token(real, FAKE_REFRESH)
    os.symlink(real, tmp_path / "drive-token.json")
    with pytest.raises(da.DriveAuthError):
        da.load_refresh_token(tmp_path / "drive-token.json")
    with pytest.raises(da.DriveAuthError):
        da.save_refresh_token(tmp_path / "drive-token.json", FAKE_REFRESH)


# --- 更新トークンが書き換わったら書き戻す -----------------------------------------------------


@dataclass
class FakeCredentials:
    refresh_token: str | None


def test_keeper_writes_back_only_a_new_refresh_token(tmp_path: Path) -> None:
    path = tmp_path / "drive-token.json"
    da.save_refresh_token(path, FAKE_REFRESH)
    creds = FakeCredentials(FAKE_REFRESH)
    keeper = da.TokenKeeper(path, creds, saved=FAKE_REFRESH)

    before = path.stat().st_mtime_ns
    keeper.keep()
    assert path.stat().st_mtime_ns == before

    creds.refresh_token = "fake-refresh-token-2"
    keeper.keep()
    assert da.load_refresh_token(path) == "fake-refresh-token-2"


def test_keeper_does_not_fail_the_drive_call_when_it_cannot_write(tmp_path: Path) -> None:
    creds = FakeCredentials("fake-refresh-token-2")
    keeper = da.TokenKeeper(tmp_path / "missing" / "drive-token.json", creds, saved=FAKE_REFRESH)
    keeper.keep()  # ログに出して続ける（次に書けたときに書く）
    assert keeper.saved == FAKE_REFRESH


def test_credentials_combine_client_and_refresh_token() -> None:
    pytest.importorskip("google.oauth2.credentials")
    creds = da.credentials(da.parse_client(client_bytes()), FAKE_REFRESH)
    assert creds.refresh_token == FAKE_REFRESH
    assert creds.client_id == "fake-client-id.apps.googleusercontent.com"
    assert creds.token_uri == "https://oauth2.googleapis.com/token"
    assert tuple(creds.scopes) == da.SCOPES


def test_service_is_built_without_fetching_the_discovery_document() -> None:
    pytest.importorskip("googleapiclient")
    creds = da.credentials(da.parse_client(client_bytes()), FAKE_REFRESH)
    service = da.build_service(creds, http_timeout=12.0)
    assert hasattr(service, "files") and hasattr(service, "about")


# --- 最初の同意（sbx-drive-login） ----------------------------------------------------------------


@dataclass
class FakeFlowResult:
    refresh_token: str | None
    granted_scopes: list[str] | None = field(default_factory=lambda: list(da.SCOPES))


class FakeFlow:
    def __init__(self, result: FakeFlowResult) -> None:
        self.result = result
        self.calls: list[tuple[dict[str, Any], tuple[str, ...]]] = []

    def __call__(self, config: dict[str, Any], scopes: tuple[str, ...]) -> FakeFlowResult:
        self.calls.append((config, scopes))
        return self.result


def test_login_saves_the_refresh_token(tmp_path: Path) -> None:
    path = tmp_path / "drive-token.json"
    flow = FakeFlow(FakeFlowResult(FAKE_REFRESH))
    dl.login(da.parse_client(client_bytes()), path, flow)
    assert flow.calls == [(FAKE_CLIENT, da.SCOPES)]
    assert da.load_refresh_token(path) == FAKE_REFRESH
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "result",
    [
        FakeFlowResult(None),
        FakeFlowResult(FAKE_REFRESH, granted_scopes=[da.SCOPES[0]]),
    ],
)
def test_login_without_both_scopes_or_refresh_token_is_refused(
    tmp_path: Path, result: FakeFlowResult
) -> None:
    """片方の範囲だけで同意されると、読めない・書けないまま動いてしまう。"""
    path = tmp_path / "drive-token.json"
    with pytest.raises(da.DriveAuthError):
        dl.login(da.parse_client(client_bytes()), path, FakeFlow(result))
    assert not path.exists()


def test_login_reads_the_client_from_load_credential(tmp_path: Path) -> None:
    creds_dir = tmp_path / "creds"
    creds_dir.mkdir()
    (creds_dir / da.CLIENT_CREDENTIAL).write_bytes(client_bytes())
    path = tmp_path / "drive-token.json"
    flow = FakeFlow(FakeFlowResult(FAKE_REFRESH))
    code = dl.main(
        ["--token", str(path)],
        environ={"CREDENTIALS_DIRECTORY": str(creds_dir)},
        run_flow=flow,
    )
    assert code == 0
    assert da.load_refresh_token(path) == FAKE_REFRESH


def test_login_default_token_path_is_under_var_lib_supervisor() -> None:
    assert dl.parse_args([]).token == Path("/var/lib/supervisor/drive-token.json")

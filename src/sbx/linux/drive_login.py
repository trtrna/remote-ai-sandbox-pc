"""Google Driveの認証を行い、更新トークンを保存する（``sbx-drive-login``）。

作業用Linuxの画面で、管理者が ``supervisor`` ユーザーとして実行する。OAuthクライアントは、
``supervisor.service`` と同じ ``LoadCredential=`` で受け取る::

    sudo systemd-run --pty --wait --collect --uid=supervisor \\
        -p LoadCredential=google-oauth-client:/etc/supervisor/credentials/google-oauth-client \\
        /opt/supervisor/venv/bin/sbx-drive-login

表示されたURLを同じPCのブラウザで開き、サブのアカウントで ``drive.readonly`` と
``drive.file`` の両方を許可する。認証の結果は ``localhost`` で受け取る。
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Protocol

from sbx.common.credentials import CredentialError, read_credential_bytes
from sbx.linux.drive_auth import (
    CLIENT_CREDENTIAL,
    SCOPES,
    DriveAuthError,
    OAuthClient,
    parse_client,
    save_refresh_token,
)

log = logging.getLogger(__name__)

DEFAULT_TOKEN: Final = Path("/var/lib/supervisor/drive-token.json")


class FlowResult(Protocol):
    refresh_token: str | None
    granted_scopes: list[str] | None


RunFlow = Callable[[dict[str, Any], tuple[str, ...]], FlowResult]


def run_local_flow(config: dict[str, Any], scopes: tuple[str, ...]) -> FlowResult:
    """認証用のURLを表示し、結果を ``localhost`` で受け取る。ブラウザは自動では開かない。"""
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_config(config, scopes=list(scopes))
    creds: FlowResult = flow.run_local_server(
        host="localhost",
        bind_addr="127.0.0.1",
        port=0,
        open_browser=False,
        authorization_prompt_message=(
            "次のURLをこのPCのブラウザで開き、サブのアカウントで許可してください：\n{url}"
        ),
        success_message="認証が完了しました。このタブを閉じてください。",
        # 2回目以降の認証でも、更新トークンを受け取る
        access_type="offline",
        prompt="consent",
    )
    return creds


def login(client: OAuthClient, token_path: Path, run_flow: RunFlow) -> None:
    result = run_flow(client.config, SCOPES)
    if not result.refresh_token:
        raise DriveAuthError("no refresh token was given: try again")
    granted = set(result.granted_scopes or ())
    if not set(SCOPES) <= granted:
        raise DriveAuthError("consent must include both drive.readonly and drive.file")
    save_refresh_token(token_path, result.refresh_token)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="sbx-drive-login", description="Google Driveの認証を行い、更新トークンを保存する"
    )
    parser.add_argument("--token", type=Path, default=DEFAULT_TOKEN)
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    run_flow: RunFlow = run_local_flow,
) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        client = parse_client(read_credential_bytes(CLIENT_CREDENTIAL, environ))
        login(client, args.token, run_flow)
    except (CredentialError, DriveAuthError) as exc:
        log.error("%s", exc)
        return 1
    log.info("wrote the refresh token to %s", args.token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

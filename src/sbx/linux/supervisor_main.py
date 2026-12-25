"""``supervisor`` の起動処理（``sbx-supervisor``）

設定と認証情報を読み込み、各モジュールを組み合わせて実行する。

認証情報は ``LoadCredential=`` で受け取る。

- ``supervisor`` のBotのトークン：:data:`TOKEN_NAME`
- GoogleのOAuthクライアント：:data:`sbx.linux.drive_auth.CLIENT_CREDENTIAL`

Google Driveの認証情報を読み込めない場合も起動する。AIの作業は一時的なエラーとして拒否するが、
Windowsでの起動と電源オフは利用できる。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final, NoReturn

import discord

from sbx.common import envelope as env
from sbx.common.credentials import CredentialError, read_credential, read_credential_bytes
from sbx.linux import drive_auth
from sbx.linux.ai_task import AiTaskRunner
from sbx.linux.boot_windows import BootWindowsRunner
from sbx.linux.clock import SystemClock
from sbx.linux.collect import Collector
from sbx.linux.config import ServiceConfig, SupervisorConfig, load_all
from sbx.linux.discord_board import DiscordBoard, intents
from sbx.linux.google_drive import GoogleDrive
from sbx.linux.outcome import OutcomeJudge
from sbx.linux.ports import Board, Clock, Drive, DriveError, DriveFile, System
from sbx.linux.publish import DrivePublisher
from sbx.linux.records import RecordStore
from sbx.linux.shutdown import ShutdownRunner
from sbx.linux.supervisor import Finish, Supervisor
from sbx.linux.system import CommandSystem

log = logging.getLogger(__name__)

DEFAULT_CONFIG: Final = Path("/etc/supervisor/config.toml")
#: ``LoadCredential=`` で渡すファイルの名前（認証情報そのものではない）
TOKEN_NAME: Final = "discord-board-linux-token"  # noqa: S105


class UnavailableDrive:
    """Google Driveの認証情報を読み込めない場合の代わり。どの操作も :class:`DriveError` とする。"""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def _fail(self) -> NoReturn:
        raise DriveError(f"drive is unavailable: {self.reason}")

    async def read(self, file_id: str) -> DriveFile:
        self._fail()

    async def find(self, name: str, parent: str | None, *, folder: bool) -> str | None:
        self._fail()

    async def create_folder(self, name: str, parent: str | None) -> str:
        self._fail()

    async def create_file(self, name: str, parent: str, path: Path, mime_type: str) -> str:
        self._fail()

    async def update_file(self, file_id: str, path: Path, mime_type: str) -> None:
        self._fail()

    async def used_bytes(self) -> int:
        self._fail()


def open_drive(service: ServiceConfig, environ: Mapping[str, str] | None = None) -> Drive:
    """OAuthクライアントと更新トークンを使って、Google Driveに接続する。

    読み込めない場合は :class:`UnavailableDrive` を返す。
    """
    try:
        client = drive_auth.parse_client(
            read_credential_bytes(drive_auth.CLIENT_CREDENTIAL, environ)
        )
        refresh_token = drive_auth.load_refresh_token(service.paths.drive_token)
    except (CredentialError, drive_auth.DriveAuthError) as exc:
        log.error("drive is unavailable: %s", exc)
        return UnavailableDrive(type(exc).__name__)
    creds = drive_auth.credentials(client, refresh_token)
    keeper = drive_auth.TokenKeeper(service.paths.drive_token, creds, saved=refresh_token)
    api = drive_auth.build_service(
        creds, http_timeout=service.drive_api.http_timeout.total_seconds()
    )
    return GoogleDrive(api, service.drive_api, after_call=keeper.keep)


def assemble(
    config: SupervisorConfig,
    service: ServiceConfig,
    *,
    board: Board,
    system: System,
    clock: Clock,
    drive: Drive,
) -> Supervisor:
    """各モジュールを組み合わせて :class:`Supervisor` を作成する。必要なディレクトリも作成する。"""
    for directory in (service.paths.records, service.paths.staging):
        directory.mkdir(mode=0o700, exist_ok=True)
    paths = service.paths
    poll = config.timing.service_poll_interval
    store = RecordStore(paths.records)
    collect = Collector(
        outbox_root=paths.outbox,
        staging_root=paths.staging,
        inbox=paths.inbox,
        config=config.collect,
        system=system,
        clock=clock,
        poll_interval=poll,
        judge=OutcomeJudge(system=system, config=config.outcome),
        publish=DrivePublisher(drive=drive, config=config.drive),
    )
    handlers = {
        env.AI_TASK: AiTaskRunner(
            store=store,
            board=board,
            drive=drive,
            system=system,
            clock=clock,
            inbox=paths.inbox,
            collect=collect,
            summary_limit=config.summary_chars,
            poll_interval=poll,
            gate_config=config.gates,
        ),
        env.BOOT_WINDOWS: BootWindowsRunner(store=store, board=board, system=system),
        env.SHUTDOWN: ShutdownRunner(
            store=store,
            board=board,
            system=system,
            outbox_root=paths.outbox,
            summary_limit=config.summary_chars,
        ),
    }
    return Supervisor(
        config=config,
        store=store,
        board=board,
        system=system,
        clock=clock,
        handlers=handlers,
        collect=collect,
    )


async def _login(client: discord.Client, token: str) -> None:
    """Discordに接続する。失敗しても終了しない（制限時間を過ぎると電源を切る）。"""
    try:
        await client.start(token)
    except discord.DiscordException:
        log.exception("could not connect to Discord")


async def run(config: SupervisorConfig, service: ServiceConfig, token: str, drive: Drive) -> Finish:
    client = discord.Client(intents=intents(), allowed_mentions=discord.AllowedMentions.none())
    board = DiscordBoard(client, service.board_channel_id)
    # client.event はPython 3.14で非推奨の関数を使うため、同じ処理を直接行う
    client.on_ready = board.on_ready
    client.on_message = board.on_message
    supervisor = assemble(
        config,
        service,
        board=board,
        system=CommandSystem(service.system),
        clock=SystemClock(),
        drive=drive,
    )
    async with client:
        login = asyncio.create_task(_login(client, token))
        try:
            finish = await supervisor.run()
        finally:
            login.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await login
    log.info("supervisor finished: %s", finish.value)
    return finish


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="sbx-supervisor", description="作業用Linuxの管理プログラム"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    config, service = load_all(args.config)
    token = read_credential(TOKEN_NAME)
    drive = open_drive(service)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run(config, service, token, drive))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

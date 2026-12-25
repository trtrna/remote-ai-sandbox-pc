"""``dispatch`` の起動処理（``sbx-dispatch``）

設定と認証情報を読み込み、各モジュールを組み合わせて実行する。
Botのトークンは ``LoadCredential=`` で受け取る（:data:`TOKEN_NAME`）。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Final

import discord

from sbx.common.credentials import read_credential
from sbx.pi import boot_http
from sbx.pi.access import Access
from sbx.pi.boot_report import BootReports
from sbx.pi.clock import SystemClock
from sbx.pi.config import DispatchConfig, load_dispatch_config
from sbx.pi.discord_board import DiscordBoard, intents
from sbx.pi.dispatch import Dispatcher
from sbx.pi.people import load_people
from sbx.pi.server import DispatchServer, HistoryNotifier
from sbx.pi.state import StateStore
from sbx.pi.wake import WolWaker

log = logging.getLogger(__name__)

DEFAULT_CONFIG: Final = Path("/etc/sbx/dispatch.toml")
#: ``LoadCredential=`` で渡すファイルの名前（認証情報そのものではない）
TOKEN_NAME: Final = "discord-board-pi-token"  # noqa: S105


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="sbx-dispatch", description="作業の順番と状態を管理するプログラム"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    return parser.parse_args(argv)


async def run(config: DispatchConfig, token: str) -> None:
    store = StateStore.open(config.state_path, limits=config.limits)
    try:
        people = load_people(config.people_path)
        clock = SystemClock()
        client = discord.Client(intents=intents(), allowed_mentions=discord.AllowedMentions.none())
        board = DiscordBoard(
            client,
            config.board_channel_id,
            last_message_id=store.last_board_message_id(),
            catchup_limit=config.board_catchup_limit,
        )
        # client.event はPython 3.14で非推奨の関数を使うため、同じ処理を直接行う
        client.on_ready = board.on_ready
        client.on_message = board.on_message
        dispatcher = Dispatcher(
            config=config, store=store, board=board, clock=clock, notifier=HistoryNotifier()
        )
        server = DispatchServer(
            config=config,
            dispatcher=dispatcher,
            access=Access(people, confirm_timeout=config.confirm_timeout),
            store=store,
            clock=clock,
            waker=WolWaker(config.machine),
        )
        reports = BootReports(config=config.machine, store=store, clock=clock)
        socket_server = await server.serve(config.socket_path)
        runner = await boot_http.serve(
            reports, config.machine.boot_report_host, config.machine.boot_report_port
        )
        try:
            async with client, asyncio.TaskGroup() as group:
                group.create_task(client.start(token))
                group.create_task(dispatcher.run())
        finally:
            socket_server.close()
            await socket_server.wait_closed()
            await runner.cleanup()
    finally:
        store.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    config = load_dispatch_config(args.config)
    token = read_credential(TOKEN_NAME)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run(config, token))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""``frontend`` の起動処理（``sbx-frontend``）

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

from sbx.common.credentials import read_credential
from sbx.pi.discord_chat import DiscordChat, FrontendClient
from sbx.pi.frontend import Frontend, FrontendConfig, SocketLink, load_frontend_config

log = logging.getLogger(__name__)

DEFAULT_CONFIG: Final = Path("/etc/sbx/frontend.toml")
#: ``LoadCredential=`` で渡すファイルの名前（認証情報そのものではない）
TOKEN_NAME: Final = "discord-frontend-token"  # noqa: S105


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="sbx-frontend", description="利用者とのやり取りを行うプログラム"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    return parser.parse_args(argv)


async def run(config: FrontendConfig, token: str) -> None:
    client = FrontendClient(config)
    frontend = Frontend(
        config=config, link=SocketLink(config.socket_path), chat=DiscordChat(client)
    )
    client.frontend = frontend
    ready = asyncio.Event()

    async def on_ready() -> None:
        ready.set()

    # client.event はPython 3.14で非推奨の関数を使うため、同じ処理を直接行う
    client.on_ready = on_ready

    async def notices() -> None:
        # 投稿できるようになってから、通知と状態の表示を始める
        await ready.wait()
        await frontend.run()

    async with client, asyncio.TaskGroup() as group:
        group.create_task(client.start(token))
        group.create_task(notices())


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    config = load_frontend_config(args.config)
    token = read_credential(TOKEN_NAME)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run(config, token))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

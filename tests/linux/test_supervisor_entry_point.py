"""``supervisor`` の起動処理と、discord.py のイベントのテスト

実際の ``discord.Client`` を使い、Discordに接続する ``start`` だけを差し替える。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fakes import FakeDrive
from test_supervisor_main import configs

discord = pytest.importorskip("discord")

from sbx.linux import supervisor_main as sm  # noqa: E402
from sbx.linux.supervisor import Finish  # noqa: E402


@pytest.mark.asyncio
async def test_supervisor_receives_discord_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, service = configs(tmp_path)
    finish = next(iter(Finish))
    received: list[str] = []
    message = SimpleNamespace(
        id=999999999999999999,
        content="fake",
        author=SimpleNamespace(id=222222222222222222),
        webhook_id=None,
        channel=SimpleNamespace(id=service.board_channel_id),
    )

    async def start(self: Any, token: str) -> None:
        self.dispatch("ready")
        await asyncio.sleep(0.05)
        self.dispatch("message", message)
        await asyncio.Event().wait()

    def assemble(*args: Any, board: Any, **kwargs: Any) -> Any:
        async def run() -> Finish:
            await board.connect()
            received.append((await board.next_post()).post.content)
            return finish

        return SimpleNamespace(run=run)

    monkeypatch.setattr(discord.Client, "start", start)
    monkeypatch.setattr(discord.Client, "get_channel", lambda self, channel_id: object())
    monkeypatch.setattr(sm, "assemble", assemble)
    result = await asyncio.wait_for(sm.run(config, service, "fake-token", FakeDrive()), 5)
    assert result is finish
    assert received == ["fake"]

"""Raspberry Piの起動処理と、discord.py のイベントのテスト

実際の ``discord.Client`` を使い、Discordに接続する ``start`` だけを差し替える。
モックだけでは、discord.py に存在しないメソッドの呼び出しを検出できないため。
"""

from __future__ import annotations

import asyncio
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

discord = pytest.importorskip("discord")

from pi_fakes import dispatch_example_text  # noqa: E402

from sbx.pi import config as cfg  # noqa: E402
from sbx.pi import dispatch_main, frontend_main  # noqa: E402
from sbx.pi import frontend as fe  # noqa: E402
from sbx.pi.discord_board import DiscordBoard  # noqa: E402
from sbx.pi.dispatch import Dispatcher  # noqa: E402

pytestmark = pytest.mark.asyncio


class Finished(Exception):
    """確かめ終わったので、入口を止める。"""


async def test_dispatch_receives_discord_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    people = tmp_path / "people.toml"
    people.write_text(
        '[[person]]\nid = "owner"\nrole = "admin"\ndiscord_id = "111111111111111111"\n',
        encoding="utf-8",
    )
    base = cfg.parse_dispatch_config(tomllib.loads(dispatch_example_text()))
    config = replace(
        base,
        state_path=tmp_path / "state.sqlite3",
        people_path=people,
        socket_path=tmp_path / "d.sock",
        machine=replace(base.machine, boot_report_host="127.0.0.1", boot_report_port=0),
    )
    message = SimpleNamespace(
        id=999999999999999999,
        content="fake",
        author=SimpleNamespace(id=222222222222222222),
        webhook_id=None,
        channel=SimpleNamespace(id=config.board_channel_id),
    )
    ready = asyncio.Event()
    received: list[int] = []

    async def start(self: Any, token: str) -> None:
        self.dispatch("ready")
        self.dispatch("message", message)
        await asyncio.Event().wait()

    async def on_ready(self: DiscordBoard) -> None:
        ready.set()

    async def run(self: Dispatcher) -> None:
        received.append((await self.board.next_post()).message_id)
        await ready.wait()
        raise Finished

    monkeypatch.setattr(discord.Client, "start", start)
    monkeypatch.setattr(DiscordBoard, "on_ready", on_ready)
    monkeypatch.setattr(Dispatcher, "run", run)
    with pytest.raises(ExceptionGroup) as caught:
        await asyncio.wait_for(dispatch_main.run(config, "fake-token"), 5)
    assert caught.group_contains(Finished)
    assert received == [message.id]


async def test_frontend_starts_notices_only_after_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    example = Path(__file__).parents[2] / "config" / "frontend.example.toml"
    text = example.read_text(encoding="utf-8")
    for name in ("サーバーのID", "操作用チャンネルのID", "状態表示用チャンネルのID"):
        text = text.replace(f"<{name}>", "888888888888888888")
    path = tmp_path / "frontend.toml"
    path.write_text(text, encoding="utf-8")
    config = replace(fe.load_frontend_config(path), state_path=tmp_path / "state.json")
    order: list[str] = []

    async def start(self: Any, token: str) -> None:
        await asyncio.sleep(0.05)
        order.append("ready")
        self.dispatch("ready")
        await asyncio.Event().wait()

    async def run(self: fe.Frontend) -> None:
        order.append("notices")
        raise Finished

    monkeypatch.setattr(discord.Client, "start", start)
    monkeypatch.setattr(fe.Frontend, "run", run)
    with pytest.raises(ExceptionGroup) as caught:
        await asyncio.wait_for(frontend_main.run(config, "fake-token"), 5)
    assert caught.group_contains(Finished)
    assert order == ["ready", "notices"]

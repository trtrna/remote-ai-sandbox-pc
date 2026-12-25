"""``supervisor`` のDiscordへの接続のテスト（sbx.linux.discord_board）

discord.py のクライアントとチャンネルをモックに置き換えて確認する。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

discord = pytest.importorskip("discord")

from sbx.common import text  # noqa: E402
from sbx.linux import discord_board as db  # noqa: E402
from sbx.linux.ports import BoardError  # noqa: E402

BOARD = 777777777777777777
OTHER_CHANNEL = 888888888888888888
PI_BOT = 111111111111111111
WEBHOOK = 555555555555555555


def no_mentions(value: Any) -> bool:
    return bool(value.to_dict() == discord.AllowedMentions.none().to_dict())


@dataclass
class FakeUser:
    id: int


@dataclass
class FakeChannelRef:
    id: int


@dataclass
class FakeMessage:
    id: int
    content: str
    author: FakeUser = field(default_factory=lambda: FakeUser(PI_BOT))
    webhook_id: int | None = None
    channel: FakeChannelRef = field(default_factory=lambda: FakeChannelRef(BOARD))


class FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status
        self.reason = "fake"


class FakeChannel:
    def __init__(self, channel_id: int = BOARD) -> None:
        self.id = channel_id
        self.sent: list[tuple[str, Any]] = []
        self.fail = False
        self._next = 9000

    async def send(self, content: str, **kwargs: Any) -> FakeMessage:
        if self.fail:
            raise discord.HTTPException(FakeResponse(500), "fake failure")
        self._next += 1
        self.sent.append((content, kwargs["allowed_mentions"]))
        return FakeMessage(self._next, content)


class FakeClient:
    def __init__(self, channel: FakeChannel | None) -> None:
        self.channel = channel
        self.fetched = 0

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        return None

    async def fetch_channel(self, channel_id: int) -> FakeChannel:
        self.fetched += 1
        if self.channel is None or channel_id != self.channel.id:
            raise discord.NotFound(FakeResponse(404), "no channel")
        return self.channel


def make(channel: FakeChannel | None = None) -> tuple[db.DiscordBoard, FakeChannel | None]:
    channel = channel if channel is not None else FakeChannel()
    return db.DiscordBoard(FakeClient(channel), BOARD), channel


async def ready(board: db.DiscordBoard) -> None:
    await board.on_ready()
    await asyncio.wait_for(board.connect(), 1)


# --- つながるまで ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_waits_until_discord_is_ready() -> None:
    board, _ = make()
    connecting = asyncio.ensure_future(board.connect())
    await asyncio.sleep(0.05)
    assert not connecting.done()
    await board.on_ready()
    await asyncio.wait_for(connecting, 1)


@pytest.mark.asyncio
async def test_connect_does_not_finish_if_the_board_channel_cannot_be_read() -> None:
    """連絡用チャンネルを読めない場合は、接続済みとしない。"""
    board = db.DiscordBoard(FakeClient(None), BOARD)
    await board.on_ready()
    connecting = asyncio.ensure_future(board.connect())
    await asyncio.sleep(0.05)
    assert not connecting.done()
    connecting.cancel()


def test_intents_are_only_what_the_board_needs() -> None:
    wanted = db.intents()
    assert wanted.guilds and wanted.guild_messages and wanted.message_content
    assert not wanted.members and not wanted.presences and not wanted.dm_messages


# --- 読む ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_posts_after_connecting_are_read_in_order() -> None:
    board, _ = make()
    await ready(board)
    await board.on_message(FakeMessage(10, "SBX2 a"))
    await board.on_message(FakeMessage(11, "SBX2 b", webhook_id=WEBHOOK))
    first = await asyncio.wait_for(board.next_post(), 1)
    second = await asyncio.wait_for(board.next_post(), 1)
    assert first.message_id == 10
    assert first.post.author_id == PI_BOT and first.post.content == "SBX2 a"
    assert first.post.webhook_id is None
    assert second.message_id == 11 and second.post.webhook_id == WEBHOOK


@pytest.mark.asyncio
async def test_posts_before_connecting_are_not_read() -> None:
    board, _ = make()
    await board.on_message(FakeMessage(10, "SBX2 old"))
    await ready(board)
    await board.on_message(FakeMessage(11, "SBX2 new"))
    got = await asyncio.wait_for(board.next_post(), 1)
    assert got.message_id == 11


@pytest.mark.asyncio
async def test_posts_in_other_channels_are_not_read() -> None:
    board, _ = make()
    await ready(board)
    await board.on_message(FakeMessage(10, "SBX2 x", channel=FakeChannelRef(OTHER_CHANNEL)))
    await board.on_message(FakeMessage(11, "SBX2 y"))
    got = await asyncio.wait_for(board.next_post(), 1)
    assert got.message_id == 11


@pytest.mark.asyncio
async def test_reconnecting_does_not_read_history() -> None:
    board, channel = make()
    await ready(board)
    await board.on_ready()  # つなぎ直し
    assert board.client.fetched == 2  # type: ignore[attr-defined]
    assert channel is not None and channel.sent == []


# --- 書く ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_returns_the_message_id_without_mentions() -> None:
    board, channel = make()
    await ready(board)
    message_id = await board.post(text.Post("SBX2 hello @everyone"))
    assert channel is not None
    assert message_id == 9001
    content, mentions = channel.sent[0]
    assert content == "SBX2 hello @everyone"
    assert no_mentions(mentions)


@pytest.mark.asyncio
async def test_failed_post_is_a_board_error() -> None:
    board, channel = make()
    await ready(board)
    assert channel is not None
    channel.fail = True
    with pytest.raises(BoardError):
        await board.post(text.Post("SBX2 x"))

"""Raspberry PiのDiscordへの接続、時計、起動処理のテスト

discord.py のクライアント、チャンネル、操作をモックに置き換えて確認する。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

discord = pytest.importorskip("discord")

from discord import app_commands  # noqa: E402

from sbx.common import text  # noqa: E402
from sbx.pi import discord_board as db  # noqa: E402
from sbx.pi import discord_chat as dc  # noqa: E402
from sbx.pi import dispatch_main, frontend_main  # noqa: E402
from sbx.pi import frontend as fe  # noqa: E402
from sbx.pi import protocol as pr  # noqa: E402
from sbx.pi.clock import SystemClock  # noqa: E402
from sbx.pi.ports import BoardError  # noqa: E402

BOARD = 777777777777777777
LINUX_BOT = 222222222222222222
OWNER = 111111111111111111
OTHER = 333333333333333333


def no_mentions(value: Any) -> bool:
    return bool(value.to_dict() == discord.AllowedMentions.none().to_dict())


# --- Discordのモック ---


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
    author: FakeUser = field(default_factory=lambda: FakeUser(LINUX_BOT))
    webhook_id: int | None = None
    channel: FakeChannelRef = field(default_factory=lambda: FakeChannelRef(BOARD))


class FakePartial:
    def __init__(self, channel: FakeChannel, message_id: int) -> None:
        self.channel = channel
        self.message_id = message_id

    async def edit(self, **kwargs: Any) -> None:
        if self.message_id not in self.channel.sent:
            raise discord.NotFound(FakeResponse(404), "gone")
        self.channel.sent[self.message_id] = kwargs["content"]
        assert no_mentions(kwargs["allowed_mentions"])

    async def pin(self) -> None:
        self.channel.pinned.append(self.message_id)


class FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status
        self.reason = "fake"


class FakeChannel:
    def __init__(self, channel_id: int, history: list[FakeMessage] | None = None) -> None:
        self.id = channel_id
        self.history_messages = history or []
        self.history_calls: list[dict[str, Any]] = []
        self.sent: dict[int, str] = {}
        self.pinned: list[int] = []
        self.fail = False
        self._next = 9000

    async def history(self, **kwargs: Any) -> AsyncIterator[FakeMessage]:
        self.history_calls.append(kwargs)
        after = kwargs["after"].id
        picked = sorted((m for m in self.history_messages if m.id > after), key=lambda m: m.id)
        for message in picked[: kwargs["limit"]]:
            yield message

    async def send(self, content: str, **kwargs: Any) -> FakeMessage:
        if self.fail:
            raise discord.HTTPException(FakeResponse(500), "fake failure")
        assert no_mentions(kwargs["allowed_mentions"])
        self._next += 1
        self.sent[self._next] = content
        return FakeMessage(self._next, content)

    def get_partial_message(self, message_id: int) -> FakePartial:
        return FakePartial(self, message_id)


class FakeClient:
    def __init__(self, *channels: FakeChannel) -> None:
        self.channels = {c.id: c for c in channels}
        self.fetched: list[int] = []

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        return None  # キャッシュにない場合も fetch で取れること

    async def fetch_channel(self, channel_id: int) -> FakeChannel:
        self.fetched.append(channel_id)
        return self.channels[channel_id]


# --- 連絡用チャンネル ---


def board(channel: FakeChannel, *, last: int | None, limit: int = 100) -> db.DiscordBoard:
    return db.DiscordBoard(FakeClient(channel), BOARD, last_message_id=last, catchup_limit=limit)


async def drain(target: db.DiscordBoard) -> list[int]:
    out: list[int] = []
    while not target._queue.empty():
        out.append((await target.next_post()).message_id)
    return out


@pytest.mark.asyncio
async def test_missed_board_posts_are_read_oldest_first_after_the_last_known_id() -> None:
    channel = FakeChannel(BOARD, [FakeMessage(n, f"post {n}") for n in (5, 3, 4, 2)])
    target = board(channel, last=2)
    await target.on_ready()
    assert await drain(target) == [3, 4, 5]
    assert channel.history_calls[0]["oldest_first"] is True


@pytest.mark.asyncio
async def test_catch_up_has_a_limit() -> None:
    channel = FakeChannel(BOARD, [FakeMessage(n, "x") for n in range(10, 20)])
    target = board(channel, last=9, limit=3)
    await target.on_ready()
    assert await drain(target) == [10, 11, 12]


@pytest.mark.asyncio
async def test_without_any_known_post_only_new_posts_are_read() -> None:
    channel = FakeChannel(BOARD, [FakeMessage(1, "old")])
    target = board(channel, last=None)
    await target.on_ready()
    assert channel.history_calls == [] and await drain(target) == []


@pytest.mark.asyncio
async def test_same_post_is_given_only_once_and_reconnect_reads_on_from_there() -> None:
    channel = FakeChannel(BOARD, [FakeMessage(3, "a")])
    target = board(channel, last=2)
    await target.on_message(FakeMessage(3, "a"))
    await target.on_ready()
    assert await drain(target) == [3]
    channel.history_messages.append(FakeMessage(4, "b"))
    await target.on_ready()  # つなぎ直したとき
    assert await drain(target) == [4]
    assert channel.history_calls[-1]["after"].id == 3


@pytest.mark.asyncio
async def test_board_post_keeps_author_webhook_and_content() -> None:
    target = board(FakeChannel(BOARD), last=None)
    await target.on_message(FakeMessage(7, "SBX2 {}", author=FakeUser(5), webhook_id=6))
    incoming = await target.next_post()
    assert (incoming.post.author_id, incoming.post.webhook_id, incoming.post.content) == (
        5,
        6,
        "SBX2 {}",
    )


@pytest.mark.asyncio
async def test_posts_in_other_channels_are_not_read() -> None:
    target = board(FakeChannel(BOARD), last=None)
    await target.on_message(FakeMessage(7, "x", channel=FakeChannelRef(1)))
    assert await drain(target) == []


@pytest.mark.asyncio
async def test_board_posts_without_mentions_and_reports_failures() -> None:
    channel = FakeChannel(BOARD)
    target = board(channel, last=None)
    message_id = await target.post(text.Post("SBX2 {}"))
    assert channel.sent[message_id] == "SBX2 {}"
    channel.fail = True
    with pytest.raises(BoardError):
        await target.post(text.Post("SBX2 {}"))


def test_board_bot_asks_only_for_what_it_needs() -> None:
    wanted = db.intents()
    assert wanted.message_content and wanted.guild_messages and wanted.guilds
    assert not wanted.members and not wanted.presences and not wanted.dm_messages


# --- 時計 ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_clock_is_synced_only_when_timesyncd_says_so(tmp_path: Path) -> None:
    marker = tmp_path / "synchronized"
    clock = SystemClock(marker=marker, poll_seconds=0.01)
    assert not clock.synced()
    waiting = asyncio.ensure_future(clock.wait_synced())
    await asyncio.sleep(0.05)
    assert not waiting.done()
    marker.touch()
    await asyncio.wait_for(waiting, 1)
    assert clock.synced() and clock.now().tzinfo is not None


# --- 利用者とのやり取り ---


class FakeInteractionResponse:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []

    async def send_message(self, content: str, **kwargs: Any) -> None:
        self.sent.append({"content": content, **kwargs})

    async def edit_message(self, **kwargs: Any) -> None:
        self.edited.append(kwargs)


class FakeInteraction:
    def __init__(self, user_id: int) -> None:
        self.user = FakeUser(user_id)
        self.response = FakeInteractionResponse()
        self.original_edits: list[dict[str, Any]] = []

    async def edit_original_response(self, **kwargs: Any) -> None:
        self.original_edits.append(kwargs)


class FakeLink:
    def __init__(self, replies: list[pr.Reply]) -> None:
        self.replies = replies
        self.requests: list[Any] = []

    async def request(self, request: Any) -> pr.Reply:
        self.requests.append(request)
        return self.replies.pop(0)

    async def subscribe(self, after: int | None) -> AsyncIterator[Any]:
        await asyncio.Event().wait()
        yield pr.Changed()  # pragma: no cover


def config(tmp_path: Path, models: tuple[str, ...] = ("fake-model",)) -> fe.FrontendConfig:
    return fe.FrontendConfig(
        guild_id=888888888888888888,
        control_channel_id=1,
        status_channel_id=2,
        confirm_timeout=timedelta(minutes=2),
        socket_path=tmp_path / "x.sock",
        reconnect=timedelta(seconds=5),
        debounce=timedelta(seconds=5),
        notice_body_chars=1500,
        state_path=tmp_path / "state.json",
        models=models,
    )


def frontend(tmp_path: Path, replies: list[pr.Reply]) -> tuple[fe.Frontend, FakeLink]:
    link = FakeLink(replies)
    chat = dc.DiscordChat(FakeClient(FakeChannel(1), FakeChannel(2)))
    return fe.Frontend(config=config(tmp_path), link=link, chat=chat), link


@pytest.mark.asyncio
async def test_answer_is_shown_only_to_the_person() -> None:
    interaction = FakeInteraction(OWNER)
    answer = fe.Answer(text.Post("@everyone 受けました"))
    await dc.respond(interaction, None, answer)  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert sent["ephemeral"] is True
    assert no_mentions(sent["allowed_mentions"])


@pytest.mark.asyncio
async def test_ignored_operation_gets_no_reply(tmp_path: Path) -> None:
    target, _ = frontend(tmp_path, [])
    interaction = FakeInteraction(OWNER)
    await dc.respond(interaction, target, None)
    assert interaction.response.sent == []


@pytest.mark.asyncio
async def test_confirm_button_by_the_requester_turns_into_the_result(tmp_path: Path) -> None:
    target, link = frontend(
        tmp_path, [pr.Reply("ok", operation="shutdown", task_id="t-20261206-0001")]
    )
    interaction = FakeInteraction(OWNER)
    answer = fe.Answer(
        text.Post("電源を切りますか？"), fe.ConfirmButton("tok", timedelta(minutes=2))
    )
    await dc.respond(interaction, target, answer)
    view = interaction.response.sent[0]["view"]
    assert isinstance(view, dc.ConfirmView) and view.timeout == 120

    press = FakeInteraction(OWNER)
    await view.pressed(press)
    assert link.requests == [pr.Press("discord", str(OWNER), "tok")]
    [edited] = press.response.edited
    assert edited["view"] is None and edited["content"].startswith("電源オフの指示を送りました")
    assert view.is_finished()


@pytest.mark.asyncio
async def test_confirm_button_by_another_person_keeps_the_button(tmp_path: Path) -> None:
    target, _ = frontend(tmp_path, [pr.Reply("invalid", reason="other_person")])
    view = dc.ConfirmView(target, token="tok", owner_id=OWNER, timeout=120)
    press = FakeInteraction(OTHER)
    await view.pressed(press)
    assert press.response.edited == []
    assert press.response.sent[0]["content"] == "指示した利用者だけが押せます。"
    assert not view.is_finished()


@pytest.mark.asyncio
async def test_confirm_button_disappears_after_the_frontend_timeout(tmp_path: Path) -> None:
    target, _ = frontend(tmp_path, [])
    view = dc.ConfirmView(target, token="tok", owner_id=OWNER, timeout=120)
    view.interaction = FakeInteraction(OWNER)
    await view.on_timeout()
    assert view.interaction.original_edits == [{"view": None}]


@pytest.mark.asyncio
async def test_chat_edits_and_pins_and_reports_a_deleted_message(tmp_path: Path) -> None:
    status = FakeChannel(2)
    chat = dc.DiscordChat(FakeClient(status))
    message_id = await chat.send(2, text.Post("状態"))
    await chat.edit(2, message_id, text.Post("新しい状態"))
    await chat.pin(2, message_id)
    assert status.sent[message_id] == "新しい状態" and status.pinned == [message_id]
    with pytest.raises(fe.ChatError):
        await chat.edit(2, 12345, text.Post("x"))


@pytest.mark.asyncio
async def test_commands_are_guild_commands_for_administrators_only(tmp_path: Path) -> None:
    target, _ = frontend(tmp_path, [])
    client = discord.Client(intents=dc.intents())
    tree: app_commands.CommandTree[Any] = app_commands.CommandTree(client)
    names = dc.build_commands(tree, target, config(tmp_path))
    assert sorted(names) == ["cancel", "shutdown", "start", "status", "task", "windows"]
    guild = discord.Object(id=888888888888888888)
    assert tree.get_commands() == []  # 全体のコマンドにはしない
    for command in tree.get_commands(guild=guild):
        assert command.default_permissions == discord.Permissions(administrator=True)
        assert command.guild_only
    task = tree.get_command("task", guild=guild)
    assert isinstance(task, app_commands.Command)
    [model] = [p for p in task.parameters if p.name == "model"]
    assert [c.value for c in model.choices] == ["fake-model"]


@pytest.mark.asyncio
async def test_task_is_not_registered_without_models(tmp_path: Path) -> None:
    target, _ = frontend(tmp_path, [])
    tree: app_commands.CommandTree[Any] = app_commands.CommandTree(
        discord.Client(intents=dc.intents())
    )
    names = dc.build_commands(tree, target, replace(config(tmp_path), models=()))
    assert "task" not in names


def test_frontend_bot_does_not_read_message_contents() -> None:
    assert not dc.intents().message_content


# --- 入口 ----------------------------------------------------------------------------------


def test_entry_points_read_the_documented_files_by_default() -> None:
    assert dispatch_main.parse_args([]).config == Path("/etc/sbx/dispatch.toml")
    assert frontend_main.parse_args([]).config == Path("/etc/sbx/frontend.toml")
    assert dispatch_main.parse_args(["--config", "/tmp/x.toml"]).config == Path("/tmp/x.toml")  # noqa: S108
    assert dispatch_main.TOKEN_NAME != frontend_main.TOKEN_NAME

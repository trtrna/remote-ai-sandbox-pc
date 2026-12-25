"""利用者とのやり取りと、要求の受け付けのテスト（sbx.pi.frontend、sbx.pi.server）"""

from __future__ import annotations

import asyncio
import os
import socket
import stat
import tomllib
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from pi_fakes import START, FakeBoard, FakeChat, FakeClock, FakeWaker, dispatch_example_text

from sbx.common import envelope as env
from sbx.pi import access as ac
from sbx.pi import config as cfg
from sbx.pi import dispatch as dp
from sbx.pi import frontend as fe
from sbx.pi import people as pp
from sbx.pi import protocol as pr
from sbx.pi import server as sv
from sbx.pi import state as st

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs Unix sockets"),
]

ROOT = Path(__file__).resolve().parents[2]
LINUX_BOT = 222222222222222222
OWNER = "111111111111111111"
VIEWER = "333333333333333333"
STRANGER = "999999999999999999"
CONTROL = 555555555555555555
STATUS = 666666666666666666
TASK_ARGS = {"instruction": "fake-instruction-id", "spec": "fake-spec-id", "model": "fake-model"}


def dispatch_config() -> cfg.DispatchConfig:
    return cfg.parse_dispatch_config(tomllib.loads(dispatch_example_text()))


CONFIG = dispatch_config()
PEOPLE = pp.parse_people(
    {
        "person": [
            {"id": "owner", "role": "admin", "discord_id": OWNER},
            {"id": "family", "role": "viewer", "discord_id": VIEWER},
        ]
    }
)


class Pi:
    """``dispatch`` 側の構成（データベース、作業の管理、権限の確認、ソケット）"""

    def __init__(self, store: st.StateStore, *, synced: bool = True) -> None:
        self.store = store
        self.board = FakeBoard()
        self.clock = FakeClock(synced=synced)
        self.waker = FakeWaker()
        self.dispatcher = dp.Dispatcher(
            config=CONFIG,
            store=store,
            board=self.board,
            clock=self.clock,
            notifier=sv.HistoryNotifier(),
        )
        tokens = iter(f"token-{n}" for n in range(1, 100))
        self.access = ac.Access(
            PEOPLE, confirm_timeout=CONFIG.confirm_timeout, new_token=lambda: next(tokens)
        )
        self.server = sv.DispatchServer(
            config=CONFIG,
            dispatcher=self.dispatcher,
            access=self.access,
            store=store,
            clock=self.clock,
            waker=self.waker,
        )

    async def ask(self, user: str, operation: str, args: dict[str, str] | None = None) -> pr.Reply:
        return await self.server.handle(pr.Command("discord", user, operation, args or {}))

    async def press(self, user: str, token: str) -> pr.Reply:
        return await self.server.handle(pr.Press("discord", user, token))

    def row(self, task_id: str | None) -> st.TaskRow:
        assert task_id is not None
        row = self.store.get(task_id)
        assert row is not None
        return row


@pytest.fixture
def store(tmp_path: Path) -> Iterator[st.StateStore]:
    directory = tmp_path / "sbx"
    directory.mkdir(mode=0o700)
    opened = st.StateStore.open(directory / "state.sqlite3", limits=CONFIG.limits)
    yield opened
    opened.close()


@pytest.fixture
def pi(store: st.StateStore) -> Pi:
    return Pi(store)


# --- 利用者の権限 ---


@pytest.mark.parametrize("operation", pr.OPERATIONS)
async def test_operation_from_an_unknown_id_gets_no_reply(pi: Pi, operation: str) -> None:
    args = {"status": {}, "task": TASK_ARGS, "cancel": {"task_id": "t-20261202-0001"}}
    reply = await pi.ask(STRANGER, operation, args.get(operation, {}))
    assert reply == pr.Reply("ignore")
    assert pi.store.tasks(st.STATES) == [] and pi.waker.woken == 0


async def test_viewer_can_only_see_the_status(pi: Pi) -> None:
    assert (await pi.ask(VIEWER, "status")).outcome == "ok"
    assert await pi.ask(VIEWER, "task", TASK_ARGS) == pr.Reply("refused", operation="task")
    assert await pi.ask(VIEWER, "shutdown") == pr.Reply("refused", operation="shutdown")
    assert pi.store.tasks(st.STATES) == []


async def test_task_command_is_queued_with_who_asked(pi: Pi) -> None:
    reply = await pi.ask(OWNER, "task", TASK_ARGS)
    assert reply.outcome == "ok" and reply.operation == "task"
    row = pi.row(reply.task_id)
    assert (row.state, row.requested_by, row.source) == ("queued", "owner", "gdrive")
    assert (row.instruction_id, row.spec_id, row.model) == (
        "fake-instruction-id",
        "fake-spec-id",
        "fake-model",
    )


async def test_too_long_task_argument_is_refused(pi: Pi) -> None:
    args = {**TASK_ARGS, "spec": "a" * (CONFIG.limits.max_reference_chars + 1)}
    reply = await pi.ask(OWNER, "task", args)
    assert reply == pr.Reply("invalid", operation="task", reason="too_long")
    assert pi.store.tasks(st.STATES) == []


async def test_start_wakes_the_pc(pi: Pi) -> None:
    assert await pi.ask(OWNER, "start") == pr.Reply("ok", operation="start")
    assert pi.waker.woken == 1
    pi.waker.fail = True
    assert (await pi.ask(OWNER, "start")).reason == "wake_failed"


async def test_cancel_takes_only_a_queued_task(pi: Pi) -> None:
    queued = (await pi.ask(OWNER, "task", TASK_ARGS)).task_id
    assert queued is not None
    reply = await pi.ask(OWNER, "cancel", {"task_id": queued})
    assert reply == pr.Reply("ok", operation="cancel", task_id=queued)
    row = pi.row(queued)
    assert (row.state, row.cancel_reason) == ("cancelled", "user")
    assert pi.store.events(queued)[-1].actor_id == "owner"

    # 送信済みの作業は、実行中の可能性があるため取り消さない
    posted = (await pi.ask(OWNER, "task", TASK_ARGS)).task_id
    await pi.dispatcher.handle(
        pi.board.incoming(env.encode(env.Hello(boot_id=BOOT_ID, last_task_id=None)).content)
    )
    assert pi.row(posted).state == "posted"
    reply = await pi.ask(OWNER, "cancel", {"task_id": posted or ""})
    assert reply == pr.Reply("invalid", operation="cancel", task_id=posted, reason="not_queued")
    unknown = await pi.ask(OWNER, "cancel", {"task_id": "t-20990101-0001"})
    assert unknown.reason == "unknown_task"
    shaped_wrong = await pi.ask(OWNER, "cancel", {"task_id": "../x"})
    assert shaped_wrong.reason == "unknown_task"


BOOT_ID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"


# --- 確認ボタン ---


async def test_windows_is_queued_only_after_the_same_person_confirms(pi: Pi) -> None:
    older = (await pi.ask(OWNER, "task", TASK_ARGS)).task_id
    asked = await pi.ask(OWNER, "windows")
    assert asked == pr.Reply(
        "needs_confirm",
        operation="windows",
        token="token-1",
        expires=env.format_expires(START + CONFIG.confirm_timeout),
    )
    assert [r.action for r in pi.store.tasks(("queued",))] == [env.AI_TASK]

    assert await pi.press(VIEWER, "token-1") == pr.Reply("invalid", reason="other_person")
    confirmed = await pi.press(OWNER, "token-1")
    assert confirmed.outcome == "ok" and confirmed.operation == "windows"
    row = pi.row(confirmed.task_id)
    assert (row.action, row.state, row.confirmed_by, row.confirmed_at) == (
        env.BOOT_WINDOWS,
        "queued",
        "owner",
        START,
    )
    # Windowsでの起動を予約すると、開始前のAIの作業は取り消される
    assert pi.row(older).cancel_reason == "boot_windows"


async def test_confirmed_windows_also_sends_wol_every_time(pi: Pi) -> None:
    """``/windows`` は、Linuxが起きていなくても起動するよう、毎回 WoL も送る（2026-12-06）。"""
    await pi.ask(OWNER, "windows")
    assert pi.waker.woken == 0  # 確認されるまでは送らない
    first = await pi.press(OWNER, "token-1")
    assert first.outcome == "ok" and first.reason is None and pi.waker.woken == 1
    pi.waker.fail = True
    await pi.ask(OWNER, "windows")
    second = await pi.press(OWNER, "token-2")
    # 起動の信号を送れなくても、予約は取り消されない
    assert (second.outcome, second.reason) == ("ok", "wake_failed")
    assert pi.row(second.task_id).state == "queued"
    answer = fe.render_reply(second, confirm_timeout=timedelta(minutes=2))
    assert answer is not None and "PCに起動の信号を送れませんでした" in answer.post.content


async def test_confirmation_after_the_timeout_does_nothing(pi: Pi) -> None:
    await pi.ask(OWNER, "shutdown")
    pi.clock.advance(CONFIG.confirm_timeout.total_seconds())
    assert await pi.press(OWNER, "token-1") == pr.Reply("invalid", reason="expired")
    assert pi.store.tasks(st.STATES) == [] and pi.board.posts == []


async def test_confirmed_shutdown_is_posted_at_once(pi: Pi) -> None:
    await pi.ask(OWNER, "shutdown")
    reply = await pi.press(OWNER, "token-1")
    assert reply.outcome == "ok" and reply.operation == "shutdown"
    assert [t.task_id for t in pi.board.tasks()] == [reply.task_id]


async def test_confirmed_shutdown_before_the_clock_is_synced_is_refused(
    store: st.StateStore,
) -> None:
    pi = Pi(store, synced=False)
    await pi.ask(OWNER, "shutdown")
    reply = await pi.press(OWNER, "token-1")
    assert reply == pr.Reply("error", operation="shutdown", reason="not_ready")
    assert pi.board.posts == []


async def test_press_by_an_unknown_id_gets_no_reply(pi: Pi) -> None:
    await pi.ask(OWNER, "shutdown")
    assert await pi.press(STRANGER, "token-1") == pr.Reply("ignore")


# --- 状態 ------------------------------------------------------------------------------


async def test_status_lists_active_and_recently_finished_tasks(pi: Pi) -> None:
    ids = [(await pi.ask(OWNER, "task", TASK_ARGS)).task_id for _ in range(5)]
    for task_id in ids[:4]:
        await pi.ask(OWNER, "cancel", {"task_id": task_id or ""})
    status = (await pi.server.handle(pr.StatusQuery())).status
    assert status is not None
    assert [t.task_id for t in status.active] == [ids[4]]
    # 新しい順に、設定した数だけ
    assert [t.task_id for t in status.recent] == list(reversed(ids[1:4]))
    assert status.recent[0].cancel_reason == "user"


# --- ソケット（別のプロセスから、ソケットだけでつながる） ------------------------------------


@pytest_asyncio.fixture
async def served(pi: Pi, tmp_path: Path) -> AsyncIterator[Path]:
    path = tmp_path / "dispatch.sock"
    server = await pi.server.serve(path)
    yield path
    server.close()
    await server.wait_closed()


def frontend_config(path: Path, tmp_path: Path) -> fe.FrontendConfig:
    return fe.FrontendConfig(
        guild_id=888888888888888888,
        control_channel_id=CONTROL,
        status_channel_id=STATUS,
        confirm_timeout=timedelta(minutes=2),
        socket_path=path,
        reconnect=timedelta(seconds=5),
        debounce=timedelta(seconds=5),
        notice_body_chars=1500,
        state_path=tmp_path / "frontend-state.json",
    )


def make_frontend(path: Path, tmp_path: Path, chat: FakeChat | None = None) -> fe.Frontend:
    return fe.Frontend(
        config=frontend_config(path, tmp_path),
        link=fe.SocketLink(path),
        chat=chat or FakeChat(),
    )


async def test_socket_is_for_dispatch_and_frontend_only(served: Path) -> None:
    assert stat.S_IMODE(os.lstat(served).st_mode) == 0o660


async def test_frontend_passes_slash_commands_through_the_socket(
    pi: Pi, served: Path, tmp_path: Path
) -> None:
    frontend = make_frontend(served, tmp_path)
    answer = await frontend.command("discord", OWNER, "task", TASK_ARGS)
    assert answer is not None
    queued = pi.store.tasks(("queued",))
    assert answer.post.content == f"AIの作業を予約しました（{queued[0].task_id}）。"
    assert await frontend.command("discord", STRANGER, "status") is None

    asked = await frontend.command("discord", OWNER, "shutdown")
    assert asked is not None and asked.confirm is not None
    done = await frontend.press("discord", OWNER, asked.confirm.token)
    assert done is not None and done.post.content.startswith("電源オフの指示を送りました")
    assert len(pi.board.tasks()) == 1


async def test_broken_request_gets_bad_request(served: Path) -> None:
    reader, writer = await asyncio.open_unix_connection(os.fspath(served))
    writer.write(b'{"v":1,"type":"command"}\n')
    await writer.drain()
    reply = pr.parse_reply(pr.decode(await reader.readline()))
    writer.close()
    await writer.wait_closed()
    assert reply == pr.Reply("error", reason="bad_request")


async def test_old_socket_is_replaced_but_other_files_are_refused(pi: Pi, tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sock"
    first = await pi.server.serve(path)
    first.close()
    await first.wait_closed()
    if path.exists():  # 閉じても残ったソケット
        second = await pi.server.serve(path)
        second.close()
        await second.wait_closed()
    other = tmp_path / "not-a-socket"
    other.write_text("x", encoding="utf-8")
    with pytest.raises(st.StateError):
        await pi.server.serve(other)
    assert other.read_text(encoding="utf-8") == "x"


async def test_dispatch_down_gets_a_short_answer(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path / "missing.sock", tmp_path)
    answer = await frontend.command("discord", OWNER, "status")
    assert answer == fe.Answer(fe.text.Post(fe.UNREACHABLE))


async def test_frontend_checks_the_shape_before_sending(served: Path, tmp_path: Path) -> None:
    frontend = make_frontend(served, tmp_path)
    answer = await frontend.command("discord", OWNER, "task", {**TASK_ARGS, "model": "a b"})
    assert answer is not None and answer.post.content == "入力の形式が正しくありません。"


# --- お知らせ ----------------------------------------------------------------------------


async def next_items(stream: AsyncIterator[Any], count: int) -> list[Any]:
    return [await asyncio.wait_for(anext(stream), 2) for _ in range(count)]


async def test_cancel_and_result_are_told_through_the_stream(pi: Pi, served: Path) -> None:
    stream = fe.SocketLink(served).subscribe(None)
    first = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0.1)  # つながるのを待つ（今より前のお知らせは渡さない）
    queued = (await pi.ask(OWNER, "task", TASK_ARGS)).task_id
    assert await asyncio.wait_for(first, 2) == pr.Changed()
    await pi.ask(OWNER, "cancel", {"task_id": queued or ""})
    notice, changed = await next_items(stream, 2)
    assert isinstance(notice, pr.Notice) and changed == pr.Changed()
    assert (notice.task.task_id, notice.task.cancel_reason) == (queued, "user")
    await stream.aclose()


async def test_notices_while_disconnected_are_given_on_reconnect(pi: Pi, served: Path) -> None:
    first = (await pi.ask(OWNER, "task", TASK_ARGS)).task_id
    second = (await pi.ask(OWNER, "task", TASK_ARGS)).task_id
    seen = pi.store.last_event_id()
    await pi.ask(OWNER, "cancel", {"task_id": first or ""})
    await pi.ask(OWNER, "cancel", {"task_id": second or ""})
    stream = fe.SocketLink(served).subscribe(seen)
    one, two = await next_items(stream, 2)
    assert [one.task.task_id, two.task.task_id] == [first, second]
    assert one.seq < two.seq
    await stream.aclose()


async def test_result_notice_carries_the_summary(pi: Pi, served: Path, tmp_path: Path) -> None:
    chat = FakeChat()
    frontend = make_frontend(served, tmp_path, chat)
    queued = (await pi.ask(OWNER, "task", TASK_ARGS)).task_id
    hello = env.encode(env.Hello(boot_id=BOOT_ID, last_task_id=None)).content
    await pi.dispatcher.handle(pi.board.incoming(hello, author=LINUX_BOT))
    seen = pi.store.last_event_id()
    result = env.Result(task_id=queued or "", outcome="done", summary="`作りました`")
    await pi.dispatcher.handle(
        pi.board.incoming(env.encode_result(result, summary_limit=500).content, author=LINUX_BOT)
    )
    frontend.state.last_notice = seen
    listening = asyncio.ensure_future(frontend.listen_once())
    for _ in range(100):
        if chat.in_channel(CONTROL):
            break
        await asyncio.sleep(0.01)
    listening.cancel()
    [posted] = chat.in_channel(CONTROL)
    assert posted.startswith(f"{queued}（AIの作業）：完了\n```\n")
    assert "｀作りました｀" in posted
    # 最後に受けたお知らせの番号を、frontend 自身の保存場所に残す
    saved = fe.FrontendState.load(tmp_path / "frontend-state.json")
    assert saved.last_notice is not None and saved.last_notice > seen


# --- ピン留め ----------------------------------------------------------------------------


async def test_pinned_status_is_posted_once_and_then_edited(
    pi: Pi, served: Path, tmp_path: Path
) -> None:
    chat = FakeChat()
    frontend = make_frontend(served, tmp_path, chat)
    await frontend.refresh_pin()
    [(channel, pinned)] = chat.pinned
    assert channel == STATUS and "- なし" in chat.messages[pinned][1]
    queued = (await pi.ask(OWNER, "task", TASK_ARGS)).task_id
    await frontend.refresh_pin()
    assert chat.edits == [pinned] and len(chat.pinned) == 1
    assert f"{queued}（AIの作業）：開始待ち" in chat.messages[pinned][1]
    # 作り直しても、保存したIDの1通を書き換える
    again = make_frontend(served, tmp_path, chat)
    await again.refresh_pin()
    assert chat.edits == [pinned, pinned] and len(chat.pinned) == 1


async def test_pinned_status_that_was_deleted_is_posted_again(
    pi: Pi, served: Path, tmp_path: Path
) -> None:
    chat = FakeChat()
    frontend = make_frontend(served, tmp_path, chat)
    await frontend.refresh_pin()
    del chat.messages[chat.pinned[0][1]]
    await frontend.refresh_pin()
    assert len(chat.pinned) == 2
    assert frontend.state.pin_message_id == chat.pinned[1][1]


class ScriptedLink:
    """切れては つなぎ直す、お知らせの接続。"""

    def __init__(self, rounds: list[list[pr.Notice | pr.Changed]]) -> None:
        self.rounds = rounds
        self.afters: list[int | None] = []
        self.status_queries = 0

    async def request(self, request: pr.Command | pr.Press | pr.StatusQuery) -> pr.Reply:
        assert isinstance(request, pr.StatusQuery)
        self.status_queries += 1
        return pr.Reply("ok", status=pr.Status(active=(), recent=()))

    async def subscribe(self, after: int | None) -> AsyncIterator[pr.Notice | pr.Changed]:
        self.afters.append(after)
        if not self.rounds:
            await asyncio.Event().wait()
        for item in self.rounds.pop(0):
            yield item
        raise ConnectionResetError("fake: dispatch restarted")


async def test_frontend_reconnects_from_the_last_notice_and_batches_pin_edits(
    tmp_path: Path,
) -> None:
    line = pr.TaskLine("t-20261202-0001", "ai_task", "cancelled", cancel_reason="user")
    link = ScriptedLink(
        [
            [pr.Notice(seq=3, task=line), pr.Changed(), pr.Changed(), pr.Changed()],
            [pr.Changed()],
        ]
    )
    chat = FakeChat()
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        await asyncio.sleep(0)

    frontend = fe.Frontend(
        config=frontend_config(tmp_path / "x.sock", tmp_path), link=link, chat=chat, sleep=sleep
    )
    running = asyncio.ensure_future(frontend.run())
    for _ in range(200):
        if len(link.afters) == 3:
            break
        await asyncio.sleep(0)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert link.afters == [None, 3, 3]
    assert chat.in_channel(CONTROL) == ["t-20261202-0001（AIの作業）：取り消し（利用者の操作）"]
    assert 5.0 in sleeps
    # 続けて変わっても、ピン留めの書き換えはまとめる
    assert 1 <= link.status_queries < 5

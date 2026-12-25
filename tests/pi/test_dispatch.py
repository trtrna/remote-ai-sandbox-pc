"""作業の順番の管理と、PCへの指示のテスト（sbx.pi.dispatch）"""

from __future__ import annotations

import asyncio
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pi_fakes import (
    LINUX_BOT,
    PI_BOT,
    START,
    FakeBoard,
    FakeClock,
    FakeNotifier,
    dispatch_example_text,
)

from sbx.common import envelope as env
from sbx.pi import config as cfg
from sbx.pi import dispatch as dp
from sbx.pi import state as st
from sbx.pi.ports import Notice

pytestmark = pytest.mark.asyncio

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "dispatch.example.toml"
BOOT_ID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
VERSIONS = env.Versions(instruction="md5-a", spec="rev-b")


def example_data() -> dict[str, Any]:
    return tomllib.loads(dispatch_example_text())


CONFIG = cfg.parse_dispatch_config(example_data())


class World:
    def __init__(self, store: st.StateStore, *, synced: bool = True) -> None:
        self.store = store
        self.board = FakeBoard()
        self.clock = FakeClock(synced=synced)
        self.notifier = FakeNotifier()
        self.dispatcher = dp.Dispatcher(
            config=CONFIG,
            store=store,
            board=self.board,
            clock=self.clock,
            notifier=self.notifier,
        )

    async def receive(self, content: str, **kwargs: Any) -> None:
        await self.dispatcher.handle(self.board.incoming(content, **kwargs))

    async def hello(self, boot_id: str = BOOT_ID) -> None:
        await self.receive(env.encode(env.Hello(boot_id=boot_id, last_task_id=None)).content)

    async def ack(self, task_id: str, **fields: Any) -> None:
        if not fields:
            fields = {"status": "accepted"}
        await self.receive(env.encode(env.Ack(task_id=task_id, **fields)).content)

    async def accepted(self, task_id: str) -> None:
        await self.ack(task_id, status="accepted", versions=VERSIONS)

    async def transient(self, task_id: str, reason: str = "busy") -> None:
        await self.ack(task_id, status="rejected", kind="transient", reason=reason)

    async def result(self, task_id: str, outcome: str = "done") -> None:
        message = env.Result(task_id=task_id, outcome=outcome, summary="終わりました")
        await self.receive(env.encode_result(message, summary_limit=500).content)

    async def ai_task(self) -> st.TaskRow:
        return await self.dispatcher.enqueue(
            st.NewTask.ai_task(
                requested_by="owner",
                source="gdrive",
                instruction_id="fake-instruction-id",
                spec_id="fake-spec-id",
                model="fake-model",
            )
        )

    async def confirmed(self, action: str) -> st.TaskRow:
        return await self.dispatcher.enqueue(
            st.NewTask.confirmed(
                action, requested_by="owner", confirmed_by="owner", confirmed_at=START
            )
        )

    def state(self, task_id: str) -> str:
        row = self.store.get(task_id)
        assert row is not None
        return row.state

    def row(self, task_id: str) -> st.TaskRow:
        row = self.store.get(task_id)
        assert row is not None
        return row

    def posted_ids(self) -> list[str]:
        return [t.task_id for t in self.board.tasks()]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[st.StateStore]:
    directory = tmp_path / "sbx"
    directory.mkdir(mode=0o700)
    opened = st.StateStore.open(directory / "state.sqlite3", limits=CONFIG.limits)
    yield opened
    opened.close()


@pytest.fixture
def world(store: st.StateStore) -> World:
    return World(store)


# --- hello -----------------------------------------------------------------------


async def test_hello_with_empty_queue_gets_idle_for_that_boot(world: World) -> None:
    await world.hello()
    assert world.board.idles() == [
        env.Idle(expires=START + CONFIG.queue.task_expires, boot_id=BOOT_ID)
    ]


async def test_hello_gets_boot_windows_first(world: World) -> None:
    older = await world.ai_task()
    boot = await world.confirmed("boot_windows")
    await world.hello()
    assert world.posted_ids() == [boot.task_id]
    assert world.state(boot.task_id) == "posted"
    # Windowsでの起動を予約した時点で、開始前のAIの作業は取り消されている
    assert world.state(older.task_id) == "cancelled"


async def test_hello_gets_the_oldest_ai_task_and_only_one(world: World) -> None:
    first = await world.ai_task()
    second = await world.ai_task()
    await world.hello()
    assert world.posted_ids() == [first.task_id]
    assert world.state(second.task_id) == "queued"
    task = world.board.tasks()[0]
    assert task.to == "linux" and task.action == "ai_task"
    assert task.instruction_id == "fake-instruction-id" and task.model == "fake-model"
    assert task.expires == START + CONFIG.queue.task_expires


@pytest.mark.parametrize("accepted", [False, True])
async def test_hello_reposts_the_waiting_task_with_new_expires(
    world: World, accepted: bool
) -> None:
    first = await world.ai_task()
    await world.ai_task()
    await world.hello()
    if accepted:
        await world.accepted(first.task_id)
    world.clock.advance(600)
    await world.hello()
    assert world.posted_ids() == [first.task_id, first.task_id]
    assert world.board.tasks()[-1].expires == world.clock.now() + CONFIG.queue.task_expires
    assert world.state(first.task_id) == ("accepted" if accepted else "posted")


async def test_task_posted_after_a_resent_result_comes_out_again_after_hello(
    world: World,
) -> None:
    """復旧で再送された ``result`` を受け取って送った作業は、``hello`` の後にもう一度送る。"""
    old = await world.ai_task()
    nxt = await world.ai_task()
    await world.hello()
    await world.accepted(old.task_id)
    # 作業用Linuxが再起動し、復旧で result を再送してから hello を送った
    await world.result(old.task_id)
    assert world.posted_ids() == [old.task_id, nxt.task_id]
    await world.hello()
    assert world.posted_ids() == [old.task_id, nxt.task_id, nxt.task_id]


async def test_idle_needs_a_hello(world: World) -> None:
    """``idle`` には返事をする ``hello`` の ``boot_id`` が要る。知らなければ出さない。"""
    task = await world.ai_task()
    # dispatch が起動し直して、前の hello を知らない
    world.store.transition(task.task_id, "posted", st.Actor.dispatch(), now=START, expires=START)
    world.store.transition(task.task_id, "accepted", st.Actor.linux(1), now=START)
    await world.result(task.task_id)
    assert world.board.idles() == []


# --- ack -------------------------------------------------------------------------


async def test_accepted_ai_task_keeps_versions_and_waits(world: World) -> None:
    task = await world.ai_task()
    await world.hello()
    await world.accepted(task.task_id)
    row = world.row(task.task_id)
    assert row.state == "accepted" and row.versions == VERSIONS
    assert len(world.board.posts) == 1


async def test_accepted_boot_windows_waits_for_the_windows_report(world: World) -> None:
    boot = await world.confirmed("boot_windows")
    await world.hello()
    await world.ack(boot.task_id)
    assert world.state(boot.task_id) == "awaiting_boot"


async def test_transient_goes_back_to_the_queue_and_is_sent_again_after_hello(
    world: World,
) -> None:
    task = await world.ai_task()
    await world.hello()
    await world.transient(task.task_id, "disk_low")
    assert world.state(task.task_id) == "queued"
    assert world.posted_ids() == [task.task_id]  # すぐには出さない
    await world.hello()
    assert world.posted_ids() == [task.task_id, task.task_id]


async def test_transient_is_sent_again_after_the_next_result(world: World) -> None:
    running = await world.ai_task()
    await world.hello()
    await world.accepted(running.task_id)
    rejected = await world.confirmed("boot_windows")
    # 作業中のため、boot_windows が一時的に拒否された場合（テストでは状態を直接変更する）
    world.store.transition(
        rejected.task_id, "posted", st.Actor.dispatch(), now=START, expires=START
    )
    await world.transient(rejected.task_id, "busy")
    await world.result(running.task_id)
    assert world.posted_ids()[-1] == rejected.task_id


async def test_too_many_transient_rejections_cancel_and_notify(world: World) -> None:
    task = await world.ai_task()
    for _ in range(CONFIG.queue.transient_retry_limit):
        await world.hello()
        await world.transient(task.task_id)
    row = world.row(task.task_id)
    assert row.state == "cancelled" and row.cancel_reason == "too_many_rejections"
    assert world.notifier.notices == [
        Notice(task_id=task.task_id, kind="cancelled", reason="too_many_rejections")
    ]


async def test_permanent_cancels_at_once_and_notifies(world: World) -> None:
    task = await world.ai_task()
    await world.hello()
    await world.ack(task.task_id, status="rejected", kind="permanent", reason="not_allowed")
    row = world.row(task.task_id)
    assert row.state == "cancelled" and row.cancel_reason == "permanent"
    assert world.notifier.notices == [
        Notice(task_id=task.task_id, kind="cancelled", reason="permanent")
    ]


async def test_ack_for_a_task_not_waiting_changes_nothing(world: World) -> None:
    task = await world.ai_task()
    await world.accepted(task.task_id)
    await world.accepted("t-20261202-0042")
    assert world.state(task.task_id) == "queued"


# --- result ----------------------------------------------------------------------


async def test_result_finishes_notifies_and_posts_the_next(world: World) -> None:
    first = await world.ai_task()
    second = await world.ai_task()
    await world.hello()
    await world.accepted(first.task_id)
    await world.result(first.task_id)
    assert world.state(first.task_id) == "done"
    assert world.notifier.notices == [Notice(task_id=first.task_id, kind="finished", reason="done")]
    assert world.posted_ids() == [first.task_id, second.task_id]


async def test_last_result_gets_idle(world: World) -> None:
    task = await world.ai_task()
    await world.hello()
    await world.accepted(task.task_id)
    await world.result(task.task_id)
    assert world.board.idles()[-1].boot_id == BOOT_ID


async def test_second_result_changes_nothing_and_posts_nothing(world: World) -> None:
    task = await world.ai_task()
    await world.hello()
    await world.accepted(task.task_id)
    await world.result(task.task_id)
    before = (world.row(task.task_id), len(world.board.posts), len(world.notifier.notices))
    await world.result(task.task_id, "error")
    after = (world.row(task.task_id), len(world.board.posts), len(world.notifier.notices))
    assert after == before


async def test_limit_cancels_the_queued_ai_tasks_and_gets_idle(world: World) -> None:
    first = await world.ai_task()
    rest = [await world.ai_task(), await world.ai_task()]
    await world.hello()
    await world.accepted(first.task_id)
    await world.result(first.task_id, "limit")
    for row in rest:
        assert world.row(row.task_id).cancel_reason == "limit"
    assert len(world.board.idles()) == 1
    assert [n.reason for n in world.notifier.notices] == ["limit", "limit", "limit"]


# --- 投稿の確認 ---


@pytest.mark.parametrize(
    ("author", "webhook"),
    [(PI_BOT, None), (333333333333333333, None), (LINUX_BOT, 444444444444444444)],
)
async def test_posts_not_from_the_linux_board_bot_are_dropped(
    world: World, author: int, webhook: int | None
) -> None:
    task = await world.ai_task()
    await world.hello()
    content = env.encode(env.Ack(task_id=task.task_id, status="accepted")).content
    await world.receive(content, author=author, webhook=webhook)
    assert world.state(task.task_id) == "posted"


@pytest.mark.parametrize(
    "content",
    [
        "SBX2 {broken",
        "ただの文",
        # dispatch 自身の投稿（連絡用チャンネルからは、自分の投稿も受信する）
        env.encode(env.Idle(expires=START, boot_id="0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0")).content,
    ],
)
async def test_other_posts_change_nothing(world: World, content: str) -> None:
    await world.receive(content)
    assert world.board.posts == []


async def test_every_received_post_is_kept_as_it_was(world: World) -> None:
    await world.receive("ただの文", author=333333333333333333)
    await world.hello()
    posts = world.store.board_posts()
    assert posts[0].content == "ただの文"
    assert len(posts) == 2


async def test_board_failure_does_not_stop_dispatch(world: World) -> None:
    task = await world.ai_task()
    world.board.fail = lambda _content: True
    await world.hello()
    assert world.state(task.task_id) == "posted"
    world.board.fail = lambda _content: False
    await world.hello()
    assert world.posted_ids() == [task.task_id]


# --- 予約 ---


async def test_boot_windows_cancels_only_the_queued_ai_tasks(world: World) -> None:
    running = await world.ai_task()
    queued = await world.ai_task()
    await world.hello()
    await world.accepted(running.task_id)
    await world.confirmed("boot_windows")
    assert world.state(running.task_id) == "accepted"
    assert world.row(queued.task_id).cancel_reason == "boot_windows"
    assert world.notifier.notices == [
        Notice(task_id=queued.task_id, kind="cancelled", reason="boot_windows")
    ]


async def test_shutdown_is_posted_at_once_even_while_working(world: World) -> None:
    running = await world.ai_task()
    await world.hello()
    await world.accepted(running.task_id)
    shutdown = await world.confirmed("shutdown")
    assert world.posted_ids() == [running.task_id, shutdown.task_id]
    task = world.board.tasks()[-1]
    assert task.expires == START + CONFIG.queue.shutdown_expires
    await world.ack(shutdown.task_id)
    assert world.state(shutdown.task_id) == "done"


async def test_shutdown_without_reply_is_cancelled_at_expires_and_never_reposted(
    world: World,
) -> None:
    shutdown = await world.confirmed("shutdown")
    world.clock.advance(CONFIG.queue.shutdown_expires.total_seconds() - 1)
    await world.dispatcher.check()
    assert world.state(shutdown.task_id) == "posted"
    await world.hello()
    assert world.posted_ids() == [shutdown.task_id]  # 出し直さない（idle が出る）
    world.clock.advance(1)
    await world.dispatcher.check()
    assert world.row(shutdown.task_id).cancel_reason == "expired"
    assert world.notifier.notices[-1] == Notice(
        task_id=shutdown.task_id, kind="cancelled", reason="expired"
    )


async def test_shutdown_is_refused_before_the_clock_is_synced(store: st.StateStore) -> None:
    world = World(store, synced=False)
    with pytest.raises(dp.DispatchError):
        await world.confirmed("shutdown")
    assert store.tasks(st.STATES) == []


# --- 期限 ------------------------------------------------------------------------


async def test_queued_task_expires_after_the_queue_ttl(world: World) -> None:
    task = await world.ai_task()
    world.clock.advance(CONFIG.queue.queue_ttl.total_seconds() - 1)
    await world.dispatcher.check()
    assert world.state(task.task_id) == "queued"
    world.clock.advance(1)
    await world.dispatcher.check()
    assert world.row(task.task_id).cancel_reason == "queue_expired"


async def test_no_response_counts_from_the_last_activity(world: World) -> None:
    task = await world.ai_task()
    await world.hello()
    world.clock.advance(CONFIG.queue.no_response.total_seconds() - 60)
    await world.accepted(task.task_id)  # ack で数え直す
    world.clock.advance(120)
    await world.dispatcher.check()
    assert world.state(task.task_id) == "accepted"
    world.clock.advance(CONFIG.queue.no_response.total_seconds())
    await world.dispatcher.check()
    assert world.row(task.task_id).cancel_reason == "no_response"
    assert world.notifier.notices[-1].reason == "no_response"


async def test_awaiting_boot_expires(world: World) -> None:
    boot = await world.confirmed("boot_windows")
    await world.hello()
    await world.ack(boot.task_id)
    world.clock.advance(CONFIG.queue.awaiting_boot.total_seconds())
    await world.dispatcher.check()
    assert world.row(boot.task_id).cancel_reason == "boot_expired"


# --- 時刻が合うまで ------------------------------------------------------------------


async def test_nothing_is_posted_until_the_clock_is_synced(store: st.StateStore) -> None:
    world = World(store, synced=False)
    world.board.push(env.encode(env.Hello(boot_id=BOOT_ID, last_task_id=None)).content)
    running = asyncio.ensure_future(world.dispatcher.run())
    for _ in range(20):
        await asyncio.sleep(0)
    assert world.board.posts == []
    world.clock.set_synced()
    for _ in range(50):
        await asyncio.sleep(0)
        if world.board.posts:
            break
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert len(world.board.idles()) == 1

"""``supervisor`` の処理の流れのテスト（sbx.linux.supervisor）

Discord、systemd、時計をモックに置き換えて確認する。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fakes import (
    BOOT_ID,
    COLLECT_CONFIG,
    GB,
    PI_BOT,
    START,
    FakeBoard,
    FakeClock,
    FakeCollector,
    FakeSystem,
)

from sbx.common import envelope as env
from sbx.common import gates
from sbx.linux import config as cfg
from sbx.linux import supervisor as sup
from sbx.linux.records import RecordStore, TaskRecord

LINUX_BOT = 222222222222222222
WEBHOOK = 555555555555555555
VERSIONS = env.Versions(instruction="md5-a", spec="md5-b")

pytestmark = pytest.mark.asyncio

NO_INSTRUCTION = "指示がないので電源を切ります"
SEAT0 = "画面にログインしている人がいるので、電源を切らずに待ちます"

CONFIG = cfg.SupervisorConfig(
    gates=gates.GateConfig(
        pi_board_bot_id=PI_BOT,
        expires_skew=timedelta(seconds=120),
        instruction_folder_ids=frozenset({"fake-instruction-folder"}),
        spec_folder_ids=frozenset({"fake-spec-folder"}),
        models=frozenset({"fake-model"}),
        min_free_disk_bytes=50 * GB,
    ),
    timing=cfg.Timing(
        discord_connect_timeout=timedelta(seconds=300),
        hello_reply_timeout=timedelta(seconds=300),
        next_task_timeout=timedelta(seconds=240),
        service_poll_interval=timedelta(seconds=10),
    ),
    summary_chars=500,
    notices=cfg.Notices(
        no_instruction=NO_INSTRUCTION,
        seat0_session=SEAT0,
        broken_record="記録 {task_id} が壊れていました",
    ),
    collect=COLLECT_CONFIG,
    outcome=cfg.OutcomeConfig(limit_markers=()),
    drive=cfg.DriveConfig(
        reports_folder="sbx-reports", artifacts_folder="sbx-artifacts", warn_bytes=12 * GB
    ),
)


# --- モック ---


class FakeHandlers:
    """作業の処理のモック"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.release = asyncio.Event()
        self.release.set()
        self.on_start: Callable[[env.Task], None] = lambda _task: None
        self.error: Exception | None = None
        #: 作業が返す終わり方（``boot_windows`` で再起動したときの ``Finish.REBOOT`` など）
        self.finish: dict[str, sup.Finish | None] = {}
        #: 取り消された作業の ``task_id``
        self.cancelled: list[str] = []

    async def _run(self, task: env.Task) -> sup.Finish | None:
        self.calls.append((task.action, task.task_id))
        self.on_start(task)
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.append(task.task_id)
            raise
        if self.error is not None:
            raise self.error
        return self.finish.get(task.action)

    def mapping(self) -> dict[str, sup.TaskHandler]:
        return {action: self._run for action in env.ACTIONS}


# --- 組み立て ----------------------------------------------------------------


class World:
    def __init__(self, store: RecordStore, *, seat0: bool = False) -> None:
        self.store = store
        self.board = FakeBoard()
        self.system = FakeSystem(seat0=seat0)
        self.clock = FakeClock()
        self.handlers = FakeHandlers()
        self.collect = FakeCollector()

    def supervisor(self) -> sup.Supervisor:
        return sup.Supervisor(
            config=CONFIG,
            store=self.store,
            board=self.board,
            system=self.system,
            clock=self.clock,
            handlers=self.handlers.mapping(),
            collect=self.collect,
        )

    async def run(self) -> sup.Finish:
        return await asyncio.wait_for(self.supervisor().run(), timeout=5)

    async def run_until_stuck(self) -> None:
        """電源を切らずに待ち続けることを確かめる（時間内に終わらない）。"""
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(self.supervisor().run(), timeout=0.2)

    def reply_to_hello(self, *contents: str) -> None:
        """``dispatch`` のモック。``hello`` を受け取ると、指定した投稿を返す。"""
        previous = self.board.on_post

        def respond(content: str) -> None:
            previous(content)
            if content.startswith(env.PREFIX) and isinstance(env.parse(content), env.Hello):
                for item in contents:
                    self.board.push(item)

        self.board.on_post = respond

    def after_post(self, predicate: Callable[[str], bool], action: Callable[[], None]) -> None:
        previous = self.board.on_post

        def hook(content: str) -> None:
            previous(content)
            if predicate(content):
                action()

        self.board.on_post = hook


@pytest.fixture
def store(tmp_path: Path) -> RecordStore:
    directory = tmp_path / "tasks"
    directory.mkdir(mode=0o700)
    return RecordStore(directory)


@pytest.fixture
def world(store: RecordStore) -> World:
    return World(store)


def task(
    task_id: str = "t-20261202-0001",
    action: str = "ai_task",
    *,
    expires: datetime = START + timedelta(minutes=5),
    model: str = "fake-model",
) -> str:
    if action == "ai_task":
        message = env.Task(
            task_id=task_id,
            action=action,
            expires=expires,
            source="gdrive",
            instruction_id="fake-instruction-id",
            spec_id="fake-spec-id",
            model=model,
        )
    else:
        message = env.Task(task_id=task_id, action=action, expires=expires)
    return env.encode(message).content


def idle(boot_id: str = BOOT_ID, *, expires: datetime = START + timedelta(minutes=5)) -> str:
    return env.encode(env.Idle(expires=expires, boot_id=boot_id)).content


def is_hello(content: str) -> bool:
    return content.startswith(env.PREFIX) and isinstance(env.parse(content), env.Hello)


def acks(board: FakeBoard) -> list[env.Ack]:
    return [m for m in board.messages() if isinstance(m, env.Ack)]


def accepted_record(task_id: str) -> TaskRecord:
    ack = env.Ack(task_id=task_id, status="accepted", versions=VERSIONS)
    return TaskRecord.accepted(env.parse(task(task_id)), ack)  # type: ignore[arg-type]


def done_unposted(task_id: str) -> TaskRecord:
    result = env.Result(task_id=task_id, outcome="done", summary="完了")
    return accepted_record(task_id).to_done(result, summary_limit=500)


# --- 起動から hello まで ---------------------------------------------------------


async def test_hello_carries_boot_id_and_last_task_id(world: World) -> None:
    world.store.save(done_unposted("t-20261202-0003").mark_result_posted())
    world.reply_to_hello(idle())
    await world.run()

    hello = world.board.messages()[0]
    assert hello == env.Hello(boot_id=BOOT_ID, last_task_id="t-20261202-0003")


async def test_hello_without_any_task_has_null_last_task_id(world: World) -> None:
    world.reply_to_hello(idle())
    await world.run()
    assert world.board.messages()[0] == env.Hello(boot_id=BOOT_ID, last_task_id=None)


async def test_unposted_result_is_resent_before_hello(world: World) -> None:
    world.store.save(done_unposted("t-20261202-0001"))
    world.reply_to_hello(idle())
    await world.run()

    first, second = world.board.messages()[:2]
    assert isinstance(first, env.Result) and first.task_id == "t-20261202-0001"
    assert isinstance(second, env.Hello)
    saved = world.store.load("t-20261202-0001")
    assert saved is not None and saved.result_posted


async def test_accepted_left_over_reports_error_once_before_hello(world: World) -> None:
    world.store.save(accepted_record("t-20261202-0001"))
    world.reply_to_hello(idle())
    await world.run()

    results = [m for m in world.board.messages() if isinstance(m, env.Result)]
    assert len(results) == 1
    assert results[0].outcome == "error"
    assert results[0].reason == "interrupted_before_start"

    # 起動し直しても、もう出ない
    again = World(world.store)
    again.reply_to_hello(idle())
    await again.run()
    assert not any(isinstance(m, env.Result) for m in again.board.messages())


async def test_failed_result_post_is_kept_for_next_boot(world: World) -> None:
    world.store.save(done_unposted("t-20261202-0001"))
    world.board.fail = lambda content: '"type":"result"' in content
    world.reply_to_hello(idle())
    assert await world.run() is sup.Finish.IDLE

    saved = world.store.load("t-20261202-0001")
    assert saved is not None and saved.needs_result_post
    assert isinstance(world.board.messages()[0], env.Hello)


async def test_still_running_task_is_collected_after_service_stops(world: World) -> None:
    """``supervisor`` だけが再起動した場合は、AIの終了を待ってから成果物を検査する。"""
    world.store.save(accepted_record("t-20261202-0001").to_running(START))
    world.system.active = [True, True, True, False]
    world.reply_to_hello(idle())
    await world.run()

    assert world.collect.collected == ["t-20261202-0001"]
    assert world.clock.slept[:2] == [10, 10]
    first, second = world.board.messages()[:2]
    assert isinstance(first, env.Result) and first.summary == "回収しました"
    assert isinstance(second, env.Hello)


# --- Discordにつながらない ------------------------------------------------------


async def test_no_discord_for_5_minutes_powers_off(world: World) -> None:
    world.board.connected.clear()
    world.store.save(done_unposted("t-20261202-0001"))

    assert await world.run() is sup.Finish.NO_DISCORD
    assert world.system.powered_off == 1
    assert world.clock.slept == [300]
    assert world.board.posts == []
    # 復旧は接続した後に行うため、まだ何も処理していない
    saved = world.store.load("t-20261202-0001")
    assert saved is not None and saved.needs_result_post


async def test_no_discord_with_seat0_session_does_not_power_off(store: RecordStore) -> None:
    world = World(store, seat0=True)
    world.board.connected.clear()
    await world.run_until_stuck()
    assert world.system.powered_off == 0


# --- hello への返事 --------------------------------------------------------------


async def test_idle_posts_notice_and_powers_off(world: World) -> None:
    world.reply_to_hello(idle())
    assert await world.run() is sup.Finish.IDLE
    assert world.board.contents[-1] == NO_INSTRUCTION
    assert world.system.powered_off == 1


async def test_no_reply_to_hello_for_5_minutes_powers_off(world: World) -> None:
    assert await world.run() is sup.Finish.NO_REPLY
    assert world.clock.slept == [300]
    assert world.board.contents[-1] == NO_INSTRUCTION
    assert world.system.powered_off == 1


async def test_idle_with_seat0_session_keeps_waiting(store: RecordStore) -> None:
    world = World(store, seat0=True)
    world.reply_to_hello(idle())
    await world.run_until_stuck()

    assert world.system.powered_off == 0
    assert world.board.contents[-1] == SEAT0
    assert NO_INSTRUCTION not in world.board.contents


async def test_no_reply_with_seat0_session_keeps_waiting(store: RecordStore) -> None:
    world = World(store, seat0=True)
    await world.run_until_stuck()
    assert world.system.powered_off == 0
    assert world.board.contents[-1] == SEAT0


async def test_tasks_are_still_taken_after_seat0_kept_power_on(store: RecordStore) -> None:
    world = World(store, seat0=True)
    world.reply_to_hello(idle())
    world.after_post(lambda c: c == SEAT0, lambda: world.board.push(task(action="shutdown")))

    assert await world.run() is sup.Finish.SHUTDOWN
    assert world.handlers.calls == [("shutdown", "t-20261202-0001")]


async def test_idle_for_other_boot_is_ignored(world: World) -> None:
    world.reply_to_hello(idle("11111111-2222-3333-4444-555555555555"))
    assert await world.run() is sup.Finish.NO_REPLY


async def test_posts_before_hello_are_not_read(world: World) -> None:
    """起動時に古い履歴を読むと、昔の task に expired を返してしまう。"""
    world.board.push(task("t-20261201-0001", expires=START - timedelta(days=1)))
    world.board.push(idle())
    world.reply_to_hello()
    assert await world.run() is sup.Finish.NO_REPLY
    assert acks(world.board) == []


# --- 実行前チェックの応答 ---


@pytest.mark.parametrize(
    ("author", "webhook"),
    [(LINUX_BOT, None), (PI_BOT, WEBHOOK)],
)
async def test_posts_failing_gate3_get_no_reply(world: World, author: int, webhook: int) -> None:
    world.after_post(is_hello, lambda: world.board.push(task(), author=author, webhook=webhook))
    assert await world.run() is sup.Finish.NO_REPLY
    assert acks(world.board) == []
    assert world.handlers.calls == []


async def test_expired_task_is_rejected_as_transient_and_not_recorded(world: World) -> None:
    world.reply_to_hello(task(expires=START - timedelta(minutes=3)))
    await world.run()

    assert acks(world.board) == [
        env.Ack(task_id="t-20261202-0001", status="rejected", kind="transient", reason="expired")
    ]
    assert world.store.load("t-20261202-0001") is None
    assert world.handlers.calls == []


async def test_permanent_rejection_is_recorded_with_ack(world: World) -> None:
    world.reply_to_hello(task(model="other-model"))
    await world.run()

    [ack] = acks(world.board)
    assert (ack.kind, ack.reason) == ("permanent", "model_not_allowed")
    saved = world.store.load("t-20261202-0001")
    assert saved is not None and saved.state == "rejected" and saved.ack == ack


async def test_processed_task_gets_the_same_ack_and_does_not_run(world: World) -> None:
    ack = env.Ack(task_id="t-20261202-0001", status="accepted", versions=VERSIONS)
    record = TaskRecord.accepted(env.parse(task()), ack)  # type: ignore[arg-type]
    world.store.save(record.to_done(env.Result("t-20261202-0001", "done"), summary_limit=500))
    world.store.save(world.store.load("t-20261202-0001").mark_result_posted())  # type: ignore[union-attr]
    world.reply_to_hello(task())
    await world.run()

    assert [a for a in acks(world.board)] == [ack]
    assert world.board.contents[-2] == record.ack_post
    assert world.handlers.calls == []


async def test_low_disk_is_rejected_as_transient(world: World) -> None:
    world.system.free_disk = 10 * GB
    world.reply_to_hello(task())
    await world.run()
    [ack] = acks(world.board)
    assert (ack.kind, ack.reason) == ("transient", "disk_low")


# --- 作業 --------------------------------------------------------------------


async def test_accepted_task_goes_to_its_handler(world: World) -> None:
    world.reply_to_hello(task())
    await world.run()
    assert world.handlers.calls == [("ai_task", "t-20261202-0001")]


async def test_second_task_while_running_is_rejected_busy(world: World) -> None:
    world.handlers.release.clear()
    world.reply_to_hello(task("t-20261202-0001"))

    def on_start(started: env.Task) -> None:
        if started.task_id == "t-20261202-0001":
            world.board.push(task("t-20261202-0002"))
            world.board.push(task("t-20261202-0003", "boot_windows"))

    world.handlers.on_start = on_start
    world.after_post(
        lambda c: '"task_id":"t-20261202-0003"' in c, lambda: world.handlers.release.set()
    )
    assert await world.run() is sup.Finish.NO_REPLY

    assert [(a.task_id, a.reason) for a in acks(world.board)] == [
        ("t-20261202-0002", "busy"),
        ("t-20261202-0003", "busy"),
    ]
    assert world.handlers.calls == [("ai_task", "t-20261202-0001")]


async def test_no_timeout_while_task_runs_then_wait_for_next(world: World) -> None:
    """作業中は時間切れにしない。終わってから次の task／idle を待つ。"""
    world.handlers.release.clear()
    world.reply_to_hello(task())
    world.handlers.on_start = lambda _t: asyncio.get_running_loop().call_later(
        0.01, world.handlers.release.set
    )
    assert await world.run() is sup.Finish.NO_REPLY
    assert world.clock.slept == [240]
    assert world.board.contents[-1] == NO_INSTRUCTION


async def test_idle_after_task_powers_off(world: World) -> None:
    world.reply_to_hello(task())
    world.handlers.on_start = lambda _t: world.board.push(idle())
    assert await world.run() is sup.Finish.IDLE


async def test_idle_while_task_runs_is_ignored(world: World) -> None:
    """作業中に idle が来ても電源を切らない（作業を壊さない）。"""
    world.handlers.release.clear()
    world.reply_to_hello(task())

    def on_start(_task: env.Task) -> None:
        world.board.push(idle())
        asyncio.get_running_loop().call_later(0.05, world.handlers.release.set)

    world.handlers.on_start = on_start
    assert await world.run() is sup.Finish.NO_REPLY
    assert world.board.contents.count(NO_INSTRUCTION) == 1


async def test_shutdown_is_taken_even_while_task_runs(world: World) -> None:
    world.handlers.release.clear()
    world.reply_to_hello(task())

    def on_start(started: env.Task) -> None:
        if started.action == "ai_task":
            world.board.push(task("t-20261202-0002", "shutdown"))
        else:
            world.handlers.release.set()

    world.handlers.on_start = on_start
    assert await world.run() is sup.Finish.SHUTDOWN
    assert world.handlers.calls == [
        ("ai_task", "t-20261202-0001"),
        ("shutdown", "t-20261202-0002"),
    ]


async def test_shutdown_cancels_the_running_task_before_its_handler(world: World) -> None:
    """実行中の作業を ``stopped`` として記録できるように、先に処理を中止する。"""
    world.handlers.release.clear()
    world.reply_to_hello(task())
    seen: list[list[str]] = []

    def on_start(started: env.Task) -> None:
        if started.action == "ai_task":
            world.board.push(task("t-20261202-0002", "shutdown"))
        else:
            seen.append(list(world.handlers.cancelled))
            world.handlers.release.set()

    world.handlers.on_start = on_start
    assert await world.run() is sup.Finish.SHUTDOWN
    assert seen == [["t-20261202-0001"]]


async def test_boot_windows_that_reboots_ends_the_supervisor(world: World) -> None:
    world.handlers.finish["boot_windows"] = sup.Finish.REBOOT
    world.reply_to_hello(task(action="boot_windows"))
    assert await world.run() is sup.Finish.REBOOT
    assert world.system.powered_off == 0
    assert not [c for c in world.board.contents if not c.startswith(env.PREFIX)]


async def test_boot_windows_that_could_not_reboot_waits_for_the_next_task(world: World) -> None:
    world.reply_to_hello(task(action="boot_windows"))
    assert await world.run() is sup.Finish.NO_REPLY
    assert world.handlers.calls == [("boot_windows", "t-20261202-0001")]
    assert world.system.powered_off == 1


async def test_handler_failure_stops_the_supervisor(world: World) -> None:
    """作業の処理で例外が発生したら終了し、systemdによる再起動と復旧に任せる。"""
    world.handlers.error = RuntimeError("boom")
    world.reply_to_hello(task())
    with pytest.raises(RuntimeError, match="boom"):
        await world.run()
    assert world.system.powered_off == 0


# --- 待ち時間 --------------------------------------------------------------------


async def test_ignored_posts_do_not_extend_the_wait(world: World) -> None:
    def later_spam() -> None:
        world.clock.advance(200)
        world.board.push(task(), webhook=WEBHOOK)

    world.after_post(is_hello, lambda: asyncio.get_running_loop().call_soon(later_spam))
    assert await world.run() is sup.Finish.NO_REPLY
    assert world.clock.slept == [100]


async def test_reply_to_a_task_restarts_the_wait(world: World) -> None:
    def later_task() -> None:
        world.clock.advance(200)
        world.board.push(task(model="other-model"))

    world.after_post(is_hello, lambda: asyncio.get_running_loop().call_soon(later_task))
    assert await world.run() is sup.Finish.NO_REPLY
    assert world.clock.slept == [240]


# --- 壊れた記録 ----------------------------------------------------------------


async def test_broken_record_at_boot_is_moved_notified_and_boot_continues(world: World) -> None:
    (world.store.directory / "t-20261202-0001.json").write_text("{broken", encoding="utf-8")
    world.reply_to_hello(idle())

    assert await world.run() is sup.Finish.IDLE
    assert "記録 t-20261202-0001 が壊れていました" in world.board.contents
    assert world.store.is_quarantined("t-20261202-0001")
    hello = next(m for m in world.board.messages() if isinstance(m, env.Hello))
    assert hello.last_task_id == "t-20261202-0001"


async def test_task_with_broken_record_is_not_run_and_gets_no_reply(world: World) -> None:
    def break_then_send() -> None:
        (world.store.directory / "t-20261202-0001.json").write_text("[]", encoding="utf-8")
        world.board.push(task())

    world.after_post(is_hello, break_then_send)
    assert await world.run() is sup.Finish.NO_REPLY

    assert acks(world.board) == []
    assert world.handlers.calls == []
    assert world.board.contents.count("記録 t-20261202-0001 が壊れていました") == 1
    assert world.store.is_quarantined("t-20261202-0001")


async def test_task_already_moved_aside_is_dropped_without_new_notice(world: World) -> None:
    (world.store.directory / "t-20261202-0001.json").write_text("{broken", encoding="utf-8")
    world.store.quarantine("t-20261202-0001")
    world.reply_to_hello(task())

    assert await world.run() is sup.Finish.NO_REPLY
    assert acks(world.board) == []
    assert world.handlers.calls == []
    assert not any("壊れていました" in c for c in world.board.contents)


# --- 組み立ての確かめ ----------------------------------------------------------


async def test_every_action_needs_a_handler(world: World) -> None:
    handlers = world.handlers.mapping()
    del handlers["boot_windows"]
    with pytest.raises(ValueError, match="boot_windows"):
        sup.Supervisor(
            config=CONFIG,
            store=world.store,
            board=world.board,
            system=world.system,
            clock=world.clock,
            handlers=handlers,
            collect=world.collect,
        )

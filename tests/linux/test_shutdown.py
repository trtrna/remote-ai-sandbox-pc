"""電源オフのテスト（sbx.linux.shutdown）"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest
from fakes import START, FakeBoard, FakeCollector, FakeSystem

from sbx.common import envelope as env
from sbx.linux import shutdown as sd
from sbx.linux.records import RecordStore, TaskRecord
from sbx.linux.recovery import recover

pytestmark = pytest.mark.asyncio

AI_ID = "t-20261202-0001"
SHUTDOWN_ID = "t-20261202-0002"
VERSIONS = env.Versions(instruction="md5-a", spec="rev-b")
SUMMARY_LIMIT = 50


def ai_task(task_id: str = AI_ID) -> env.Task:
    return env.Task(
        task_id=task_id,
        action="ai_task",
        expires=START + timedelta(minutes=5),
        source="gdrive",
        instruction_id="fake-instruction-id",
        spec_id="fake-spec-id",
        model="fake-model",
    )


def accepted(task_id: str = AI_ID) -> TaskRecord:
    ack = env.Ack(task_id=task_id, status="accepted", versions=VERSIONS)
    return TaskRecord.accepted(ai_task(task_id), ack)


SHUTDOWN = env.Task(task_id=SHUTDOWN_ID, action="shutdown", expires=START + timedelta(minutes=2))


class _Service:
    def __init__(self, system: FakeSystem) -> None:
        self.system = system

    def is_active(self) -> bool:
        return self.system.is_ai_task_active()


class World:
    def __init__(self, tmp_path: Path, *, seat0: bool = False) -> None:
        tasks = tmp_path / "tasks"
        tasks.mkdir(mode=0o700)
        self.store = RecordStore(tasks)
        self.board = FakeBoard()
        self.system = FakeSystem(seat0=seat0)
        self.outbox_root = tmp_path / "ai-outbox"
        self.outbox_root.mkdir()
        self.tmp = tmp_path
        self.posts_at_power_off: int | None = None
        original = self.system.power_off

        async def power_off() -> None:
            self.posts_at_power_off = len(self.board.posts)
            await original()

        self.system.power_off = power_off  # type: ignore[method-assign]

    def running(self, task_id: str = AI_ID) -> TaskRecord:
        record = accepted(task_id).to_running(START)
        self.store.save(record)
        return record

    def progress(self, content: str | bytes, task_id: str = AI_ID) -> Path:
        directory = self.outbox_root / task_id
        directory.mkdir(exist_ok=True)
        path = directory / "progress.md"
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    async def run(self) -> None:
        runner = sd.ShutdownRunner(
            store=self.store,
            board=self.board,
            system=self.system,
            outbox_root=self.outbox_root,
            summary_limit=SUMMARY_LIMIT,
        )
        await runner(SHUTDOWN)

    def system_service(self) -> _Service:
        return _Service(self.system)

    def stopped(self) -> env.Result:
        results = self.board.results()
        assert len(results) == 1
        return results[0]


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


# --- 実行中の作業がない場合 ---


async def test_shutdown_is_recorded_done_before_its_ack(world: World) -> None:
    states: list[str | None] = []

    def look(_content: str) -> None:
        record = world.store.load(SHUTDOWN_ID)
        states.append(None if record is None else record.state)

    world.board.on_post = look
    await world.run()
    assert states == ["done"]
    assert world.board.acks() == [env.Ack(task_id=SHUTDOWN_ID, status="accepted")]


async def test_shutdown_without_running_task_acks_and_powers_off(world: World) -> None:
    await world.run()
    assert len(world.board.posts) == 1
    assert world.board.results() == []
    assert world.system.powered_off == 1


async def test_shutdown_powers_off_even_with_seat0_session(tmp_path: Path) -> None:
    """自動の電源オフではないので、画面にログインしている人がいても切る。"""
    world = World(tmp_path, seat0=True)
    await world.run()
    assert world.system.powered_off == 1


async def test_shutdown_powers_off_even_when_the_board_fails(world: World) -> None:
    world.running()
    world.board.fail = lambda _content: True
    await world.run()
    assert world.system.powered_off == 1
    # 投稿できなかった result は、次に起動したときに送り直す
    record = world.store.load(AI_ID)
    assert record is not None and record.needs_result_post


# --- 実行中の作業がある場合 ---


async def test_running_task_gets_stopped_result_with_progress_head(world: World) -> None:
    world.running()
    world.progress("見出し\n- 半分まで作りました\n" + "続き" * 100)
    await world.run()
    result = world.stopped()
    assert result.task_id == AI_ID
    assert result.outcome == "stopped"
    assert result.versions == VERSIONS
    assert result.summary.startswith("見出し\n- 半分まで作りました")
    assert len(result.summary) <= SUMMARY_LIMIT
    assert result.location is None
    assert result.warnings == ()


async def test_ack_first_then_stopped_then_power_off(world: World) -> None:
    world.running()
    world.progress("途中")
    await world.run()
    kinds = [type(m).__name__ for m in world.board.messages()]
    assert kinds == ["Ack", "Result"]
    assert world.board.acks()[0].task_id == SHUTDOWN_ID
    assert world.posts_at_power_off == 2


async def test_stopped_task_is_done_before_its_result_is_posted(world: World) -> None:
    world.running()
    world.progress("途中")
    states: list[str] = []

    def look(content: str) -> None:
        if '"type":"result"' in content:
            record = world.store.load(AI_ID)
            assert record is not None
            states.append(record.state)

    world.board.on_post = look
    await world.run()
    assert states == ["done"]
    record = world.store.load(AI_ID)
    assert record is not None and record.state == "done" and not record.needs_result_post


async def test_accepted_task_that_had_not_started_is_also_stopped(world: World) -> None:
    world.store.save(accepted())
    await world.run()
    assert world.stopped().outcome == "stopped"
    record = world.store.load(AI_ID)
    assert record is not None and record.state == "done"


async def test_restart_after_shutdown_does_not_post_the_result_again(world: World) -> None:
    world.running()
    world.progress("途中")
    await world.run()
    collector = FakeCollector()
    recovery = await recover(
        world.store, service=world.system_service(), collect=collector, summary_limit=500
    )
    assert recovery.pending == []
    assert collector.collected == []


async def test_finished_task_with_unposted_result_is_posted_before_power_off(
    world: World,
) -> None:
    result = env.Result(task_id=AI_ID, outcome="done", summary="完了")
    world.store.save(accepted().to_running(START).to_done(result, summary_limit=500))
    await world.run()
    assert [r.outcome for r in world.board.results()] == ["done"]
    assert world.posts_at_power_off == 2


async def test_finished_and_rejected_records_are_left_alone(world: World) -> None:
    result = env.Result(task_id=AI_ID, outcome="done", summary="完了")
    done = accepted().to_running(START).to_done(result, summary_limit=500)
    world.store.save(done.mark_result_posted())
    await world.run()
    assert world.board.results() == []


async def test_broken_record_is_left_for_the_next_boot(world: World) -> None:
    """壊れた記録は変更せずに電源を切り、次の起動時の復旧に任せる。"""
    (world.store.directory / "t-20261202-0003.json").write_text("{broken", encoding="utf-8")
    await world.run()
    assert (world.store.directory / "t-20261202-0003.json").exists()
    assert world.system.powered_off == 1


# --- progress.md -----------------------------------------------------------------


async def test_missing_progress_gives_empty_summary_and_warning(world: World) -> None:
    world.running()
    await world.run()
    result = world.stopped()
    assert result.summary == ""
    assert result.warnings == (sd.NO_PROGRESS,)


async def test_progress_link_is_not_followed(world: World) -> None:
    world.running()
    target = world.tmp / "secret.txt"
    target.write_text("リンクの先", encoding="utf-8")
    (world.outbox_root / AI_ID).mkdir()
    os.symlink(target, world.outbox_root / AI_ID / "progress.md")
    await world.run()
    result = world.stopped()
    assert result.summary == ""
    assert result.warnings == (sd.UNREADABLE_PROGRESS,)


async def test_outbox_link_is_not_followed(world: World) -> None:
    world.running()
    elsewhere = world.tmp / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "progress.md").write_text("リンクの先", encoding="utf-8")
    os.symlink(elsewhere, world.outbox_root / AI_ID)
    await world.run()
    assert world.stopped().summary == ""


async def test_progress_that_is_a_directory_is_unreadable(world: World) -> None:
    world.running()
    (world.outbox_root / AI_ID / "progress.md").mkdir(parents=True)
    await world.run()
    assert world.stopped().warnings == (sd.UNREADABLE_PROGRESS,)


async def test_long_progress_is_cut_without_broken_characters(world: World) -> None:
    world.running()
    world.progress("あ" * 100_000)
    await world.run()
    summary = world.stopped().summary
    assert 0 < len(summary) <= SUMMARY_LIMIT
    assert "�" not in summary


async def test_progress_that_is_not_utf8_is_still_shown(world: World) -> None:
    world.running()
    world.progress(b"half \xff done")
    await world.run()
    assert world.stopped().summary.startswith("half")


async def test_control_characters_in_progress_are_removed(world: World) -> None:
    world.running()
    world.progress("途中\x1b[31m赤\x07")
    await world.run()
    summary = world.stopped().summary
    assert "\x1b" not in summary and "\x07" not in summary


async def test_progress_of_another_task_is_not_used(world: World) -> None:
    world.running()
    world.progress("別のタスク", task_id="t-20261202-0009")
    await world.run()
    assert world.stopped().summary == ""

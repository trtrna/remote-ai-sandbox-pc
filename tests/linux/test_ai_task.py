"""AIの作業の流れのテスト（sbx.linux.ai_task）"""

from __future__ import annotations

import json
import os
import stat
from datetime import timedelta
from pathlib import Path

import pytest
from fakes import START, FakeBoard, FakeClock, FakeCollector, FakeDrive, FakeSystem

from sbx.common import envelope as env
from sbx.common import gates
from sbx.linux import ai_task, recovery
from sbx.linux.ports import BoardError, DriveFile
from sbx.linux.records import RecordStore, TaskRecord

pytestmark = pytest.mark.asyncio

TASK_ID = "t-20261202-0001"
INSTRUCTION = DriveFile(
    content="# 命令書\n作ってください\n".encode(),
    version="md5-instruction",
    parents=frozenset({"fake-instruction-folder"}),
)
SPEC = DriveFile(content=b"# spec\n", version="rev-spec", parents=frozenset({"fake-spec-folder"}))
GATES = gates.GateConfig(
    pi_board_bot_id=111111111111111111,
    expires_skew=timedelta(seconds=120),
    instruction_folder_ids=frozenset({"fake-instruction-folder"}),
    spec_folder_ids=frozenset({"fake-spec-folder"}),
    models=frozenset({"fake-model"}),
    min_free_disk_bytes=0,
)
POLL = timedelta(seconds=10)


def task(task_id: str = TASK_ID) -> env.Task:
    return env.Task(
        task_id=task_id,
        action="ai_task",
        expires=START + timedelta(minutes=5),
        source="gdrive",
        instruction_id="fake-instruction-id",
        spec_id="fake-spec-id",
        model="fake-model",
    )


class World:
    def __init__(self, tmp_path: Path) -> None:
        tasks = tmp_path / "tasks"
        tasks.mkdir(mode=0o700)
        self.inbox = tmp_path / "ai-inbox"
        self.inbox.mkdir(mode=0o750)
        self.store = RecordStore(tasks)
        self.board = FakeBoard()
        self.drive = FakeDrive({"fake-instruction-id": INSTRUCTION, "fake-spec-id": SPEC})
        self.system = FakeSystem()
        self.clock = FakeClock()
        self.collect = FakeCollector()
        self.events: list[str] = []

    def runner(self) -> ai_task.AiTaskRunner:
        return ai_task.AiTaskRunner(
            store=self.store,
            board=self.board,
            drive=self.drive,
            system=self.system,
            clock=self.clock,
            inbox=self.inbox,
            collect=self.collect,
            summary_limit=500,
            poll_interval=POLL,
            gate_config=GATES,
        )

    async def run(self, task_: env.Task | None = None) -> None:
        await self.runner()(task_ or task())

    def record(self) -> TaskRecord | None:
        return self.store.load(TASK_ID)

    def system_service(self) -> recovery.AiTaskService:
        """復旧の処理に渡す、``ai-task.service`` の状態（停止中）"""

        class Stopped:
            def is_active(self) -> bool:
                return False

        return Stopped()


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


# --- 順番 --------------------------------------------------------------------


async def test_steps_happen_in_documented_order(world: World) -> None:
    """Driveから読む → inbox → 記録 → ack → 記録を running → 起動 → 終わりを待つ → result。"""
    seen: list[tuple[str, str | None, bool]] = []

    def on_post(content: str) -> None:
        record = world.record()
        kind = type(env.parse(content)).__name__
        seen.append((kind, record.state if record else None, (world.inbox / "task.json").exists()))

    def on_start() -> None:
        record = world.record()
        seen.append(("start", record.state if record else None, True))

    world.board.on_post = on_post
    world.system.on_start = on_start
    await world.run()

    assert world.drive.read_ids == ["fake-instruction-id", "fake-spec-id"]
    assert seen == [
        ("Ack", "accepted", True),
        ("start", "running", True),
        ("Result", "done", True),
    ]


async def test_ack_carries_versions_read_from_drive(world: World) -> None:
    await world.run()
    [ack] = world.board.acks()
    assert ack == env.Ack(
        task_id=TASK_ID,
        status="accepted",
        versions=env.Versions(instruction="md5-instruction", spec="rev-spec"),
    )
    record = world.record()
    assert record is not None and record.ack == ack


async def test_running_record_has_start_time(world: World) -> None:
    states: list[TaskRecord] = []
    world.system.on_start = lambda: states.append(world.record())  # type: ignore[arg-type]
    await world.run()
    assert states[0].state == "running"
    assert states[0].started_at == START


async def test_waits_until_service_stops_then_collects_once(world: World) -> None:
    world.system.runs_for = 3
    await world.run()

    assert world.clock.slept == [10, 10, 10]
    assert world.collect.collected == [TASK_ID]
    [result] = world.board.results()
    assert result.summary == "回収しました"
    record = world.record()
    assert record is not None and record.state == "done" and record.result_posted


# --- inbox ---------------------------------------------------------------------


async def test_inbox_gets_task_json_and_both_documents(world: World) -> None:
    await world.run()

    assert sorted(p.name for p in world.inbox.iterdir()) == ["task.json", "仕様書.md", "命令書.md"]
    data = json.loads((world.inbox / "task.json").read_text(encoding="utf-8"))
    assert data == {"v": 1, "task_id": TASK_ID, "model": "fake-model"}
    assert (world.inbox / "task.json").read_text(encoding="utf-8") == (
        '{"v":1,"task_id":"t-20261202-0001","model":"fake-model"}'
    )
    # 中身は解釈せず、そのまま渡す
    assert (world.inbox / "命令書.md").read_bytes() == INSTRUCTION.content
    assert (world.inbox / "仕様書.md").read_bytes() == SPEC.content


async def test_inbox_files_are_0640_and_in_inbox_group(world: World) -> None:
    await world.run()
    group = world.inbox.stat().st_gid
    for path in world.inbox.iterdir():
        info = path.lstat()
        assert stat.S_ISREG(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o640
        assert info.st_gid == group


async def test_inbox_is_emptied_without_following_links(world: World, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    (world.inbox / "old.md").write_text("old", encoding="utf-8")
    (world.inbox / "old-dir").mkdir()
    (world.inbox / "old-dir" / "x").write_text("x", encoding="utf-8")
    os.symlink(outside, world.inbox / "link")
    os.symlink(outside / "keep.txt", world.inbox / "命令書.md")

    await world.run()

    assert sorted(p.name for p in world.inbox.iterdir()) == ["task.json", "仕様書.md", "命令書.md"]
    assert not (world.inbox / "命令書.md").is_symlink()
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("problem", ["missing", "symlink", "file"])
async def test_inbox_failure_is_rejected_as_transient(
    world: World, tmp_path: Path, problem: str
) -> None:
    world.inbox.rmdir()
    if problem == "symlink":
        real = tmp_path / "real-inbox"
        real.mkdir()
        os.symlink(real, world.inbox)
    elif problem == "file":
        world.inbox.write_text("x", encoding="utf-8")

    await world.run()

    assert world.board.acks() == [
        env.Ack(task_id=TASK_ID, status="rejected", kind="transient", reason="inbox_error")
    ]
    assert world.record() is None
    assert world.system.started == 0


# --- Driveから読めない -----------------------------------------------------------


@pytest.mark.parametrize("failing", ["fake-instruction-id", "fake-spec-id"])
async def test_drive_error_is_rejected_as_transient_and_not_recorded(
    world: World, failing: str
) -> None:
    (world.inbox / "previous.md").write_text("前のタスク", encoding="utf-8")
    world.drive.fail_ids.add(failing)

    await world.run()

    assert world.board.acks() == [
        env.Ack(task_id=TASK_ID, status="rejected", kind="transient", reason="drive_error")
    ]
    assert world.record() is None
    assert world.system.started == 0
    # inbox は Drive から読めてから用意する
    assert [p.name for p in world.inbox.iterdir()] == ["previous.md"]


async def test_drive_file_without_version_is_a_drive_error(world: World) -> None:
    world.drive.files_to_read["fake-spec-id"] = DriveFile(content=b"x", version="")
    await world.run()
    [ack] = world.board.acks()
    assert (ack.kind, ack.reason) == ("transient", "drive_error")
    assert world.record() is None


# --- 許可したフォルダーの外にあるファイル ---


@pytest.mark.parametrize(
    ("file_id", "reason"),
    [("fake-instruction-id", "instruction_not_allowed"), ("fake-spec-id", "spec_not_allowed")],
)
async def test_file_outside_allowed_folder_is_rejected_as_permanent_and_recorded(
    world: World, file_id: str, reason: str
) -> None:
    (world.inbox / "previous.md").write_text("前のタスク", encoding="utf-8")
    original = world.drive.files_to_read[file_id]
    world.drive.files_to_read[file_id] = DriveFile(
        content=original.content, version=original.version, parents=frozenset({"other-folder"})
    )

    await world.run()

    expected = env.Ack(task_id=TASK_ID, status="rejected", kind="permanent", reason=reason)
    assert world.board.acks() == [expected]
    record = world.record()
    assert record is not None and record.state == "rejected" and record.ack == expected
    assert world.system.started == 0
    # inbox には何も置かない
    assert [p.name for p in world.inbox.iterdir()] == ["previous.md"]


# --- 起動と投稿の失敗 ------------------------------------------------------------


async def test_service_start_failure_still_collects_and_reports(world: World) -> None:
    """起動に失敗しても終了せず、結果を報告する（成果物がなければエラーとする）。"""
    world.system.start_error = True
    await world.run()

    assert world.collect.collected == [TASK_ID]
    assert len(world.board.results()) == 1
    record = world.record()
    assert record is not None and record.state == "done"


async def test_result_post_failure_is_kept_for_next_boot(world: World) -> None:
    world.board.fail = lambda content: '"type":"result"' in content
    await world.run()
    record = world.record()
    assert record is not None and record.needs_result_post


async def test_collected_result_for_other_task_is_refused(world: World) -> None:
    async def wrong(_record: TaskRecord) -> env.Result:
        return env.Result(task_id="t-20261202-0009", outcome="done")

    world.collect = wrong  # type: ignore[assignment]
    with pytest.raises(recovery.RecoveryError):
        await world.run()
    record = world.record()
    assert record is not None and record.state == "running"


# --- どの時点で異常終了しても、復旧できる ---


async def test_crash_before_ack_post_is_reported_after_reboot(world: World) -> None:
    """``accepted`` として記録した後、``ack`` を送る前に異常終了した場合"""
    world.board.fail = lambda content: '"type":"ack"' in content
    with pytest.raises(BoardError):
        await world.run()
    assert world.system.started == 0

    after = await recovery.recover(
        world.store, service=world.system_service(), collect=world.collect, summary_limit=500
    )
    assert [r.result.reason for r in after.pending] == ["interrupted_before_start"]  # type: ignore[union-attr]
    # Pi が同じ task_id を送り直したら、保存した ack が返る
    assert world.store.stored_ack(TASK_ID) == env.Ack(
        task_id=TASK_ID,
        status="accepted",
        versions=env.Versions(instruction="md5-instruction", spec="rev-spec"),
    )


async def test_crash_while_running_is_collected_after_reboot(world: World) -> None:
    """AIを起動した後、終了を待っている間に異常終了した場合"""

    class Crash(Exception):
        pass

    async def crash(_seconds: float) -> None:
        raise Crash

    world.system.runs_for = 1
    world.clock.sleep = crash  # type: ignore[method-assign]
    with pytest.raises(Crash):
        await world.run()
    record = world.record()
    assert record is not None and record.state == "running"

    after = await recovery.recover(
        world.store, service=world.system_service(), collect=world.collect, summary_limit=500
    )
    assert [r.task_id for r in after.pending] == [TASK_ID]
    assert world.collect.collected == [TASK_ID]

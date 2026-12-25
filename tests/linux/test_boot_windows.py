"""Windowsでの起動のテスト（sbx.linux.boot_windows）"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from fakes import START, FakeBoard, FakeCollector, FakeSystem

from sbx.common import envelope as env
from sbx.common import gates
from sbx.linux import boot_windows as bw
from sbx.linux.records import RecordStore
from sbx.linux.recovery import recover
from sbx.linux.supervisor import Finish

pytestmark = pytest.mark.asyncio

TASK_ID = "t-20261202-0001"
TASK = env.Task(task_id=TASK_ID, action="boot_windows", expires=START + timedelta(minutes=15))


class _Service:
    def __init__(self, system: FakeSystem) -> None:
        self.system = system

    def is_active(self) -> bool:
        return self.system.is_ai_task_active()


class World:
    def __init__(self, tmp_path: Path) -> None:
        tasks = tmp_path / "tasks"
        tasks.mkdir(mode=0o700)
        self.store = RecordStore(tasks)
        self.board = FakeBoard()
        self.system = FakeSystem()
        self.posts_at_reboot: int | None = None
        original = self.system.reboot

        async def reboot() -> None:
            self.posts_at_reboot = len(self.board.posts)
            await original()

        self.system.reboot = reboot  # type: ignore[method-assign]

    async def run(self) -> Finish | None:
        runner = bw.BootWindowsRunner(store=self.store, board=self.board, system=self.system)
        return await runner(TASK)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


async def test_success_acks_accepted_then_reboots(world: World) -> None:
    assert await world.run() is Finish.REBOOT
    assert world.board.acks() == [env.Ack(task_id=TASK_ID, status="accepted")]
    assert world.system.power_log == ["start_boot_windows", "reboot"]
    assert world.posts_at_reboot == 1
    assert world.system.powered_off == 0


async def test_record_is_done_before_the_ack(world: World) -> None:
    states: list[str | None] = []

    def look(_content: str) -> None:
        record = world.store.load(TASK_ID)
        states.append(None if record is None else record.state)

    world.board.on_post = look
    await world.run()
    assert states == ["done"]


async def test_boot_entry_mismatch_is_rejected_as_permanent_and_does_nothing(
    world: World,
) -> None:
    world.system.boot_entry_mismatch = True
    assert await world.run() is None
    assert world.board.acks() == [
        env.Ack(
            task_id=TASK_ID,
            status="rejected",
            kind="permanent",
            reason=gates.BOOT_ENTRY_MISMATCH,
        )
    ]
    assert world.system.power_log == ["start_boot_windows"]
    record = world.store.load(TASK_ID)
    assert record is not None and record.state == "rejected"


async def test_mismatch_is_recorded_before_its_ack(world: World) -> None:
    world.system.boot_entry_mismatch = True
    states: list[str | None] = []

    def look(_content: str) -> None:
        record = world.store.load(TASK_ID)
        states.append(None if record is None else record.state)

    world.board.on_post = look
    await world.run()
    assert states == ["rejected"]


async def test_reboot_failure_keeps_the_supervisor_going(world: World) -> None:
    world.system.reboot_error = True
    assert await world.run() is None
    assert world.board.acks() == [env.Ack(task_id=TASK_ID, status="accepted")]
    assert world.system.powered_off == 0


async def test_reboots_even_when_the_ack_cannot_be_posted(world: World) -> None:
    """``ack`` は記録されているため、再送された指示には同じ ``ack`` を返す。"""
    world.board.fail = lambda _content: True
    assert await world.run() is Finish.REBOOT
    assert world.system.rebooted == 1


async def test_next_boot_does_not_report_an_error_for_boot_windows(world: World) -> None:
    await world.run()
    collector = FakeCollector()
    recovery = await recover(
        world.store, service=_Service(world.system), collect=collector, summary_limit=500
    )
    assert recovery.pending == []
    assert collector.collected == []


async def test_processed_boot_windows_gets_the_same_ack(world: World) -> None:
    await world.run()
    assert world.store.stored_ack(TASK_ID) == env.Ack(task_id=TASK_ID, status="accepted")

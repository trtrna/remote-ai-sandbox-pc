"""異常終了からの復旧のテスト（sbx.linux.recovery）"""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from sbx.common import envelope as env
from sbx.linux import recovery
from sbx.linux.records import RecordStore, TaskRecord

EXPIRES = datetime(2026, 12, 2, 10, 5, tzinfo=UTC)
STARTED = datetime(2026, 12, 2, 10, 1, tzinfo=UTC)
VERSIONS = env.Versions(instruction="md5-a", spec="md5-b")
SUMMARY_LIMIT = 500

pytestmark = pytest.mark.asyncio


def ai_task(task_id: str) -> env.Task:
    return env.Task(
        task_id=task_id,
        action="ai_task",
        expires=EXPIRES,
        source="gdrive",
        instruction_id="fake-instruction-id",
        spec_id="fake-spec-id",
        model="fake-model",
    )


def accepted(task_id: str) -> TaskRecord:
    ack = env.Ack(task_id=task_id, status="accepted", versions=VERSIONS)
    return TaskRecord.accepted(ai_task(task_id), ack)


class FakeService:
    def __init__(self, active: bool = False) -> None:
        self.active = active
        self.calls = 0

    def is_active(self) -> bool:
        self.calls += 1
        return self.active


class FakeCollector:
    """成果物の検査のモック。呼び出された回数を数える。"""

    def __init__(self, outcome: str = "done") -> None:
        self.outcome = outcome
        self.collected: list[str] = []

    async def __call__(self, record: TaskRecord) -> env.Result:
        self.collected.append(record.task_id)
        return env.Result(
            task_id=record.task_id, outcome=self.outcome, summary="回収しました", versions=VERSIONS
        )


@pytest.fixture
def store(tmp_path: Path) -> RecordStore:
    directory = tmp_path / "tasks"
    directory.mkdir(mode=0o700)
    return RecordStore(directory)


async def run(
    store: RecordStore,
    service: FakeService | None = None,
    collect: FakeCollector | None = None,
) -> recovery.Recovery:
    return await recovery.recover(
        store,
        service=service or FakeService(),
        collect=collect or FakeCollector(),
        summary_limit=SUMMARY_LIMIT,
    )


def post_all(store: RecordStore, outcome: recovery.Recovery) -> None:
    """投稿に成功した場合の処理を再現する。"""
    for record in outcome.pending:
        store.save(record.mark_result_posted())


# --- accepted のまま ---------------------------------------------------------


async def test_accepted_left_over_becomes_interrupted_before_start(store: RecordStore) -> None:
    store.save(accepted("t-20261202-0001"))
    outcome = await run(store)

    assert [r.task_id for r in outcome.pending] == ["t-20261202-0001"]
    result = outcome.pending[0].result
    assert result is not None
    assert result.outcome == "error"
    assert result.reason == "interrupted_before_start"
    assert result.versions == VERSIONS
    saved = store.load("t-20261202-0001")
    assert saved is not None and saved.state == "done" and saved.needs_result_post


async def test_interrupted_before_start_is_reported_only_once(store: RecordStore) -> None:
    store.save(accepted("t-20261202-0001"))
    post_all(store, await run(store))
    assert (await run(store)).pending == []


async def test_accepted_left_over_does_not_collect(store: RecordStore) -> None:
    store.save(accepted("t-20261202-0001"))
    collect = FakeCollector()
    await run(store, collect=collect)
    assert collect.collected == []


# --- running のまま ----------------------------------------------------------


async def test_running_left_over_is_collected_once(store: RecordStore) -> None:
    store.save(accepted("t-20261202-0001").to_running(STARTED))
    collect = FakeCollector()
    outcome = await run(store, collect=collect)

    assert collect.collected == ["t-20261202-0001"]
    assert outcome.still_running is None
    assert [r.task_id for r in outcome.pending] == ["t-20261202-0001"]
    assert outcome.pending[0].result is not None
    assert outcome.pending[0].result.summary == "回収しました"

    post_all(store, outcome)
    again = await run(store, collect=collect)
    assert again.pending == []
    assert collect.collected == ["t-20261202-0001"]


async def test_running_is_not_collected_while_service_is_active(store: RecordStore) -> None:
    """``supervisor`` だけが再起動した場合（AIは動作中）"""
    store.save(accepted("t-20261202-0001").to_running(STARTED))
    collect = FakeCollector()
    outcome = await run(store, service=FakeService(active=True), collect=collect)

    assert collect.collected == []
    assert outcome.still_running is not None
    assert outcome.still_running.task_id == "t-20261202-0001"
    saved = store.load("t-20261202-0001")
    assert saved is not None and saved.state == "running"


async def test_service_state_is_checked_only_when_something_is_running(store: RecordStore) -> None:
    store.save(accepted("t-20261202-0001"))
    service = FakeService()
    await run(store, service=service)
    assert service.calls == 0


async def test_collect_result_for_other_task_is_refused(store: RecordStore) -> None:
    store.save(accepted("t-20261202-0001").to_running(STARTED))

    async def wrong(_record: TaskRecord) -> env.Result:
        return env.Result(task_id="t-20261202-0009", outcome="done")

    with pytest.raises(recovery.RecoveryError):
        await recovery.recover(
            store, service=FakeService(), collect=wrong, summary_limit=SUMMARY_LIMIT
        )
    saved = store.load("t-20261202-0001")
    assert saved is not None and saved.state == "running"


# --- done で投稿できていない --------------------------------------------------


async def test_unposted_result_is_resent(store: RecordStore) -> None:
    done = accepted("t-20261202-0001").to_done(
        env.Result(task_id="t-20261202-0001", outcome="done", summary="完了"),
        summary_limit=SUMMARY_LIMIT,
    )
    store.save(done)
    outcome = await run(store)
    assert outcome.pending == [done]
    # 送り直すのは保存してある文字列そのもの
    assert outcome.pending[0].result_post == done.result_post


async def test_posted_result_is_not_resent(store: RecordStore) -> None:
    done = (
        accepted("t-20261202-0001")
        .to_done(env.Result(task_id="t-20261202-0001", outcome="done"), summary_limit=SUMMARY_LIMIT)
        .mark_result_posted()
    )
    store.save(done)
    assert (await run(store)).pending == []


# --- 復旧の対象としない記録 ---


@pytest.mark.parametrize("action", ["boot_windows", "shutdown"])
async def test_machine_tasks_produce_no_error_after_reboot(store: RecordStore, action: str) -> None:
    task = env.Task(task_id="t-20261202-0002", action=action, expires=EXPIRES)
    ack = env.Ack(task_id="t-20261202-0002", status="accepted")
    store.save(TaskRecord.done_without_result(task, ack))
    outcome = await run(store)
    assert outcome.pending == []
    assert outcome.still_running is None


async def test_permanent_rejection_is_left_alone(store: RecordStore) -> None:
    ack = env.Ack(
        task_id="t-20261202-0001", status="rejected", kind="permanent", reason="model_not_allowed"
    )
    record = TaskRecord.rejected(ai_task("t-20261202-0001"), ack)
    store.save(record)
    assert (await run(store)).pending == []
    assert store.load("t-20261202-0001") == record


async def test_shutdown_during_running_task_is_not_collected_again(store: RecordStore) -> None:
    """/shutdown → result（stopped）→ 記録が done → 起動し直しても result は出ない。"""
    stopped = (
        accepted("t-20261202-0001")
        .to_running(STARTED)
        .to_done(
            env.Result(task_id="t-20261202-0001", outcome="stopped", summary="途中"),
            summary_limit=SUMMARY_LIMIT,
        )
        .mark_result_posted()
    )
    store.save(stopped)
    collect = FakeCollector()
    assert (await run(store, collect=collect)).pending == []
    assert collect.collected == []


# --- まとめて ----------------------------------------------------------------


async def test_mixed_records_are_handled_in_task_id_order(store: RecordStore) -> None:
    store.save(accepted("t-20261202-0003").to_running(STARTED))
    store.save(accepted("t-20261202-0001"))
    store.save(
        accepted("t-20261202-0002").to_done(
            env.Result(task_id="t-20261202-0002", outcome="done"), summary_limit=SUMMARY_LIMIT
        )
    )
    outcome = await run(store)
    assert [r.task_id for r in outcome.pending] == [
        "t-20261202-0001",
        "t-20261202-0002",
        "t-20261202-0003",
    ]


async def test_broken_record_is_moved_and_recovery_continues(store: RecordStore) -> None:
    """壊れた記録は消さずに別の名前に移し、起動はそのまま続ける。"""
    store.save(accepted("t-20261202-0002"))
    (store.directory / "t-20261202-0001.json").write_text("{broken", encoding="utf-8")

    outcome = await run(store)

    assert outcome.quarantined == ["t-20261202-0001"]
    assert [r.task_id for r in outcome.pending] == ["t-20261202-0002"]
    assert store.is_quarantined("t-20261202-0001")
    assert (await run(store)).quarantined == []


async def test_temp_files_are_removed(store: RecordStore) -> None:
    (store.directory / ".tmp-t-20261202-0001-deadbeef").write_text("{", encoding="utf-8")
    await run(store)
    assert list(store.directory.iterdir()) == []

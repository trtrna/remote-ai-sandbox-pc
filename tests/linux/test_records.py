"""作業の記録のテスト（sbx.linux.records）"""

import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sbx.common import envelope as env
from sbx.common import gates
from sbx.linux import records
from sbx.linux.records import RecordError, RecordStore, TaskRecord

EXPIRES = datetime(2026, 12, 2, 10, 5, tzinfo=UTC)
STARTED = datetime(2026, 12, 2, 10, 1, tzinfo=UTC)
VERSIONS = env.Versions(instruction="md5-a", spec="md5-b")
SUMMARY_LIMIT = 500


def ai_task(task_id: str = "t-20261202-0001") -> env.Task:
    return env.Task(
        task_id=task_id,
        action="ai_task",
        expires=EXPIRES,
        source="gdrive",
        instruction_id="fake-instruction-id",
        spec_id="fake-spec-id",
        model="fake-model",
    )


def accepted_ack(task_id: str = "t-20261202-0001") -> env.Ack:
    return env.Ack(task_id=task_id, status="accepted", versions=VERSIONS)


def result(task_id: str = "t-20261202-0001", outcome: str = "done") -> env.Result:
    return env.Result(task_id=task_id, outcome=outcome, summary="できました", versions=VERSIONS)


@pytest.fixture
def store(tmp_path: Path) -> RecordStore:
    directory = tmp_path / "tasks"
    directory.mkdir(mode=0o700)
    return RecordStore(directory)


# --- 状態の移り変わり --------------------------------------------------------


def test_accepted_record_keeps_ack_to_resend() -> None:
    record = TaskRecord.accepted(ai_task(), accepted_ack())
    assert record.state == "accepted"
    assert record.ack == accepted_ack()
    assert record.ack_post == env.encode(accepted_ack()).content


def test_ai_task_goes_accepted_running_done() -> None:
    record = TaskRecord.accepted(ai_task(), accepted_ack())
    record = record.to_running(STARTED)
    assert record.state == "running"
    assert record.started_at == STARTED
    record = record.to_done(result(), summary_limit=SUMMARY_LIMIT)
    assert record.state == "done"
    assert record.result == result()
    assert record.needs_result_post
    record = record.mark_result_posted()
    assert not record.needs_result_post
    assert record.ack == accepted_ack()


def test_accepted_can_go_to_done_without_running() -> None:
    record = TaskRecord.accepted(ai_task(), accepted_ack())
    record = record.to_done(
        env.Result(task_id="t-20261202-0001", outcome="error", reason="interrupted_before_start"),
        summary_limit=SUMMARY_LIMIT,
    )
    assert record.state == "done"


@pytest.mark.parametrize("action", ["boot_windows", "shutdown"])
def test_machine_task_is_recorded_done_before_ack(action: str) -> None:
    task = env.Task(task_id="t-20261202-0002", action=action, expires=EXPIRES)
    ack = env.Ack(task_id="t-20261202-0002", status="accepted")
    record = TaskRecord.done_without_result(task, ack)
    assert record.state == "done"
    assert record.result is None
    assert not record.needs_result_post


def test_rejected_record_is_only_for_permanent() -> None:
    task = ai_task()
    permanent = env.Ack(
        task_id=task.task_id, status="rejected", kind="permanent", reason="model_not_allowed"
    )
    assert TaskRecord.rejected(task, permanent).state == "rejected"
    transient = env.Ack(task_id=task.task_id, status="rejected", kind="transient", reason="busy")
    with pytest.raises(RecordError):
        TaskRecord.rejected(task, transient)


@pytest.mark.parametrize(
    "make",
    [
        # accepted と running は ai_task だけ
        lambda: TaskRecord.accepted(
            env.Task(task_id="t-20261202-0002", action="shutdown", expires=EXPIRES),
            env.Ack(task_id="t-20261202-0002", status="accepted"),
        ),
        # ack の task_id が違う
        lambda: TaskRecord.accepted(ai_task(), accepted_ack("t-20261202-0009")),
        # accepted に rejected の ack
        lambda: TaskRecord.accepted(
            ai_task(),
            env.Ack(task_id="t-20261202-0001", status="rejected", kind="permanent", reason="x"),
        ),
        # boot_windows・shutdown 以外を done_without_result にしない
        lambda: TaskRecord.done_without_result(ai_task(), accepted_ack()),
        # result の task_id が違う
        lambda: TaskRecord.accepted(ai_task(), accepted_ack()).to_done(
            result("t-20261202-0009"), summary_limit=SUMMARY_LIMIT
        ),
    ],
)
def test_inconsistent_records_are_refused(make: object) -> None:
    with pytest.raises(RecordError):
        make()  # type: ignore[operator]


def test_wrong_transitions_are_refused() -> None:
    accepted = TaskRecord.accepted(ai_task(), accepted_ack())
    running = accepted.to_running(STARTED)
    done = running.to_done(result(), summary_limit=SUMMARY_LIMIT)
    rejected = TaskRecord.rejected(
        ai_task(),
        env.Ack(task_id="t-20261202-0001", status="rejected", kind="permanent", reason="x"),
    )
    with pytest.raises(RecordError):
        running.to_running(STARTED)
    with pytest.raises(RecordError):
        done.to_running(STARTED)
    with pytest.raises(RecordError):
        done.to_done(result(), summary_limit=SUMMARY_LIMIT)
    with pytest.raises(RecordError):
        rejected.to_running(STARTED)
    with pytest.raises(RecordError):
        accepted.mark_result_posted()


def test_running_requires_aware_time() -> None:
    with pytest.raises(ValueError):
        TaskRecord.accepted(ai_task(), accepted_ack()).to_running(datetime(2026, 12, 2))


def test_result_is_encoded_with_text_rules() -> None:
    record = TaskRecord.accepted(ai_task(), accepted_ack()).to_done(
        env.Result(task_id="t-20261202-0001", outcome="done", summary="a\x00[b](c)" + "x" * 600),
        summary_limit=SUMMARY_LIMIT,
    )
    assert record.result_post is not None
    assert "\x00" not in record.result_post
    assert "[" not in record.result_post.split('"summary":"', 1)[1].split('","warnings"')[0]
    assert record.result is not None
    assert len(record.result.summary) == SUMMARY_LIMIT


# --- 保存と読み込み ----------------------------------------------------------


def test_save_and_load_round_trips(store: RecordStore) -> None:
    record = TaskRecord.accepted(ai_task(), accepted_ack()).to_running(STARTED)
    store.save(record)
    assert store.load("t-20261202-0001") == record


def test_load_missing_returns_none(store: RecordStore) -> None:
    assert store.load("t-20261202-0001") is None


def test_saved_file_is_private(store: RecordStore) -> None:
    store.save(TaskRecord.accepted(ai_task(), accepted_ack()))
    mode = stat.S_IMODE((store.directory / "t-20261202-0001.json").stat().st_mode)
    assert mode == 0o600


def test_saved_file_is_utf8_json_without_ascii_escapes(store: RecordStore) -> None:
    record = TaskRecord.accepted(ai_task(), accepted_ack()).to_done(
        result(), summary_limit=SUMMARY_LIMIT
    )
    store.save(record)
    raw = (store.directory / "t-20261202-0001.json").read_text(encoding="utf-8")
    assert "できました" in raw
    data = json.loads(raw)
    assert data["state"] == "done"
    assert data["result_posted"] is False


@pytest.mark.parametrize("task_id", ["../x", "t-2026120-1", "", "t-20261202-0001/../../etc"])
def test_invalid_task_id_never_becomes_a_path(store: RecordStore, task_id: str) -> None:
    with pytest.raises(RecordError):
        store.load(task_id)


def test_crash_before_replace_keeps_previous_content(
    store: RecordStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = TaskRecord.accepted(ai_task(), accepted_ack())
    store.save(before)

    def crash(*_args: object, **_kwargs: object) -> None:
        raise OSError("落ちた")

    monkeypatch.setattr(records.os, "replace", crash)
    with pytest.raises(OSError):
        store.save(before.to_running(STARTED))
    monkeypatch.undo()

    # 一時ファイルが残っていても、読むのは前の中身
    leftovers = [p for p in store.directory.iterdir() if p.name != "t-20261202-0001.json"]
    assert leftovers
    assert store.load("t-20261202-0001") == before
    assert store.all() == [before]


def test_crash_while_writing_temp_keeps_previous_content(
    store: RecordStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = TaskRecord.accepted(ai_task(), accepted_ack())
    store.save(before)

    def crash(_fd: int) -> None:
        raise OSError("落ちた")

    monkeypatch.setattr(records.os, "fsync", crash)
    with pytest.raises(OSError):
        store.save(before.to_running(STARTED))
    monkeypatch.undo()
    assert store.load("t-20261202-0001") == before


def test_remove_temp_files(store: RecordStore, monkeypatch: pytest.MonkeyPatch) -> None:
    record = TaskRecord.accepted(ai_task(), accepted_ack())
    monkeypatch.setattr(records.os, "replace", lambda *_a, **_k: (_ for _ in ()).throw(OSError()))
    with pytest.raises(OSError):
        store.save(record)
    monkeypatch.undo()
    assert store.remove_temp_files() == 1
    assert list(store.directory.iterdir()) == []


def test_symlinked_record_is_refused(store: RecordStore, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_text("{}", encoding="utf-8")
    os.symlink(target, store.directory / "t-20261202-0001.json")
    with pytest.raises(RecordError):
        store.load("t-20261202-0001")


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{broken",
        "[]",
        '{"v":1}',
        '{"v":99,"task_id":"t-20261202-0001"}',
    ],
)
def test_corrupt_record_raises(store: RecordStore, content: str) -> None:
    (store.directory / "t-20261202-0001.json").write_text(content, encoding="utf-8")
    with pytest.raises(RecordError):
        store.load("t-20261202-0001")


@pytest.mark.parametrize(
    ("key", "value"),
    [("started_at", 1764669660), ("result", 123), ("result_posted", 0), ("state", "finished")],
)
def test_record_with_wrong_value_types_is_refused(
    store: RecordStore, key: str, value: object
) -> None:
    store.save(TaskRecord.accepted(ai_task(), accepted_ack()))
    path = store.directory / "t-20261202-0001.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data[key] = value
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(RecordError):
        store.load("t-20261202-0001")


def test_record_with_other_task_id_inside_is_refused(store: RecordStore) -> None:
    store.save(TaskRecord.accepted(ai_task(), accepted_ack()))
    src = store.directory / "t-20261202-0001.json"
    src.rename(store.directory / "t-20261202-0002.json")
    with pytest.raises(RecordError):
        store.load("t-20261202-0002")


def test_all_ignores_other_files_and_sorts(store: RecordStore) -> None:
    for task_id in ("t-20261202-0003", "t-20261201-0009", "t-20261202-0001"):
        store.save(TaskRecord.accepted(ai_task(task_id), accepted_ack(task_id)))
    (store.directory / "notes.txt").write_text("x", encoding="utf-8")
    (store.directory / "x.json").write_text("{}", encoding="utf-8")
    assert [r.task_id for r in store.all()] == [
        "t-20261201-0009",
        "t-20261202-0001",
        "t-20261202-0003",
    ]


def test_last_task_id(store: RecordStore) -> None:
    assert store.last_task_id() is None
    for task_id in ("t-20261202-0003", "t-20261201-0009"):
        store.save(TaskRecord.accepted(ai_task(task_id), accepted_ack(task_id)))
    assert store.last_task_id() == "t-20261202-0003"


# --- 重複の確認 ---


def test_crash_after_accepted_before_ack_post_resends_same_ack(store: RecordStore) -> None:
    """``ack`` を送る前に異常終了した場合も、同じ作業には保存済みの ``ack`` を返す。"""
    store.save(TaskRecord.accepted(ai_task(), accepted_ack()))

    # 起動し直したあと、Piが同じ task_id を送ってくる
    fresh = RecordStore(store.directory)
    post = gates.BoardPost(
        author_id=111111111111111111,
        webhook_id=None,
        content=env.encode(ai_task()).content,
    )
    decision = gates.evaluate(
        post,
        config=gates.GateConfig(
            pi_board_bot_id=111111111111111111,
            expires_skew=timedelta(seconds=120),
            instruction_folder_ids=frozenset({"fake-instruction-folder"}),
            spec_folder_ids=frozenset({"fake-spec-folder"}),
            models=frozenset({"fake-model"}),
            min_free_disk_bytes=0,
        ),
        now=EXPIRES - timedelta(minutes=1),
        boot_id="0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
        stored_ack=fresh.stored_ack,
        capacity=gates.Capacity(busy=False, free_disk_bytes=1),
    )
    assert isinstance(decision, gates.Resend)
    assert env.encode(decision.ack).content == store.load("t-20261202-0001").ack_post  # type: ignore[union-attr]


def test_stored_ack_is_none_for_unknown_task(store: RecordStore) -> None:
    assert store.stored_ack("t-20261202-0001") is None


# --- 壊れた記録 ----------------------------------------------------------------


def write_broken(store: RecordStore, task_id: str = "t-20261202-0001") -> Path:
    path = store.directory / f"{task_id}.json"
    path.write_text("{broken", encoding="utf-8")
    return path


def test_broken_record_is_moved_not_deleted(store: RecordStore) -> None:
    path = write_broken(store)
    moved = store.quarantine("t-20261202-0001")

    assert not path.exists()
    assert moved.name == "t-20261202-0001.broken"
    assert moved.read_text(encoding="utf-8") == "{broken"
    assert store.is_quarantined("t-20261202-0001")
    assert store.load("t-20261202-0001") is None


def test_quarantine_does_not_overwrite_earlier_broken_copy(store: RecordStore) -> None:
    write_broken(store)
    first = store.quarantine("t-20261202-0001")
    (store.directory / "t-20261202-0001.json").write_text("[]", encoding="utf-8")
    second = store.quarantine("t-20261202-0001")

    assert first != second
    assert first.read_text(encoding="utf-8") == "{broken"
    assert second.read_text(encoding="utf-8") == "[]"


def test_quarantine_moves_symlink_without_following(store: RecordStore, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_text("keep", encoding="utf-8")
    os.symlink(target, store.directory / "t-20261202-0001.json")
    moved = store.quarantine("t-20261202-0001")
    assert moved.is_symlink()
    assert target.read_text(encoding="utf-8") == "keep"


def test_quarantined_task_is_processed_without_ack(store: RecordStore) -> None:
    write_broken(store)
    store.quarantine("t-20261202-0001")
    assert store.stored_ack("t-20261202-0001") is gates.PROCESSED_WITHOUT_ACK


def test_stored_ack_still_raises_for_broken_record_in_place(store: RecordStore) -> None:
    """記録の名前は変更せず、エラーを返す（名前の変更と通知は呼び出し元が行う）。"""
    write_broken(store)
    with pytest.raises(RecordError):
        store.stored_ack("t-20261202-0001")
    assert (store.directory / "t-20261202-0001.json").exists()


def test_sweep_moves_broken_records_and_returns_the_rest(store: RecordStore) -> None:
    store.save(TaskRecord.accepted(ai_task("t-20261202-0002"), accepted_ack("t-20261202-0002")))
    write_broken(store, "t-20261202-0001")
    write_broken(store, "t-20261202-0003")

    swept = store.sweep()

    assert [r.task_id for r in swept.records] == ["t-20261202-0002"]
    assert swept.quarantined == ["t-20261202-0001", "t-20261202-0003"]
    assert store.is_quarantined("t-20261202-0001")
    assert store.is_quarantined("t-20261202-0003")
    assert store.sweep().quarantined == []


def test_last_task_id_counts_broken_and_quarantined_records(store: RecordStore) -> None:
    store.save(TaskRecord.accepted(ai_task("t-20261202-0001"), accepted_ack("t-20261202-0001")))
    write_broken(store, "t-20261202-0003")
    assert store.last_task_id() == "t-20261202-0003"
    store.quarantine("t-20261202-0003")
    assert store.last_task_id() == "t-20261202-0003"
    (store.directory / "t-20261202-0009.txt").write_text("x", encoding="utf-8")
    assert store.last_task_id() == "t-20261202-0003"

"""データベースのテスト（sbx.pi.state）"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import tomllib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sbx.common import envelope as env
from sbx.pi import state as st

NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "dispatch.example.toml"
LIMITS = st.ResultLimits(
    summary_chars=50, max_warning_chars=20, max_warnings=3, max_reference_chars=40
)

OWNER = st.Actor.person("owner")
DISPATCH = st.Actor.dispatch()
WINDOWS = st.Actor.windows()


def linux(message_id: int = 9001) -> st.Actor:
    return st.Actor.linux(message_id)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[st.StateStore]:
    directory = tmp_path / "sbx"
    directory.mkdir(mode=0o700)
    opened = st.StateStore.open(directory / "state.sqlite3", limits=LIMITS)
    yield opened
    opened.close()


def ai_task(store: st.StateStore, *, now: datetime = NOW) -> st.TaskRow:
    return store.create_task(
        st.NewTask.ai_task(
            requested_by="owner",
            source="gdrive",
            instruction_id="fake-instruction-id",
            spec_id="fake-spec-id",
            model="fake-model",
        ),
        now=now,
    )


def confirmed(store: st.StateStore, action: str) -> st.TaskRow:
    return store.create_task(
        st.NewTask.confirmed(action, requested_by="owner", confirmed_by="owner", confirmed_at=NOW),
        now=NOW,
    )


def posted(store: st.StateStore, row: st.TaskRow) -> st.TaskRow:
    return store.transition(
        row.task_id, "posted", DISPATCH, now=NOW, expires=NOW + timedelta(minutes=5)
    )


def result(task_id: str, **fields: object) -> env.Result:
    base: dict[str, object] = {"task_id": task_id, "outcome": "done", "summary": "できました"}
    return env.Result(**(base | fields))  # type: ignore[arg-type]


# --- 開く ------------------------------------------------------------------------


def test_database_file_is_readable_only_by_dispatch(store: st.StateStore) -> None:
    """条件1：ファイルは dispatch だけが読み書きできる場所に置く。"""
    mode = stat.S_IMODE(store.path.stat().st_mode)
    assert mode == 0o600


def test_database_in_a_directory_others_can_read_is_refused(tmp_path: Path) -> None:
    directory = tmp_path / "open"
    directory.mkdir(mode=0o755)
    with pytest.raises(st.StateError):
        st.StateStore.open(directory / "state.sqlite3", limits=LIMITS)


def test_database_link_is_refused(tmp_path: Path) -> None:
    directory = tmp_path / "sbx"
    directory.mkdir(mode=0o700)
    target = tmp_path / "elsewhere.sqlite3"
    target.touch(mode=0o600)
    (directory / "state.sqlite3").symlink_to(target)
    with pytest.raises(st.StateError):
        st.StateStore.open(directory / "state.sqlite3", limits=LIMITS)


def test_reopening_keeps_the_tasks(tmp_path: Path) -> None:
    directory = tmp_path / "sbx"
    directory.mkdir(mode=0o700)
    first = st.StateStore.open(directory / "state.sqlite3", limits=LIMITS)
    row = ai_task(first)
    first.close()
    second = st.StateStore.open(directory / "state.sqlite3", limits=LIMITS)
    try:
        assert second.get(row.task_id) == row
    finally:
        second.close()


def test_no_column_for_secrets_or_display(store: st.StateStore) -> None:
    """認証情報、指示の本文、状態表示に使う情報は保存しない。"""
    columns = store.columns("tasks")
    for word in ("token", "secret", "content", "body", "pin", "channel"):
        assert not [c for c in columns if word in c], word


# --- task_id ---------------------------------------------------------------------


def test_task_id_uses_utc_date_and_daily_number(store: st.StateStore) -> None:
    assert ai_task(store).task_id == "t-20261202-0001"
    assert ai_task(store).task_id == "t-20261202-0002"
    tokyo_next_day = datetime(2026, 12, 2, 23, 30, tzinfo=UTC)  # 日本時間では12月3日
    assert ai_task(store, now=tokyo_next_day).task_id == "t-20261202-0003"
    assert ai_task(store, now=NOW + timedelta(days=1)).task_id == "t-20261203-0001"


def test_task_id_number_has_a_limit(store: st.StateStore) -> None:
    store.connection.execute(
        "INSERT INTO tasks (task_id, action, target, state, requested_by, created_at, "
        "source, instruction_id, spec_id, model) "
        "VALUES ('t-20261202-9999', 'ai_task', 'linux', 'queued', 'owner', "
        "'2026-12-02T09:00:00Z', 'gdrive', 'i', 's', 'm')"
    )
    with pytest.raises(st.StateError):
        store.new_task_id(NOW)


def test_new_task_starts_queued_with_who_asked(store: st.StateStore) -> None:
    row = ai_task(store)
    assert row.state == "queued"
    assert row.target == "linux"
    assert row.requested_by == "owner"
    assert row.instruction_id == "fake-instruction-id"
    assert row.created_at == NOW
    events = store.events(row.task_id)
    assert [(e.kind, e.actor_kind, e.actor_id, e.to_state) for e in events] == [
        ("created", "person", "owner", "queued")
    ]


# --- 指示した利用者と、確認した利用者の記録 ---


@pytest.mark.parametrize("action", ["boot_windows", "shutdown"])
def test_confirmed_task_keeps_who_and_when(store: st.StateStore, action: str) -> None:
    row = confirmed(store, action)
    assert row.confirmed_by == "owner"
    assert row.confirmed_at == NOW


@pytest.mark.parametrize("action", ["boot_windows", "shutdown"])
def test_task_that_needs_confirmation_cannot_be_stored_without_it(
    store: st.StateStore, action: str
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "INSERT INTO tasks (task_id, action, target, state, requested_by, created_at) "
            "VALUES ('t-20261202-0001', ?, 'linux', 'queued', 'owner', '2026-12-02T10:00:00Z')",
            (action,),
        )


def test_ai_task_without_its_references_cannot_be_stored(store: st.StateStore) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "INSERT INTO tasks (task_id, action, target, state, requested_by, created_at) "
            "VALUES ('t-20261202-0001', 'ai_task', 'linux', 'queued', 'owner', "
            "'2026-12-02T10:00:00Z')"
        )


def test_internal_id_must_have_the_internal_shape() -> None:
    with pytest.raises(ValueError):
        st.Actor.person("123456789012345678")  # DiscordのユーザーIDは、内部IDに変換してから使う


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("state", "running"),
        ("action", "rm -rf"),
        ("target", "windows"),
        ("cancel_reason", "because"),
        ("task_id", "t-1"),
    ],
)
def test_state_columns_only_take_decided_values(
    store: st.StateStore, column: str, value: str
) -> None:
    """条件7：状態や権限を決める欄にはAI由来の文字を入れない（決めた値だけ）。"""
    row = ai_task(store)
    with pytest.raises(sqlite3.IntegrityError):
        # 欄の名前はテストの一覧から（値は ? で渡す）
        sql = f"UPDATE tasks SET {column} = ? WHERE task_id = ?"  # noqa: S608
        store.connection.execute(sql, (value, row.task_id))


# --- 状態の移り変わり（条件5） -----------------------------------------------------------


def test_ai_task_goes_queued_posted_accepted_done(store: st.StateStore) -> None:
    row = posted(store, ai_task(store))
    assert row.state == "posted"
    assert row.expires == NOW + timedelta(minutes=5)
    versions = env.Versions(instruction="md5-a", spec="rev-b")
    row = store.transition(row.task_id, "accepted", linux(), now=NOW, versions=versions)
    assert row.state == "accepted" and row.versions == versions
    assert store.apply_result(result(row.task_id), linux(9002), now=NOW)
    assert store.get(row.task_id).state == "done"  # type: ignore[union-attr]


def test_boot_windows_is_done_only_by_the_windows_report(store: st.StateStore) -> None:
    row = posted(store, confirmed(store, "boot_windows"))
    row = store.transition(row.task_id, "awaiting_boot", linux(), now=NOW)
    assert row.awaiting_boot_at == NOW
    with pytest.raises(st.TransitionError):
        store.transition(row.task_id, "done", linux(), now=NOW)
    assert not store.apply_result(result(row.task_id), linux(), now=NOW)
    assert store.get(row.task_id).state == "awaiting_boot"  # type: ignore[union-attr]
    assert store.transition(row.task_id, "done", WINDOWS, now=NOW).state == "done"


def test_windows_report_cannot_change_other_tasks(store: st.StateStore) -> None:
    row = posted(store, ai_task(store))
    with pytest.raises(st.TransitionError):
        store.transition(row.task_id, "accepted", WINDOWS, now=NOW)


def test_shutdown_is_done_by_its_ack(store: st.StateStore) -> None:
    row = posted(store, confirmed(store, "shutdown"))
    assert store.transition(row.task_id, "done", linux(), now=NOW).state == "done"


@pytest.mark.parametrize(
    ("start", "to", "actor"),
    [
        ("queued", "accepted", "linux"),  # 送っていない作業には応答がない
        ("queued", "done", "linux"),
        ("posted", "posted", "dispatch"),
        ("queued", "posted", "linux"),  # 投稿するのは dispatch だけ
        ("queued", "awaiting_boot", "dispatch"),
        ("posted", "accepted", "person"),  # 人は取り消せるだけ
    ],
)
def test_transitions_outside_the_decided_order_are_refused(
    store: st.StateStore, start: str, to: str, actor: str
) -> None:
    row = ai_task(store)
    if start == "posted":
        row = posted(store, row)
    actors = {"linux": linux(), "dispatch": DISPATCH, "person": OWNER}
    with pytest.raises(st.TransitionError):
        store.transition(row.task_id, to, actors[actor], now=NOW)
    assert store.get(row.task_id).state == start  # type: ignore[union-attr]


def test_finished_task_does_not_move(store: st.StateStore) -> None:
    row = store.transition(ai_task(store).task_id, "cancelled", OWNER, now=NOW, reason="user")
    for to in ("queued", "posted", "done"):
        with pytest.raises(st.TransitionError):
            store.transition(row.task_id, to, DISPATCH, now=NOW)


def test_transient_returns_to_queue_and_counts(store: st.StateStore) -> None:
    row = posted(store, ai_task(store))
    row = store.transition(row.task_id, "queued", linux(), now=NOW)
    assert row.state == "queued" and row.rejections == 1
    row = posted(store, row)
    assert store.transition(row.task_id, "queued", linux(), now=NOW).rejections == 2


def test_person_can_cancel_only_queued_tasks(store: st.StateStore) -> None:
    """``/cancel`` で取り消せるのは、開始前の作業だけ。"""
    row = posted(store, ai_task(store))
    with pytest.raises(st.TransitionError):
        store.transition(row.task_id, "cancelled", OWNER, now=NOW, reason="user")
    queued = ai_task(store)
    row = store.transition(queued.task_id, "cancelled", OWNER, now=NOW, reason="user")
    assert row.state == "cancelled" and row.cancel_reason == "user"


@pytest.mark.parametrize(
    ("actor", "reason"),
    [("person", "permanent"), ("linux", "user"), ("dispatch", None)],
)
def test_cancel_needs_a_reason_that_fits_who_cancels(
    store: st.StateStore, actor: str, reason: str | None
) -> None:
    row = ai_task(store)
    if actor == "linux":
        row = posted(store, row)
    actors = {"linux": linux(), "dispatch": DISPATCH, "person": OWNER}
    with pytest.raises(st.TransitionError):
        store.transition(row.task_id, "cancelled", actors[actor], now=NOW, reason=reason)


def test_permanent_rejection_cancels(store: st.StateStore) -> None:
    row = posted(store, ai_task(store))
    row = store.transition(row.task_id, "cancelled", linux(), now=NOW, reason="permanent")
    assert row.cancel_reason == "permanent"


def test_unknown_task_cannot_move(store: st.StateStore) -> None:
    with pytest.raises(st.TransitionError):
        store.transition("t-20261202-0042", "posted", DISPATCH, now=NOW)


def test_every_move_is_in_the_history_with_who_did_it(store: st.StateStore) -> None:
    row = posted(store, ai_task(store))
    store.transition(row.task_id, "accepted", linux(9005), now=NOW)
    events = store.events(row.task_id)
    assert [(e.kind, e.from_state, e.to_state, e.actor_kind, e.actor_id) for e in events] == [
        ("created", None, "queued", "person", "owner"),
        ("state", "queued", "posted", "dispatch", None),
        ("state", "posted", "accepted", "linux", "9005"),
    ]


# --- 再送と、最後に状態が変わった時刻 ---


@pytest.mark.parametrize("accepted", [False, True])
def test_waiting_task_can_be_reposted_with_new_expires(
    store: st.StateStore, accepted: bool
) -> None:
    row = posted(store, ai_task(store))
    if accepted:
        row = store.transition(row.task_id, "accepted", linux(), now=NOW)
    later = NOW + timedelta(minutes=10)
    reposted = store.repost(row.task_id, expires=later + timedelta(minutes=5), now=later)
    assert reposted.state == row.state
    assert reposted.expires == later + timedelta(minutes=5)
    assert store.events(row.task_id)[-1].kind == "reposted"
    assert store.last_activity(row.task_id) == later


def test_shutdown_and_queued_tasks_are_not_reposted(store: st.StateStore) -> None:
    shutdown = posted(store, confirmed(store, "shutdown"))
    queued = ai_task(store)
    for task_id in (shutdown.task_id, queued.task_id):
        with pytest.raises(st.TransitionError):
            store.repost(task_id, expires=NOW, now=NOW)


def test_last_activity_counts_replies_but_not_creation(store: st.StateStore) -> None:
    row = ai_task(store)
    assert store.last_activity(row.task_id) is None
    posted(store, row)
    later = NOW + timedelta(minutes=3)
    store.transition(row.task_id, "accepted", linux(), now=later)
    assert store.last_activity(row.task_id) == later


def test_tasks_are_listed_by_state_in_creation_order(store: st.StateStore) -> None:
    first, second, third = ai_task(store), ai_task(store), ai_task(store)
    posted(store, second)
    assert [r.task_id for r in store.tasks(("queued",))] == [first.task_id, third.task_id]
    assert [r.task_id for r in store.tasks(("queued", "posted"))] == [
        first.task_id,
        second.task_id,
        third.task_id,
    ]


def test_dispatch_cancels_shutdown_that_got_no_reply_as_expired(store: st.StateStore) -> None:
    row = posted(store, confirmed(store, "shutdown"))
    cancelled = store.transition(row.task_id, "cancelled", DISPATCH, now=NOW, reason="expired")
    assert cancelled.cancel_reason == "expired"


# --- result（条件7・9） -----------------------------------------------------------------


def test_result_fields_are_kept_with_limits(store: st.StateStore) -> None:
    row = store.transition(posted(store, ai_task(store)).task_id, "accepted", linux(), now=NOW)
    location = env.Location(report="r" * 100, artifacts="fake-folder-id")
    versions = env.Versions(instruction="md5-a", spec="rev-b")
    used = store.apply_result(
        result(
            row.task_id,
            outcome="partial",
            reason="no_report",
            summary="あ" * 300 + "\x1b[31m",
            warnings=tuple(f"警告{i}" + "x" * 50 for i in range(10)),
            location=location,
            versions=versions,
        ),
        linux(9003),
        now=NOW,
    )
    assert used
    done = store.get(row.task_id)
    assert done is not None
    assert done.outcome == "partial" and done.result_reason == "no_report"
    assert done.summary is not None and len(done.summary) <= LIMITS.summary_chars
    assert "\x1b" not in done.summary
    assert len(done.warnings) == LIMITS.max_warnings
    assert all(len(w) <= LIMITS.max_warning_chars for w in done.warnings)
    assert done.location is not None
    assert len(done.location.report) <= LIMITS.max_reference_chars
    assert done.location.artifacts == "fake-folder-id"
    assert done.versions == versions
    assert done.result_message_id == "9003"


def test_result_after_lost_ack_still_finishes_ai_task(store: st.StateStore) -> None:
    row = posted(store, ai_task(store))
    assert store.apply_result(result(row.task_id), linux(), now=NOW)
    assert store.get(row.task_id).state == "done"  # type: ignore[union-attr]


def test_second_result_does_not_change_anything(store: st.StateStore) -> None:
    """``result`` は最初の1回だけ反映し、2回目以降は履歴にだけ保存する。"""
    row = store.transition(posted(store, ai_task(store)).task_id, "accepted", linux(), now=NOW)
    assert store.apply_result(result(row.task_id, summary="1回め"), linux(1), now=NOW)
    first = store.get(row.task_id)
    later = NOW + timedelta(minutes=1)
    second = result(row.task_id, outcome="error", summary="2回め")
    assert not store.apply_result(second, linux(2), now=later)
    assert store.get(row.task_id) == first
    assert store.events(row.task_id)[-1].kind == "result_ignored"


def test_result_for_cancelled_task_is_only_kept_in_history(store: st.StateStore) -> None:
    row = store.transition(ai_task(store).task_id, "cancelled", OWNER, now=NOW, reason="user")
    assert not store.apply_result(result(row.task_id), linux(), now=NOW)
    assert store.get(row.task_id).state == "cancelled"  # type: ignore[union-attr]


def test_result_for_unknown_task_changes_nothing(store: st.StateStore) -> None:
    assert not store.apply_result(result("t-20261202-0042"), linux(), now=NOW)
    assert store.get("t-20261202-0042") is None


def test_result_only_comes_from_the_linux_board(store: st.StateStore) -> None:
    row = posted(store, ai_task(store))
    for actor in (DISPATCH, OWNER, WINDOWS):
        with pytest.raises(st.TransitionError):
            store.apply_result(result(row.task_id), actor, now=NOW)


def test_ai_text_columns_have_a_hard_length_limit(store: st.StateStore) -> None:
    """コードの上限をすり抜けても、表の CHECK で投稿の上限（2,000字）を超えられない。"""
    row = ai_task(store)
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "UPDATE tasks SET summary = ? WHERE task_id = ?", ("x" * 2001, row.task_id)
        )


# --- 履歴は追記だけ（条件4・6） ------------------------------------------------------------


def test_board_post_is_kept_exactly_as_received(store: st.StateStore) -> None:
    content = 'SBX2 {"v":2,"type":"hello"}  　そのまま'
    store.record_board_post(
        message_id=1234, author_id=222222222222222222, webhook_id=None, content=content, now=NOW
    )
    posts = store.board_posts()
    assert [(p.message_id, p.author_id, p.webhook_id, p.content) for p in posts] == [
        (1234, 222222222222222222, None, content)
    ]
    assert posts[0].received_at == NOW


@pytest.mark.parametrize("table", ["events", "board_posts"])
@pytest.mark.parametrize("statement", ["UPDATE {table} SET id = id + 100", "DELETE FROM {table}"])
def test_history_rejects_update_and_delete(
    store: st.StateStore, table: str, statement: str
) -> None:
    ai_task(store)
    store.record_board_post(message_id=1, author_id=2, webhook_id=None, content="SBX2 {}", now=NOW)
    with pytest.raises(sqlite3.DatabaseError, match="append only"):
        store.connection.execute(statement.format(table=table))


def test_history_cannot_be_replaced_by_insert_or_replace(store: st.StateStore) -> None:
    row = ai_task(store)
    event_id = store.events(row.task_id)[0].id
    with pytest.raises(sqlite3.DatabaseError):
        store.connection.execute(
            "INSERT OR REPLACE INTO events (id, at, task_id, kind, actor_kind) "
            "VALUES (?, '2026-12-02T10:00:00Z', NULL, 'created', 'dispatch')",
            (event_id,),
        )
    assert store.events(row.task_id)[0].actor_id == "owner"


def test_failed_change_leaves_neither_state_nor_history(store: st.StateStore) -> None:
    row = ai_task(store)
    before = len(store.events(row.task_id))
    with pytest.raises(st.TransitionError):
        store.transition(row.task_id, "done", linux(), now=NOW)
    assert len(store.events(row.task_id)) == before


# --- 設定 ------------------------------------------------------------------------


def test_example_config_has_the_result_limits() -> None:
    data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    limits = st.parse_result_limits(data)
    assert limits.summary_chars == 500
    assert limits.max_warning_chars == 200
    assert limits.max_warnings == 20
    assert limits.max_reference_chars > 0


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("summary_chars", 0),
        ("summary_chars", 2001),
        ("max_warnings", "20"),
        ("max_warning_chars", True),
        ("max_reference_chars", -1),
    ],
)
def test_wrong_result_limits_are_refused(key: str, value: object) -> None:
    data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    data["limits"][key] = value
    with pytest.raises(st.StateError):
        st.parse_result_limits(data)


def test_warnings_are_stored_as_json_list(store: st.StateStore) -> None:
    row = posted(store, ai_task(store))
    store.apply_result(result(row.task_id, warnings=("a", "b")), linux(), now=NOW)
    raw = store.connection.execute(
        "SELECT warnings FROM tasks WHERE task_id = ?", (row.task_id,)
    ).fetchone()[0]
    assert json.loads(raw) == ["a", "b"]
    assert os.path.exists(store.path)

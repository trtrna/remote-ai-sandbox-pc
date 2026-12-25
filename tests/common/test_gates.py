"""実行前チェックのテスト（sbx.common.gates）"""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from sbx.common import envelope as env
from sbx.common import gates

PI_BOT = 111111111111111111
LINUX_BOT = 222222222222222222
FRONTEND_BOT = 333333333333333333
OWNER = 444444444444444444
WEBHOOK = 555555555555555555

BOOT_ID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
OTHER_BOOT_ID = "11111111-2222-3333-4444-555555555555"
EXPIRES = datetime(2026, 12, 2, 10, 5, tzinfo=UTC)
NOW = EXPIRES - timedelta(minutes=3)
GB = 1_000_000_000

CONFIG = gates.GateConfig(
    pi_board_bot_id=PI_BOT,
    expires_skew=timedelta(seconds=120),
    instruction_folder_ids=frozenset({"fake-instruction-folder"}),
    spec_folder_ids=frozenset({"fake-spec-folder"}),
    models=frozenset({"fake-model"}),
    min_free_disk_bytes=50 * GB,
)
ROOMY = gates.Capacity(busy=False, free_disk_bytes=200 * GB)


def task_data(**override: object) -> dict[str, object]:
    data: dict[str, object] = {
        "v": 2,
        "type": "task",
        "to": "linux",
        "task_id": "t-20261202-0001",
        "action": "ai_task",
        "source": "gdrive",
        "instruction_id": "fake-instruction-id",
        "spec_id": "fake-spec-id",
        "model": "fake-model",
        "expires": "2026-12-02T10:05:00Z",
    }
    data.update(override)
    return data


def simple_task(action: str, task_id: str = "t-20261202-0002") -> dict[str, object]:
    return {
        "v": 2,
        "type": "task",
        "to": "linux",
        "task_id": task_id,
        "action": action,
        "expires": "2026-12-02T10:05:00Z",
    }


def content(data: dict[str, object]) -> str:
    return env.PREFIX + json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def board_post(
    data: dict[str, object] | str,
    *,
    author: int = PI_BOT,
    webhook: int | None = None,
) -> gates.BoardPost:
    body = data if isinstance(data, str) else content(data)
    return gates.BoardPost(author_id=author, webhook_id=webhook, content=body)


def nothing_stored(_task_id: str) -> env.Ack | None:
    return None


def evaluate(
    post_: gates.BoardPost,
    *,
    now: datetime = NOW,
    stored: Callable[[str], env.Ack | gates.ProcessedWithoutAck | None] = nothing_stored,
    capacity: gates.Capacity = ROOMY,
    boot_id: str = BOOT_ID,
) -> gates.Decision:
    return gates.evaluate(
        post_,
        config=CONFIG,
        now=now,
        boot_id=boot_id,
        stored_ack=stored,
        capacity=capacity,
    )


def assert_rejected(decision: gates.Decision, kind: str, reason: str, *, record: bool) -> None:
    assert isinstance(decision, gates.Reply)
    assert decision.ack.status == "rejected"
    assert decision.ack.kind == kind
    assert decision.ack.reason == reason
    assert decision.ack.task_id == "t-20261202-0001" or decision.ack.task_id.startswith("t-")
    assert decision.record is record
    # 応答は、そのまま投稿できる形式である
    assert env.parse(env.encode(decision.ack).content) == decision.ack


# --- 通る -------------------------------------------------------------------


def test_valid_ai_task_is_accepted() -> None:
    decision = evaluate(board_post(task_data()))
    assert isinstance(decision, gates.Accept)
    assert decision.task.task_id == "t-20261202-0001"
    assert decision.task.action == "ai_task"


@pytest.mark.parametrize("action", ["boot_windows", "shutdown"])
def test_valid_machine_task_is_accepted(action: str) -> None:
    decision = evaluate(board_post(simple_task(action)))
    assert isinstance(decision, gates.Accept)
    assert decision.task.action == action


# --- 応答しない場合（形式、送信元、宛先） ---


@pytest.mark.parametrize(
    "body",
    [
        "こんにちは",
        "SBX1 {}",
        "SBX2 {broken",
        'SBX2 {"v":2,"type":"task"}',
        "",
    ],
)
def test_broken_message_is_dropped(body: str) -> None:
    assert isinstance(evaluate(board_post(body)), gates.Drop)


@pytest.mark.parametrize("author", [OWNER, FRONTEND_BOT, LINUX_BOT])
def test_post_by_anyone_but_pi_board_bot_is_dropped(author: int) -> None:
    decision = evaluate(board_post(task_data(), author=author))
    assert isinstance(decision, gates.Drop)
    assert decision.reason == "not_pi_board_bot"


def test_webhook_post_is_dropped_even_with_pi_bot_id() -> None:
    decision = evaluate(board_post(task_data(), author=PI_BOT, webhook=WEBHOOK))
    assert isinstance(decision, gates.Drop)
    assert decision.reason == "webhook"


@pytest.mark.parametrize("to", ["pi", "windows", "LINUX", ""])
def test_task_not_addressed_to_linux_is_dropped(to: str) -> None:
    decision = evaluate(board_post(task_data(to=to)))
    assert isinstance(decision, gates.Drop)
    assert decision.reason == "wrong_to"


@pytest.mark.parametrize("task_id", ["../x", "t-2026120-1", "", "t-abcdefgh-ijkl", 12345678])
def test_task_with_wrong_task_id_is_dropped(task_id: object) -> None:
    decision = evaluate(board_post(task_data(task_id=task_id)))
    assert isinstance(decision, gates.Drop)
    assert decision.reason == "broken"


@pytest.mark.parametrize("kind", ["hello", "ack", "result"])
def test_linux_side_message_types_from_pi_bot_are_dropped(kind: str) -> None:
    messages = {
        "hello": {"v": 2, "type": "hello", "to": "pi", "boot_id": BOOT_ID, "last_task_id": None},
        "ack": {
            "v": 2,
            "type": "ack",
            "to": "pi",
            "task_id": "t-20261202-0001",
            "status": "accepted",
        },
        "result": {
            "v": 2,
            "type": "result",
            "to": "pi",
            "task_id": "t-20261202-0001",
            "outcome": "done",
            "summary": "",
            "warnings": [],
        },
    }
    decision = evaluate(board_post(messages[kind]))
    assert isinstance(decision, gates.Drop)


def test_dropped_message_does_not_look_at_records_or_capacity() -> None:
    def explode(_task_id: str) -> env.Ack | None:
        raise AssertionError("stored_ack must not be called")

    decision = evaluate(board_post(task_data(), author=OWNER), stored=explode)
    assert isinstance(decision, gates.Drop)


# --- チェック4：有効期限 ---


def test_expired_task_is_rejected_as_transient() -> None:
    now = EXPIRES + timedelta(seconds=121)
    assert_rejected(
        evaluate(board_post(task_data()), now=now), "transient", "expired", record=False
    )


def test_task_within_two_minutes_after_expires_is_accepted() -> None:
    for seconds in (1, 119, 120):
        now = EXPIRES + timedelta(seconds=seconds)
        assert isinstance(evaluate(board_post(task_data()), now=now), gates.Accept)


def test_expired_shutdown_is_also_rejected() -> None:
    now = EXPIRES + timedelta(minutes=10)
    decision = evaluate(board_post(simple_task("shutdown")), now=now)
    assert_rejected(decision, "transient", "expired", record=False)


# --- チェック5：重複 ---


@pytest.mark.parametrize(
    "stored_ack",
    [
        env.Ack(
            task_id="t-20261202-0001",
            status="accepted",
            versions=env.Versions(instruction="md5-a", spec="md5-b"),
        ),
        env.Ack(
            task_id="t-20261202-0001",
            status="rejected",
            kind="permanent",
            reason="model_not_allowed",
        ),
    ],
)
def test_processed_task_resends_stored_ack(stored_ack: env.Ack) -> None:
    def stored(task_id: str) -> env.Ack | None:
        return stored_ack if task_id == "t-20261202-0001" else None

    decision = evaluate(board_post(task_data()), stored=stored)
    assert isinstance(decision, gates.Resend)
    assert decision.ack is stored_ack


def test_processed_task_is_resent_even_when_busy_or_not_allowed() -> None:
    stored_ack = env.Ack(task_id="t-20261202-0001", status="accepted")
    decision = evaluate(
        board_post(task_data(model="other-model")),
        stored=lambda _: stored_ack,
        capacity=gates.Capacity(busy=True, free_disk_bytes=0),
    )
    assert isinstance(decision, gates.Resend)


def test_processed_without_ack_is_dropped_and_not_run() -> None:
    """壊れた記録を移した task_id：処理済みとして扱い、送り直せる ack がないので返事をしない。"""
    decision = evaluate(
        board_post(task_data()),
        stored=lambda _: gates.PROCESSED_WITHOUT_ACK,
    )
    assert isinstance(decision, gates.Drop)
    assert decision.reason == "processed_without_ack"


def test_expired_is_checked_before_processed_without_ack() -> None:
    """チェックの順番どおり、処理済みかどうかより先に有効期限を確認する。"""
    decision = evaluate(
        board_post(task_data()),
        now=EXPIRES + timedelta(minutes=10),
        stored=lambda _: gates.PROCESSED_WITHOUT_ACK,
    )
    assert_rejected(decision, "transient", "expired", record=False)


# --- チェック6：操作とモデル ---


def test_unknown_action_is_rejected_as_permanent() -> None:
    decision = evaluate(board_post(simple_task("format_disk", "t-20261202-0001")))
    assert_rejected(decision, "permanent", "unknown_action", record=True)


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"source": "github"}, "unknown_source"),
        ({"model": "other-model"}, "model_not_allowed"),
    ],
)
def test_not_allowed_ai_task_is_rejected_as_permanent(
    override: dict[str, object], reason: str
) -> None:
    decision = evaluate(board_post(task_data(**override)))
    assert_rejected(decision, "permanent", reason, record=True)


def test_empty_allowlist_allows_nothing() -> None:
    config = gates.GateConfig(
        pi_board_bot_id=PI_BOT,
        expires_skew=timedelta(seconds=120),
        instruction_folder_ids=frozenset(),
        spec_folder_ids=frozenset(),
        models=frozenset(),
        min_free_disk_bytes=50 * GB,
    )
    decision = gates.evaluate(
        board_post(task_data()),
        config=config,
        now=NOW,
        boot_id=BOOT_ID,
        stored_ack=nothing_stored,
        capacity=ROOMY,
    )
    # ファイルの保存場所は後で確認するため、ここではモデルを使って拒否させる
    assert_rejected(decision, "permanent", "model_not_allowed", record=True)
    assert_rejected(
        gates.check_folders(
            ai_task(),
            config,
            instruction_parents=frozenset({"fake-instruction-folder"}),
            spec_parents=frozenset({"fake-spec-folder"}),
        ),
        "permanent",
        "instruction_not_allowed",
        record=True,
    )


def test_unlisted_ids_pass_evaluate_and_wait_for_the_folder_check() -> None:
    """指示と仕様は、保存されているフォルダーで判断する。"""
    decision = evaluate(
        board_post(task_data(instruction_id="any-instruction-id", spec_id="any-spec-id"))
    )
    assert isinstance(decision, gates.Accept)


# --- チェック6：ファイルの保存場所 ---


def ai_task() -> env.Task:
    message = env.parse("SBX2 " + json.dumps(task_data()))
    assert isinstance(message, env.Task)
    return message


def check(instruction: frozenset[str], spec: frozenset[str]) -> gates.Reply | None:
    return gates.check_folders(
        ai_task(), CONFIG, instruction_parents=instruction, spec_parents=spec
    )


def test_files_directly_in_allowed_folders_pass() -> None:
    assert check(frozenset({"fake-instruction-folder"}), frozenset({"fake-spec-folder"})) is None


def test_file_with_an_extra_parent_still_passes_when_one_parent_is_allowed() -> None:
    both = frozenset({"other-folder", "fake-instruction-folder"})
    assert check(both, frozenset({"fake-spec-folder"})) is None


@pytest.mark.parametrize(
    ("instruction", "spec", "reason"),
    [
        (frozenset({"other-folder"}), frozenset({"fake-spec-folder"}), "instruction_not_allowed"),
        (frozenset({"fake-instruction-folder"}), frozenset({"other-folder"}), "spec_not_allowed"),
        # 親が見えない（マイドライブの直下、共有されていないフォルダー、ゴミ箱）
        (frozenset(), frozenset({"fake-spec-folder"}), "instruction_not_allowed"),
        (frozenset({"fake-instruction-folder"}), frozenset(), "spec_not_allowed"),
        # 指示を仕様のフォルダーに保存した場合も、その逆の場合も拒否する
        (
            frozenset({"fake-spec-folder"}),
            frozenset({"fake-spec-folder"}),
            "instruction_not_allowed",
        ),
        (
            frozenset({"fake-instruction-folder"}),
            frozenset({"fake-instruction-folder"}),
            "spec_not_allowed",
        ),
    ],
)
def test_files_outside_allowed_folders_are_rejected_as_permanent(
    instruction: frozenset[str], spec: frozenset[str], reason: str
) -> None:
    assert_rejected(check(instruction, spec), "permanent", reason, record=True)


def test_folder_check_is_only_for_ai_task() -> None:
    task = env.Task(task_id="t-20261202-0001", action="shutdown", expires=EXPIRES)
    with pytest.raises(ValueError, match="ai_task"):
        gates.check_folders(task, CONFIG, instruction_parents=frozenset(), spec_parents=frozenset())


def test_boot_entry_mismatch_is_rejected_as_permanent() -> None:
    task = env.Task(task_id="t-20261202-0001", action="boot_windows", expires=EXPIRES)
    assert_rejected(
        gates.boot_entry_mismatch(task), "permanent", "boot_entry_mismatch", record=True
    )


# --- チェック7：実行できる状態 ---


BUSY = gates.Capacity(busy=True, free_disk_bytes=200 * GB)


@pytest.mark.parametrize("action", ["ai_task", "boot_windows"])
def test_task_while_another_is_running_is_rejected_as_busy(action: str) -> None:
    data = task_data() if action == "ai_task" else simple_task(action, "t-20261202-0001")
    decision = evaluate(board_post(data), capacity=BUSY)
    assert_rejected(decision, "transient", "busy", record=False)


def test_shutdown_is_accepted_while_busy() -> None:
    decision = evaluate(
        board_post(simple_task("shutdown")),
        capacity=gates.Capacity(busy=True, free_disk_bytes=0),
    )
    assert isinstance(decision, gates.Accept)


def test_ai_task_with_low_disk_is_rejected_as_disk_low() -> None:
    low = gates.Capacity(busy=False, free_disk_bytes=50 * GB - 1)
    assert_rejected(
        evaluate(board_post(task_data()), capacity=low), "transient", "disk_low", record=False
    )


def test_ai_task_with_exactly_min_disk_is_accepted() -> None:
    edge = gates.Capacity(busy=False, free_disk_bytes=50 * GB)
    assert isinstance(evaluate(board_post(task_data()), capacity=edge), gates.Accept)


def test_boot_windows_does_not_check_disk() -> None:
    low = gates.Capacity(busy=False, free_disk_bytes=0)
    assert isinstance(evaluate(board_post(simple_task("boot_windows")), capacity=low), gates.Accept)


def test_drive_error_is_rejected_as_transient() -> None:
    task = env.parse(content(task_data()))
    assert isinstance(task, env.Task)
    assert_rejected(gates.drive_error(task), "transient", "drive_error", record=False)


def test_inbox_error_is_rejected_as_transient() -> None:
    """Google Driveからは読み込めたが、``inbox`` に配置できなかった場合は、一時的な拒否とする。"""
    task = env.parse(content(task_data()))
    assert isinstance(task, env.Task)
    assert_rejected(gates.inbox_error(task), "transient", "inbox_error", record=False)


# --- チェックの順番 ---


def test_gate6_comes_before_gate7() -> None:
    decision = evaluate(board_post(task_data(model="other-model")), capacity=BUSY)
    assert_rejected(decision, "permanent", "model_not_allowed", record=True)


def test_gate4_expiry_comes_before_gate6() -> None:
    now = EXPIRES + timedelta(minutes=10)
    decision = evaluate(board_post(task_data(model="other-model")), now=now)
    assert_rejected(decision, "transient", "expired", record=False)


# --- idle --------------------------------------------------------------------


def idle_data(**override: object) -> dict[str, object]:
    data: dict[str, object] = {
        "v": 2,
        "type": "idle",
        "to": "linux",
        "expires": "2026-12-02T10:05:00Z",
        "boot_id": BOOT_ID,
    }
    data.update(override)
    return data


def test_idle_for_this_boot_is_accepted() -> None:
    decision = evaluate(board_post(idle_data()))
    assert isinstance(decision, gates.AcceptIdle)


def test_idle_for_another_boot_is_dropped() -> None:
    decision = evaluate(board_post(idle_data(boot_id=OTHER_BOOT_ID)))
    assert isinstance(decision, gates.Drop)
    assert decision.reason == "stale_idle"


def test_expired_idle_is_dropped() -> None:
    decision = evaluate(board_post(idle_data()), now=EXPIRES + timedelta(seconds=121))
    assert isinstance(decision, gates.Drop)
    assert decision.reason == "expired_idle"


@pytest.mark.parametrize("author", [OWNER, FRONTEND_BOT, LINUX_BOT])
def test_idle_from_anyone_but_pi_board_bot_is_dropped(author: int) -> None:
    assert isinstance(evaluate(board_post(idle_data(), author=author)), gates.Drop)


def test_idle_not_addressed_to_linux_is_dropped() -> None:
    assert isinstance(evaluate(board_post(idle_data(to="pi"))), gates.Drop)

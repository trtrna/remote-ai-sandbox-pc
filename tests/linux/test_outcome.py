"""作業の結果の判定のテスト（sbx.linux.outcome）"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
from fakes import COLLECT_CONFIG, START, FakeClock, FakeSystem

from sbx.common import envelope as env
from sbx.linux import collect as col
from sbx.linux import outcome as oc
from sbx.linux.config import OutcomeConfig
from sbx.linux.records import TaskRecord

pytestmark = pytest.mark.asyncio

TASK_ID = "t-20261202-0001"
MARKER = "fake usage limit marker"
NO_MARKERS = OutcomeConfig(limit_markers=())
WITH_MARKER = OutcomeConfig(limit_markers=(MARKER,))


def running_record() -> TaskRecord:
    task = env.Task(
        task_id=TASK_ID,
        action="ai_task",
        expires=START + timedelta(minutes=5),
        source="gdrive",
        instruction_id="fake-instruction-id",
        spec_id="fake-spec-id",
        model="fake-model",
    )
    ack = env.Ack(
        task_id=TASK_ID, status="accepted", versions=env.Versions(instruction="a", spec="b")
    )
    return TaskRecord.accepted(task, ack).to_running(START)


def staged(
    tmp_path: Path,
    *,
    exit_code: int | None = 0,
    report: bool = True,
    claude: str | None = '{"result":"ok"}',
) -> Path:
    root = tmp_path / "outbox"
    root.mkdir()
    if exit_code is not None:
        (root / "result.json").write_text(json.dumps({"v": 1, "exit_code": exit_code}))
    if report:
        (root / "作業完了.md").write_text("終わりました", encoding="utf-8")
    if claude is not None:
        (root / "claude.json").write_text(claude, encoding="utf-8")
    return root


async def judge(
    root: Path, *, service_result: str = "success", config: OutcomeConfig = NO_MARKERS
) -> col.Verdict:
    system = FakeSystem()
    system.service_result = service_result
    return await oc.OutcomeJudge(system=system, config=config)(running_record(), root)


# --- 時間切れ ------------------------------------------------------------------


async def test_service_result_timeout_is_hard_timeout_even_without_result_json(
    tmp_path: Path,
) -> None:
    root = staged(tmp_path, exit_code=None, report=False, claude=None)
    assert await judge(root, service_result="timeout") == col.Verdict(outcome="hard_timeout")


async def test_hard_timeout_comes_before_what_result_json_says(tmp_path: Path) -> None:
    root = staged(tmp_path, exit_code=0)
    assert (await judge(root, service_result="timeout")).outcome == "hard_timeout"


async def test_exit_code_124_is_soft_timeout(tmp_path: Path) -> None:
    root = staged(tmp_path, exit_code=124)
    assert await judge(root) == col.Verdict(outcome="soft_timeout")


async def test_soft_timeout_comes_before_limit(tmp_path: Path) -> None:
    root = staged(tmp_path, exit_code=124, claude=MARKER)
    assert (await judge(root, config=WITH_MARKER)).outcome == "soft_timeout"


# --- 利用上限 --------------------------------------------------------------------


async def test_limit_marker_in_claude_json_is_limit(tmp_path: Path) -> None:
    root = staged(tmp_path, exit_code=1, claude=f'{{"result":"{MARKER}"}}')
    assert await judge(root, config=WITH_MARKER) == col.Verdict(outcome="limit")


async def test_limit_marker_is_found_across_read_chunks(tmp_path: Path) -> None:
    padding = "x" * (col.READ_CHUNK - len(MARKER) // 2)
    root = staged(tmp_path, exit_code=1, claude=padding + MARKER)
    assert (await judge(root, config=WITH_MARKER)).outcome == "limit"


async def test_limit_is_found_even_when_result_json_is_missing(tmp_path: Path) -> None:
    root = staged(tmp_path, exit_code=None, claude=MARKER)
    assert (await judge(root, config=WITH_MARKER)).outcome == "limit"


async def test_without_markers_limit_is_never_given(tmp_path: Path) -> None:
    """初期設定では、利用上限の判定を行わない。"""
    root = staged(tmp_path, exit_code=1, claude=MARKER)
    assert (await judge(root, config=NO_MARKERS)).outcome == "error"


async def test_limit_marker_outside_claude_json_is_ignored(tmp_path: Path) -> None:
    """AIが作業完了.md や成果物に目印を書いても ``limit`` にはしない。"""
    root = staged(tmp_path, exit_code=0)
    (root / "作業完了.md").write_text(MARKER, encoding="utf-8")
    (root / "project").mkdir()
    (root / "project" / "notes.txt").write_text(MARKER, encoding="utf-8")
    assert (await judge(root, config=WITH_MARKER)).outcome == "done"


# --- 正常に終わったとき --------------------------------------------------------


async def test_exit_code_0_with_report_is_done(tmp_path: Path) -> None:
    assert await judge(staged(tmp_path, exit_code=0)) == col.Verdict(outcome="done")


async def test_exit_code_0_without_report_is_partial(tmp_path: Path) -> None:
    root = staged(tmp_path, exit_code=0, report=False)
    assert await judge(root) == col.Verdict(outcome="partial", reason=oc.NO_REPORT)


async def test_report_that_is_a_directory_does_not_count(tmp_path: Path) -> None:
    root = staged(tmp_path, exit_code=0, report=False)
    (root / "作業完了.md").mkdir()
    assert (await judge(root)).outcome == "partial"


# --- error ---------------------------------------------------------------------


async def test_nonzero_exit_code_is_error(tmp_path: Path) -> None:
    root = staged(tmp_path, exit_code=1)
    assert await judge(root) == col.Verdict(outcome="error", reason=oc.AI_EXIT_NONZERO)


async def test_missing_result_json_is_error(tmp_path: Path) -> None:
    root = staged(tmp_path, exit_code=None)
    assert await judge(root) == col.Verdict(outcome="error", reason=oc.NO_RESULT_JSON)


async def test_missing_staging_is_error(tmp_path: Path) -> None:
    """成果物のディレクトリがない場合（空の一時領域を渡す）"""
    root = tmp_path / "outbox"
    root.mkdir()
    assert await judge(root) == col.Verdict(outcome="error", reason=oc.NO_RESULT_JSON)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"\xff\xfe",
        b"[]",
        b'{"exit_code":0}',
        b'{"v":2,"exit_code":0}',
        b'{"v":1}',
        b'{"v":1,"exit_code":"0"}',
        b'{"v":1,"exit_code":true}',
        b'{"v":1,"exit_code":0.0}',
        b'{"v":1,"exit_code":-1}',
        b'{"v":1,"exit_code":256}',
        b'{"v":1,"exit_code":0,"extra":1}',
        b'{"v":1,"exit_code":1,"exit_code":0}',
        b'{"v":1,"exit_code":0}' + b" " * oc.MAX_RESULT_JSON_BYTES,
    ],
)
async def test_broken_result_json_is_error(tmp_path: Path, body: bytes) -> None:
    root = staged(tmp_path, exit_code=None)
    (root / "result.json").write_bytes(body)
    assert await judge(root) == col.Verdict(outcome="error", reason=oc.BROKEN_RESULT_JSON)


async def test_result_json_that_is_a_directory_is_error(tmp_path: Path) -> None:
    root = staged(tmp_path, exit_code=None)
    (root / "result.json").mkdir()
    assert await judge(root) == col.Verdict(outcome="error", reason=oc.BROKEN_RESULT_JSON)


async def test_result_json_link_is_not_followed(tmp_path: Path) -> None:
    root = staged(tmp_path, exit_code=None)
    target = tmp_path / "elsewhere.json"
    target.write_text('{"v":1,"exit_code":0}')
    (root / "result.json").symlink_to(target)
    assert await judge(root) == col.Verdict(outcome="error", reason=oc.BROKEN_RESULT_JSON)


async def test_claude_json_link_is_not_followed(tmp_path: Path) -> None:
    root = staged(tmp_path, exit_code=1, claude=None)
    target = tmp_path / "elsewhere.json"
    target.write_text(MARKER)
    (root / "claude.json").symlink_to(target)
    assert (await judge(root, config=WITH_MARKER)).outcome == "error"


async def test_every_verdict_has_a_reason_of_the_board_shape(tmp_path: Path) -> None:
    """``reason`` は、メッセージで使える形式にする（小文字、数字、``_``）。"""
    for reason in (oc.NO_REPORT, oc.AI_EXIT_NONZERO, oc.NO_RESULT_JSON, oc.BROKEN_RESULT_JSON):
        env.Result(task_id=TASK_ID, outcome="error", reason=reason)


# --- 成果物の検査との組み合わせ ---


async def test_collector_uses_the_judge_on_the_staged_copy(tmp_path: Path) -> None:
    outbox_root = tmp_path / "ai-outbox"
    outbox = outbox_root / TASK_ID
    outbox.mkdir(parents=True)
    (outbox / "result.json").write_text('{"v":1,"exit_code":124}')
    (outbox / "作業完了.md").write_text("途中まで", encoding="utf-8")
    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    system = FakeSystem()

    async def publish(package: col.Package) -> col.PublishResult:
        return col.PublishResult(location=None)

    collector = col.Collector(
        outbox_root=outbox_root,
        staging_root=staging_root,
        inbox=inbox,
        config=COLLECT_CONFIG,
        system=system,
        clock=FakeClock(),
        poll_interval=timedelta(seconds=10),
        judge=oc.OutcomeJudge(system=system, config=NO_MARKERS),
        publish=publish,
    )
    result = await collector(running_record())
    assert result.outcome == "soft_timeout"

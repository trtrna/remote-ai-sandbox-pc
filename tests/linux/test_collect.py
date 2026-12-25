"""成果物の検査のテスト（sbx.linux.collect）

テスト用の認証情報は、実行時に組み立てる（リポジトリの検査で誤検出されないようにするため）。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import stat
import zipfile
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest
from fakes import COLLECT_CONFIG, START, FakeClock, FakeSystem

from sbx.common import envelope as env
from sbx.linux import collect as col
from sbx.linux.config import CollectConfig
from sbx.linux.records import TaskRecord

pytestmark = pytest.mark.asyncio

TASK_ID = "t-20261202-0001"
VERSIONS = env.Versions(instruction="md5-a", spec="rev-b")
POLL = timedelta(seconds=10)

# テスト用の認証情報（実行時に組み立てる）
FAKE_SK = "sk-" + "ant-" + "oat01-" + "A" * 40
FAKE_PRIVATE_KEY = (
    "-----BEGIN "
    + "OPENSSH PRIVATE KEY-----\n"
    + "QUFBQQ==\n"
    + "-----END "
    + "OPENSSH PRIVATE KEY-----\n"
)
FAKE_GITHUB = "gh" + "p_" + "a" * 36
FAKE_GOOGLE_REFRESH = "1/" + "/0" + "g" * 40


def running_record(task_id: str = TASK_ID) -> TaskRecord:
    task = env.Task(
        task_id=task_id,
        action="ai_task",
        expires=START + timedelta(minutes=5),
        source="gdrive",
        instruction_id="fake-instruction-id",
        spec_id="fake-spec-id",
        model="fake-model",
    )
    ack = env.Ack(task_id=task_id, status="accepted", versions=VERSIONS)
    return TaskRecord.accepted(task, ack).to_running(START)


@dataclass
class Published:
    report: str | None
    zip_names: list[str] | None
    zip_files: dict[str, bytes]
    manifest: dict[str, object] | None


class FakePublisher:
    """Google Driveへの保存のモック。受け取った内容を記録する。"""

    def __init__(self) -> None:
        self.calls: list[Published] = []
        self.error: Exception | None = None
        self.warnings: tuple[str, ...] = ()

    async def __call__(self, package: col.Package) -> col.PublishResult:
        report = package.report.read_text(encoding="utf-8") if package.report else None
        names = None
        files: dict[str, bytes] = {}
        manifest = None
        for path in package.artifacts:
            if path.name == "project.zip":
                with zipfile.ZipFile(io.BytesIO(path.read_bytes())) as archive:
                    names = archive.namelist()
                    files = {n: archive.read(n) for n in names}
            elif path.name == "manifest.json":
                manifest = json.loads(path.read_text(encoding="utf-8"))
        self.calls.append(Published(report, names, files, manifest))
        if self.error is not None:
            raise self.error
        location = env.Location(
            report=f"sbx-reports/{package.task_id}.md", artifacts="sbx-artifacts"
        )
        return col.PublishResult(location=location, warnings=self.warnings)


class World:
    def __init__(self, tmp_path: Path, config: CollectConfig = COLLECT_CONFIG) -> None:
        self.tmp = tmp_path
        self.outbox_root = tmp_path / "ai-outbox"
        self.outbox_root.mkdir()
        self.outbox = self.outbox_root / TASK_ID
        self.outbox.mkdir()
        (self.outbox / "project").mkdir()
        self.staging_root = tmp_path / "staging"
        self.staging_root.mkdir(mode=0o700)
        self.inbox = tmp_path / "ai-inbox"
        self.inbox.mkdir()
        (self.inbox / "task.json").write_text(
            json.dumps({"v": 1, "task_id": TASK_ID, "model": "fake-model"}), encoding="utf-8"
        )
        self.system = FakeSystem()
        self.clock = FakeClock()
        self.publish = FakePublisher()
        self.verdict = col.Verdict(outcome="done")
        self.judged: list[Path] = []
        self.config = config

    async def judge(self, record: TaskRecord, staging: Path) -> col.Verdict:
        self.judged.append(staging)
        return self.verdict

    def collector(self) -> col.Collector:
        return col.Collector(
            outbox_root=self.outbox_root,
            staging_root=self.staging_root,
            inbox=self.inbox,
            config=self.config,
            system=self.system,
            clock=self.clock,
            poll_interval=POLL,
            judge=self.judge,
            publish=self.publish,
        )

    async def run(self) -> env.Result:
        return await self.collector()(running_record())

    def write(self, relative: str, content: str | bytes) -> Path:
        path = self.outbox / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            path.write_text(content, encoding="utf-8")
        else:
            path.write_bytes(content)
        return path

    @property
    def published(self) -> Published:
        [only] = self.publish.calls
        return only


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def has_warning(result: env.Result, fragment: str) -> bool:
    return any(fragment in w for w in result.warnings)


# --- 正常な場合 ---


async def test_project_is_zipped_with_manifest_and_report(world: World) -> None:
    world.write("作業完了.md", "# 作業完了\nできました\n")
    world.write("progress.md", "途中\n")
    world.write("result.json", '{"exit_code":0}')
    world.write("project/a.txt", "hello")
    world.write("project/sub/b.bin", b"\x00\x01\x02")

    result = await world.run()

    published = world.published
    assert published.report == "# 作業完了\nできました\n"
    assert published.zip_names == ["a.txt", "sub/b.bin"]
    assert published.zip_files == {"a.txt": b"hello", "sub/b.bin": b"\x00\x01\x02"}
    manifest = published.manifest
    assert manifest is not None
    assert manifest["task_id"] == TASK_ID
    assert manifest["model"] == "fake-model"
    assert manifest["outcome"] == "done"
    assert manifest["versions"] == {"instruction": "md5-a", "spec": "rev-b"}
    assert manifest["files"] == [
        {"path": "a.txt", "size": 5, "sha256": hashlib.sha256(b"hello").hexdigest()},
        {
            "path": "sub/b.bin",
            "size": 3,
            "sha256": hashlib.sha256(b"\x00\x01\x02").hexdigest(),
        },
    ]
    assert manifest["total_bytes"] == 8

    assert result.task_id == TASK_ID
    assert result.outcome == "done"
    assert result.versions == VERSIONS
    assert result.location == env.Location(
        report=f"sbx-reports/{TASK_ID}.md", artifacts="sbx-artifacts"
    )
    assert "できました" in result.summary
    assert result.warnings == ()


async def test_outcome_and_reason_come_from_the_judge(world: World) -> None:
    world.write("作業完了.md", "途中まで")
    world.verdict = col.Verdict(outcome="soft_timeout", reason="timeout_exit_124")
    result = await world.run()
    assert (result.outcome, result.reason) == ("soft_timeout", "timeout_exit_124")
    assert world.published.manifest is not None
    assert world.published.manifest["outcome"] == "soft_timeout"


async def test_judge_sees_the_staged_copy(world: World) -> None:
    world.write("result.json", '{"exit_code":124}')
    seen: list[str] = []

    async def look(record: TaskRecord, staging: Path) -> col.Verdict:
        assert staging == world.staging_root / TASK_ID / "outbox"
        seen.append((staging / "result.json").read_text(encoding="utf-8"))
        return col.Verdict(outcome="soft_timeout")

    world.judge = look  # type: ignore[method-assign]
    await world.run()
    assert seen == ['{"exit_code":124}']


async def test_staging_is_removed_afterwards(world: World) -> None:
    world.write("project/a.txt", "x")
    await world.run()
    assert list(world.staging_root.iterdir()) == []


async def test_leftover_staging_from_earlier_attempt_is_replaced(world: World) -> None:
    old = world.staging_root / TASK_ID / "outbox" / "project"
    old.mkdir(parents=True)
    (old / "stale.txt").write_text("old", encoding="utf-8")
    world.write("project/a.txt", "new")
    await world.run()
    assert world.published.zip_names == ["a.txt"]


async def test_staged_files_are_private(world: World) -> None:
    world.write("project/a.txt", "x")

    async def look(record: TaskRecord, staging: Path) -> col.Verdict:
        for path in staging.rglob("*"):
            mode = stat.S_IMODE(path.lstat().st_mode)
            assert mode & 0o077 == 0, path
        return col.Verdict(outcome="done")

    world.judge = look  # type: ignore[method-assign]
    await world.run()


async def test_ai_made_project_zip_does_not_replace_the_package(world: World) -> None:
    world.write("project.zip", b"not a zip")
    world.write("manifest.json", "{}")
    world.write("project/a.txt", "x")
    await world.run()
    assert world.published.zip_names == ["a.txt"]
    assert world.published.manifest is not None
    assert world.published.manifest["task_id"] == TASK_ID


async def test_model_is_null_when_inbox_belongs_to_another_task(world: World) -> None:
    (world.inbox / "task.json").write_text(
        json.dumps({"v": 1, "task_id": "t-20261202-0009", "model": "other"}), encoding="utf-8"
    )
    await world.run()
    assert world.published.manifest is not None
    assert world.published.manifest["model"] is None


# --- 受け付けないもの ---------------------------------------------------------------


async def test_symlinks_are_not_copied_or_followed(world: World) -> None:
    secret = world.tmp / "secret.txt"
    secret.write_text("outside", encoding="utf-8")
    world.write("project/ok.txt", "ok")
    os.symlink(secret, world.outbox / "project" / "link.txt")
    os.symlink(world.tmp, world.outbox / "project" / "dirlink")

    result = await world.run()

    assert world.published.zip_names == ["ok.txt"]
    assert has_warning(result, "link.txt")
    assert has_warning(result, "dirlink")
    assert secret.read_text(encoding="utf-8") == "outside"


async def test_fifo_and_socket_are_not_copied(world: World) -> None:
    os.mkfifo(world.outbox / "project" / "pipe")
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(world.outbox / "project" / "sock"))
    try:
        world.write("project/ok.txt", "ok")
        result = await world.run()
    finally:
        server.close()

    assert world.published.zip_names == ["ok.txt"]
    assert has_warning(result, "pipe")
    assert has_warning(result, "sock")


async def test_outbox_itself_as_symlink_is_refused(world: World) -> None:
    real = world.tmp / "elsewhere"
    real.mkdir()
    (real / "作業完了.md").write_text("偽物", encoding="utf-8")
    os.rename(world.outbox, world.tmp / "moved")
    os.symlink(real, world.outbox)

    result = await world.run()

    assert world.publish.calls == []
    assert has_warning(result, "成果物の")


@pytest.mark.skipif(os.geteuid() == 0, reason="root は権限に関係なく読める")
async def test_unreadable_files_become_warnings(world: World) -> None:
    world.write("project/ok.txt", "ok")
    hidden = world.write("project/hidden.txt", "x")
    hidden.chmod(0)
    locked = world.outbox / "project" / "locked"
    locked.mkdir()
    (locked / "x.txt").write_text("x", encoding="utf-8")
    locked.chmod(0)
    try:
        result = await world.run()
    finally:
        locked.chmod(0o700)

    assert world.published.zip_names == ["ok.txt"]
    assert has_warning(result, "hidden.txt")
    assert has_warning(result, "locked")


async def test_missing_outbox_is_a_warning_and_nothing_is_published(world: World) -> None:
    os.rename(world.outbox, world.tmp / "gone")
    world.verdict = col.Verdict(outcome="error", reason="no_output")
    result = await world.run()
    assert world.publish.calls == []
    assert has_warning(result, "成果物の")
    assert result.outcome == "error"


# --- 上限 ------------------------------------------------------------------------


async def test_too_many_files_stops_copy_and_only_report_is_published(world: World) -> None:
    world.write("作業完了.md", "多すぎました")
    for i in range(25):
        world.write(f"project/f{i:02d}.txt", "x")
    result = await world.run()

    assert world.published.report == "多すぎました"
    assert world.published.zip_names is None
    assert world.published.manifest is None
    assert has_warning(result, "上限")


async def test_too_large_total_stops_copy(world: World) -> None:
    world.write("作業完了.md", "大きすぎました")
    world.write("project/big.bin", b"x" * 20_000)
    result = await world.run()
    assert world.published.zip_names is None
    assert has_warning(result, "上限")


async def test_too_long_filename_stops_copy(world: World) -> None:
    world.write("作業完了.md", "長すぎました")
    world.write("project/" + "n" * 50 + ".txt", "x")
    result = await world.run()
    assert world.published.zip_names is None
    assert has_warning(result, "上限")


# --- 作業完了.md -------------------------------------------------------------------


async def test_missing_report_is_a_warning(world: World) -> None:
    world.write("project/a.txt", "x")
    result = await world.run()
    assert world.published.report is None
    assert world.published.zip_names == ["a.txt"]
    assert has_warning(result, "作業完了.md")
    assert result.summary == ""


async def test_report_control_characters_are_removed(world: World) -> None:
    world.write("作業完了.md", "見出し\x1b[31m赤​\n本文\t続き\n")
    result = await world.run()
    assert world.published.report == "見出し[31m赤\n本文\t続き\n"
    assert "\x1b" not in result.summary


async def test_non_utf8_report_is_kept_with_warning(world: World) -> None:
    world.write("作業完了.md", "できました".encode("cp932"))
    result = await world.run()
    assert world.published.report is not None
    assert has_warning(result, "UTF-8")


async def test_long_report_is_cut_with_warning(world: World) -> None:
    world.write("作業完了.md", "あ" * 3000)
    result = await world.run()
    assert world.published.report is not None
    assert len(world.published.report) <= 2000
    assert world.published.report.endswith("…")
    assert has_warning(result, "省略")


# --- 認証情報 ---


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("notes.txt", f"key={FAKE_SK}\n"),
        ("id_ed25519", FAKE_PRIVATE_KEY),
        ("deploy.sh", f"TOKEN={FAKE_GITHUB}\n"),
        ("oauth.txt", f"refresh={FAKE_GOOGLE_REFRESH}\n"),
        (".credentials.json", "{}"),
        ("claude-oauth-token", "anything"),
        ("deep/dir/.credentials.json", "{}"),
    ],
)
async def test_file_with_secret_is_left_out(world: World, name: str, content: str) -> None:
    world.write("作業完了.md", "できました")
    world.write("project/ok.txt", "ok")
    world.write(f"project/{name}", content)

    result = await world.run()

    published = world.published
    assert published.zip_names == ["ok.txt"]
    assert published.manifest is not None
    assert [f["path"] for f in published.manifest["files"]] == ["ok.txt"]  # type: ignore[union-attr]
    assert published.report == "できました"
    assert "認証情報" in result.warnings[0]
    assert name.rsplit("/", 1)[-1] in result.warnings[0]


async def test_secret_split_across_read_chunks_is_found(world: World) -> None:
    body = b"x" * (col.READ_CHUNK - 3) + FAKE_SK.encode() + b"\n"
    world.config = CollectConfig(**{**COLLECT_CONFIG.__dict__, "max_total_bytes": 10_000_000})
    world.write("project/big.txt", body)
    world.write("project/ok.txt", "ok")
    await world.run()
    assert world.published.zip_names == ["ok.txt"]


async def test_report_with_secret_is_not_published_or_summarized(world: World) -> None:
    world.write("作業完了.md", f"鍵は {FAKE_SK} です")
    world.write("project/ok.txt", "ok")

    result = await world.run()

    assert world.published.report is None
    assert world.published.zip_names == ["ok.txt"]
    assert FAKE_SK not in result.summary
    assert result.summary == ""
    assert "認証情報" in result.warnings[0]
    assert "作業完了.md" in result.warnings[0]


# --- 外部URL -----------------------------------------------------------------------


async def test_external_urls_in_report_are_counted_not_copied(world: World) -> None:
    world.write("作業完了.md", "見て https://example.com/a と http://example.org/b\n")
    world.write("project/readme.md", "https://ignored.example.com")
    result = await world.run()
    url_warnings = [w for w in result.warnings if "外部のURL" in w]
    assert url_warnings == ["作業完了.md に外部のURLが 2 件あります"]


# --- warnings の並びと上限 -----------------------------------------------------------


async def test_important_warnings_come_first(world: World) -> None:
    world.write("作業完了.md", "https://example.com")
    os.symlink(world.tmp, world.outbox / "project" / "a-link")
    world.write("project/secret.txt", FAKE_SK)
    result = await world.run()
    assert "認証情報" in result.warnings[0]
    assert "外部のURL" in result.warnings[1]
    assert "a-link" in result.warnings[2]


async def test_drive_warnings_come_after_limits_and_before_the_rest(world: World) -> None:
    """保存の失敗や容量の警告は、上限の警告の次に置く。"""
    world.publish.warnings = ("Google Driveに保存できませんでした",)
    world.write("project/a.txt", "a")
    os.symlink("/etc/passwd", world.outbox / "a-link")
    result = await world.run()
    assert result.warnings[0] == "Google Driveに保存できませんでした"
    assert "a-link" in result.warnings[1]


async def test_warnings_are_capped_in_count_and_length(world: World) -> None:
    world.write("作業完了.md", "できました")
    for i in range(30):
        os.symlink(world.tmp, world.outbox / "project" / f"link{i:02d}-{'x' * 10}")
    world.config = CollectConfig(
        **{**COLLECT_CONFIG.__dict__, "max_warnings": 5, "max_warning_chars": 20}
    )
    result = await world.run()
    assert len(result.warnings) == 5
    assert result.warnings[-1] == "（ほか 26 件）"
    assert all(len(w) <= 20 for w in result.warnings)


# --- ai のプロセス ---------------------------------------------------------------------


async def test_waits_for_ai_processes_to_go(world: World) -> None:
    world.system.ai_processes = [True, True, False]
    world.write("project/a.txt", "x")
    await world.run()
    assert world.clock.slept == [10, 10]
    assert world.published.zip_names == ["a.txt"]


async def test_ai_processes_left_after_timeout_give_error_without_collecting(
    world: World,
) -> None:
    world.system.ai_processes = [True] * 100
    world.write("project/a.txt", "x")

    result = await world.run()

    assert (result.outcome, result.reason) == ("error", "ai_still_running")
    assert result.versions == VERSIONS
    assert world.publish.calls == []
    assert world.judged == []
    assert sum(world.clock.slept) >= 30


# --- 例外の処理 ---


async def test_unexpected_failure_gives_error_result_instead_of_raising(world: World) -> None:
    """復旧の処理から呼び出された場合も、例外を発生させず、エラーの結果を返す。"""
    world.write("project/a.txt", "x")
    world.publish.error = RuntimeError("drive down")

    result = await world.run()

    assert (result.outcome, result.reason) == ("error", "collect_failed")
    assert result.versions == VERSIONS
    assert list(world.staging_root.iterdir()) == []


async def test_judge_failure_gives_error_result(world: World) -> None:
    async def broken(record: TaskRecord, staging: Path) -> col.Verdict:
        raise ValueError("bad result.json")

    world.judge = broken  # type: ignore[method-assign]
    result = await world.run()
    assert (result.outcome, result.reason) == ("error", "collect_failed")


async def test_result_fits_on_the_board(world: World) -> None:
    world.write("作業完了.md", "長い要約" * 500)
    for i in range(15):
        os.symlink(world.tmp, world.outbox / "project" / f"{'長' * 30}{i}")
    result = await world.run()
    post = env.encode_result(result, summary_limit=500)
    assert env.parse(post.content).task_id == TASK_ID  # type: ignore[union-attr]

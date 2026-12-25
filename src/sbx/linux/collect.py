"""成果物の検査

1. AIのプロセスがすべて終了したことを確認する。制限時間内に終了しなければ、エラーとする
2. ``/srv/ai-outbox/<作業ID>/`` を ``supervisor`` 専用の一時領域にコピーする。シンボリックリンクと
   特殊ファイルは除外する。サイズ、ファイル数、ファイル名の上限を超えた場合は、報告だけを保存する
3. コピーした内容を検査する

   - 報告がUTF-8であることを確認し、制御文字を取り除き、上限の文字数に収める
   - 認証情報と思われる内容を含むファイルは保存せず、警告する。報告に含まれる場合は、
     報告も保存せず、要約にも使わない
   - 報告に含まれる外部URLの件数を警告する（URL自体は記載しない）
4. ``project.zip`` と ``manifest.json`` を作成する
5. Google Driveに保存する（:data:`Publish`）
6. 一時領域を削除する

結果の判定は :data:`Judge` が行い、記録と ``result`` の送信は呼び出し元が行う。

警告は、重要なもの（認証情報、外部URL、上限の超過）を先頭に置く。
検査中に例外が発生した場合も異常終了せず、エラーの ``result`` を返す。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

from sbx.common import envelope as env
from sbx.common import text
from sbx.linux.config import CollectConfig
from sbx.linux.ports import Clock, System
from sbx.linux.records import TaskRecord

log = logging.getLogger(__name__)

REPORT_NAME: Final = "作業完了.md"
PROJECT_DIR: Final = "project"
MANIFEST_VERSION: Final = 1
READ_CHUNK: Final = 1024 * 1024
_OVERLAP: Final = 256
_ZIP_TIME: Final = (1980, 1, 1, 0, 0, 0)

AI_STILL_RUNNING: Final = "ai_still_running"
COLLECT_FAILED: Final = "collect_failed"

#: 認証情報とみなすファイル名
SECRET_NAMES: Final = frozenset({".credentials.json", "claude-oauth-token"})
#: 認証情報とみなす内容
SECRET_PATTERNS: Final = (
    re.compile(rb"sk-ant-"),
    re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(rb"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
    re.compile(rb"(?<![A-Za-z0-9_])1//0[0-9A-Za-z_-]{20,}"),
)
_URL: Final = re.compile(r"https?://", re.IGNORECASE)

_DIR_FLAGS: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ_FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_WRITE_FLAGS: Final = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass(frozen=True)
class Verdict:
    """作業の結果"""

    outcome: str
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.outcome not in env.OUTCOMES:
            raise ValueError(f"unknown outcome: {self.outcome}")


@dataclass(frozen=True)
class Package:
    """Google Driveに保存する内容"""

    task_id: str
    #: 検査済みの報告（保存しない場合は ``None``）
    report: Path | None
    #: ``project.zip`` と ``manifest.json``（保存しない場合は空）
    artifacts: tuple[Path, ...]


@dataclass(frozen=True)
class PublishResult:
    """Google Driveに保存した結果"""

    #: 保存先。報告を保存できなかった場合は ``None``
    location: env.Location | None
    #: 保存の失敗や、残り容量の不足などの警告
    warnings: tuple[str, ...] = ()


#: 結果を判定する。``staging`` は、コピーした成果物のディレクトリ
Judge = Callable[[TaskRecord, Path], Awaitable[Verdict]]
#: Google Driveに保存する。成果物を先に、報告を最後に保存する。
#: 通信エラーの場合は例外を発生させず、警告として返す
Publish = Callable[[Package], Awaitable[PublishResult]]


class _LimitExceeded(Exception):
    def __init__(self, what: str) -> None:
        super().__init__(what)
        self.what = what


@dataclass
class _Warnings:
    """警告を種類ごとに集める。重要なものを先頭に置く。"""

    secret: list[str] = field(default_factory=list)
    url: list[str] = field(default_factory=list)
    limit: list[str] = field(default_factory=list)
    drive: list[str] = field(default_factory=list)
    other: list[str] = field(default_factory=list)

    def arrange(self, config: CollectConfig) -> tuple[str, ...]:
        """重要なものを先頭に置き、1件の文字数と件数を上限に収める。"""
        items = [
            text.truncate(text.sanitize(w), config.max_warning_chars)
            for w in [*self.secret, *self.url, *self.limit, *self.drive, *self.other]
        ]
        if len(items) > config.max_warnings:
            keep = config.max_warnings - 1
            items = [*items[:keep], f"（ほか {len(items) - keep} 件）"]
        return tuple(items)


# --- コピー ---


class _Copier:
    """成果物を一時領域にコピーする。シンボリックリンクと特殊ファイルは除外する。"""

    def __init__(self, config: CollectConfig, warnings: _Warnings) -> None:
        self.config = config
        self.warnings = warnings
        self.files = 0
        self.bytes = 0

    def copy_dir(self, src_fd: int, dst: Path, rel: str) -> None:
        try:
            names = sorted(os.listdir(src_fd))
            infos = [(n, os.stat(n, dir_fd=src_fd, follow_symlinks=False)) for n in names]
        except OSError:
            self.warnings.other.append(f"読み込めないディレクトリがありました：{rel or '.'}")
            return
        subdirs: list[str] = []
        for name, info in infos:
            path = f"{rel}/{name}" if rel else name
            if len(name) > self.config.max_filename_length:
                raise _LimitExceeded("ファイル名の文字数")
            if stat.S_ISLNK(info.st_mode):
                self.warnings.other.append(f"シンボリックリンクを除外しました：{path}")
            elif stat.S_ISDIR(info.st_mode):
                subdirs.append(name)
            elif stat.S_ISREG(info.st_mode):
                self._copy_file(src_fd, name, dst / name, path)
            else:
                self.warnings.other.append(f"特殊なファイルを除外しました：{path}")
        for name in subdirs:
            path = f"{rel}/{name}" if rel else name
            try:
                sub_fd = os.open(name, _DIR_FLAGS, dir_fd=src_fd)
            except OSError:
                self.warnings.other.append(f"読み込めないディレクトリがありました：{path}")
                continue
            try:
                (dst / name).mkdir(mode=0o700)
                self.copy_dir(sub_fd, dst / name, path)
            finally:
                os.close(sub_fd)

    def _copy_file(self, src_fd: int, name: str, dst: Path, path: str) -> None:
        try:
            fd = os.open(name, _READ_FLAGS, dir_fd=src_fd)
        except OSError:
            self.warnings.other.append(f"読み込めないファイルがありました：{path}")
            return
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                self.warnings.other.append(f"特殊なファイルを除外しました：{path}")
                return
            if self.files + 1 > self.config.max_files:
                raise _LimitExceeded("ファイル数")
            if self.bytes + info.st_size > self.config.max_total_bytes:
                raise _LimitExceeded("合計サイズ")
            out_fd = os.open(dst, _WRITE_FLAGS, 0o600)
            copied = 0
            try:
                with os.fdopen(out_fd, "wb") as target:
                    while chunk := source.read(READ_CHUNK):
                        copied += len(chunk)
                        if self.bytes + copied > self.config.max_total_bytes:
                            raise _LimitExceeded("合計サイズ")
                        target.write(chunk)
            except OSError:
                dst.unlink(missing_ok=True)
                self.warnings.other.append(f"読み込めないファイルがありました：{path}")
                return
        self.files += 1
        self.bytes += copied


# --- 検査 ---


def has_secret(path: Path) -> bool:
    """ファイル名または内容が、認証情報と思われるかを判定する。読み込みの境界をまたぐ場合も検出する。"""
    if path.name in SECRET_NAMES:
        return True
    tail = b""
    with path.open("rb") as handle:
        while chunk := handle.read(READ_CHUNK):
            window = tail + chunk
            if any(p.search(window) for p in SECRET_PATTERNS):
                return True
            tail = window[-_OVERLAP:]
    return False


def _files(root: Path) -> list[Path]:
    """``root`` 以下の通常のファイルを、パスの順に返す。コピー済みなのでリンクは含まれない。"""
    out = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            if stat.S_ISREG(path.lstat().st_mode):
                out.append(path)
    return sorted(out, key=lambda p: p.relative_to(root).as_posix())


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(READ_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _write_private(path: Path, body: bytes) -> None:
    fd = os.open(path, _WRITE_FLAGS, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(body)


def _remove(path: Path) -> None:
    """``path`` を削除する。シンボリックリンクの場合は、リンク自体を削除する。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


# --- 本体 ---


class Collector:
    """成果物を検査し、``result`` を作成する（:data:`sbx.linux.recovery.Collect`）。"""

    def __init__(
        self,
        *,
        outbox_root: Path,
        staging_root: Path,
        inbox: Path,
        config: CollectConfig,
        system: System,
        clock: Clock,
        poll_interval: timedelta,
        judge: Judge,
        publish: Publish,
    ) -> None:
        self.outbox_root = outbox_root
        self.staging_root = staging_root
        self.inbox = inbox
        self.config = config
        self.system = system
        self.clock = clock
        self.poll_interval = poll_interval
        self.judge = judge
        self.publish = publish

    async def __call__(self, record: TaskRecord) -> env.Result:
        versions = record.ack.versions
        if not await self._ai_gone():
            log.error("ai processes are still running: not collecting %s", record.task_id)
            return env.Result(
                task_id=record.task_id,
                outcome="error",
                reason=AI_STILL_RUNNING,
                versions=versions,
                warnings=("AIのプロセスが終了しなかったため、成果物を処理しませんでした",),
            )
        work = self.staging_root / record.task_id
        try:
            return await self._collect(record, work)
        except Exception:
            # 復旧時に異常終了すると、起動のたびに同じ問題が発生するため、例外をここで処理する
            log.exception("collecting %s failed", record.task_id)
            return env.Result(
                task_id=record.task_id,
                outcome="error",
                reason=COLLECT_FAILED,
                versions=versions,
                warnings=("成果物の処理中にエラーが発生しました",),
            )
        finally:
            with contextlib.suppress(OSError):
                _remove(work)

    async def _ai_gone(self) -> bool:
        waited = timedelta(0)
        while self.system.has_ai_processes():
            if waited >= self.config.ai_exit_timeout:
                return False
            await self.clock.sleep(self.poll_interval.total_seconds())
            waited += self.poll_interval
        return True

    async def _collect(self, record: TaskRecord, work: Path) -> env.Result:
        warnings = _Warnings()
        _remove(work)
        work.mkdir(mode=0o700)
        staged = work / "outbox"
        staged.mkdir(mode=0o700)
        package_dir = work / "package"
        package_dir.mkdir(mode=0o700)

        # 2. コピー
        copied, limit = self._stage(record.task_id, staged, warnings)
        if limit is not None:
            warnings.limit.append(f"上限（{limit}）を超えたため、成果物を保存しませんでした")

        # 3. 検査
        secrets = self._find_secrets(staged) if copied else set()
        for path in sorted(secrets):
            warnings.secret.append(
                f"認証情報と思われる内容が含まれるため、保存しませんでした：{path}"
            )
        report, summary = self._report(staged, package_dir, REPORT_NAME in secrets, warnings)

        verdict = await self.judge(record, staged)

        # 4. project.zip と manifest.json の作成
        artifacts: tuple[Path, ...] = ()
        if copied and limit is None and (staged / PROJECT_DIR).is_dir():
            artifacts = self._package(record, verdict, staged, package_dir, secrets)

        location = None
        if report is not None or artifacts:
            published = await self.publish(
                Package(task_id=record.task_id, report=report, artifacts=artifacts)
            )
            location = published.location
            warnings.drive.extend(published.warnings)

        return env.Result(
            task_id=record.task_id,
            outcome=verdict.outcome,
            reason=verdict.reason,
            summary=summary,
            warnings=warnings.arrange(self.config),
            versions=record.ack.versions,
            location=location,
        )

    def _stage(self, task_id: str, staged: Path, warnings: _Warnings) -> tuple[bool, str | None]:
        """成果物をコピーする。コピーできたかどうかと、超過した上限を返す。"""
        try:
            src_fd = os.open(self.outbox_root / task_id, _DIR_FLAGS)
        except FileNotFoundError:
            warnings.other.append("成果物のディレクトリがありません")
            return False, None
        except OSError:
            warnings.other.append("成果物の保存場所がディレクトリではないため、処理しませんでした")
            return False, None
        try:
            _Copier(self.config, warnings).copy_dir(src_fd, staged, "")
        except _LimitExceeded as exc:
            return True, exc.what
        finally:
            os.close(src_fd)
        return True, None

    def _find_secrets(self, staged: Path) -> set[str]:
        """保存する対象（報告と ``project/`` 以下）から、認証情報を含むファイルを探す。"""
        found: set[str] = set()
        candidates = _files(staged / PROJECT_DIR) if (staged / PROJECT_DIR).is_dir() else []
        report = staged / REPORT_NAME
        if report.is_file() and not report.is_symlink():
            candidates.append(report)
        for path in candidates:
            if has_secret(path):
                found.add(path.relative_to(staged).as_posix())
        return found

    def _report(
        self, staged: Path, package_dir: Path, secret: bool, warnings: _Warnings
    ) -> tuple[Path | None, str]:
        """報告を整形する。保存するファイルと、要約の元になる文章を返す。"""
        source = staged / REPORT_NAME
        if not source.is_file() or source.is_symlink():
            warnings.other.append(f"{REPORT_NAME} がありません")
            return None, ""
        raw = source.read_bytes()
        try:
            body = raw.decode("utf-8")
        except UnicodeDecodeError:
            body = raw.decode("utf-8", errors="replace")
            warnings.other.append(
                f"{REPORT_NAME} がUTF-8ではないため、読み込めない文字を置き換えました"
            )
        body = text.sanitize(body)
        limit = self.config.max_report_chars
        if text.utf16_len(body) > limit:
            body = text.truncate(body, limit)
            warnings.other.append(f"{REPORT_NAME} が長いため、{limit} 文字で省略しました")
        if secret:
            return None, ""
        urls = len(_URL.findall(body))
        if urls:
            warnings.url.append(f"{REPORT_NAME} に外部のURLが {urls} 件あります")
        path = package_dir / "report.md"
        _write_private(path, body.encode("utf-8"))
        return path, body

    def _model(self, task_id: str) -> str | None:
        """``task.json`` からモデルを読み込む（別の作業のものなら ``None``）。"""
        try:
            fd = os.open(self.inbox / "task.json", _READ_FLAGS)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            try:
                data = json.loads(handle.read(64 * 1024))
            except (ValueError, UnicodeDecodeError):
                return None
        if not isinstance(data, dict) or data.get("task_id") != task_id:
            return None
        model = data.get("model")
        return model if isinstance(model, str) else None

    def _package(
        self,
        record: TaskRecord,
        verdict: Verdict,
        staged: Path,
        package_dir: Path,
        secrets: set[str],
    ) -> tuple[Path, ...]:
        project = staged / PROJECT_DIR
        entries: list[dict[str, Any]] = []
        archive_path = package_dir / "project.zip"
        fd = os.open(archive_path, _WRITE_FLAGS, 0o600)
        with (
            os.fdopen(fd, "wb") as handle,
            zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED) as archive,
        ):
            for path in _files(project):
                if path.relative_to(staged).as_posix() in secrets:
                    continue
                name = path.relative_to(project).as_posix()
                info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                with path.open("rb") as source, archive.open(info, "w") as target:
                    shutil.copyfileobj(source, target, READ_CHUNK)
                entries.append({"path": name, "size": path.stat().st_size, "sha256": _sha256(path)})
        versions = record.ack.versions
        manifest = {
            "v": MANIFEST_VERSION,
            "task_id": record.task_id,
            "model": self._model(record.task_id),
            "outcome": verdict.outcome,
            "reason": verdict.reason,
            "versions": (
                {"instruction": versions.instruction, "spec": versions.spec} if versions else None
            ),
            "files": entries,
            "total_bytes": sum(e["size"] for e in entries),
        }
        manifest_path = package_dir / "manifest.json"
        _write_private(
            manifest_path,
            json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        )
        return archive_path, manifest_path

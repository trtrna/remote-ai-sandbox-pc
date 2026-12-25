"""AIの作業を実行する。

1. 指示と仕様をGoogle Driveから読み込み、版を記録する。内容は解釈しない。
   読み込めない場合や、許可されていないフォルダーにある場合は拒否する
2. ``/srv/ai-inbox/`` を空にして、``task.json``、指示、仕様を配置する
3. ``ack`` の内容とともに ``accepted`` として記録し、``ack`` を送る
4. ``running`` として記録し、``ai-task.service`` を起動する
5. 終了を待ち、成果物を検査して ``result`` を作成する。``done`` として記録してから送る

途中で異常終了した場合は、次の起動時に :mod:`sbx.linux.recovery` が復旧する。

- 記録する前：記録がないため、同じ作業IDで再送されればやり直せる
- ``accepted``：作業を実行せず、エラーとして報告する
- ``running``：成果物を検査して報告する
- ``done`` で未送信：保存済みの ``result`` を送る
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
from datetime import timedelta
from pathlib import Path
from typing import Final

from sbx.common import envelope as env
from sbx.common import gates, text
from sbx.linux.ports import Board, BoardError, Clock, Drive, DriveError, ServiceStartError, System
from sbx.linux.records import RecordStore, TaskRecord
from sbx.linux.recovery import Collect, RecoveryError

log = logging.getLogger(__name__)

TASK_JSON: Final = "task.json"
INSTRUCTION_NAME: Final = "命令書.md"
SPEC_NAME: Final = "仕様書.md"
TASK_JSON_VERSION: Final = 1
_FILE_MODE: Final = 0o640


class InboxError(RuntimeError):
    """``/srv/ai-inbox`` に配置できなかった。"""


# --- inbox ---------------------------------------------------------------------


def _open_inbox(directory: Path) -> int:
    """``inbox`` を、シンボリックリンクをたどらずに開く。ディレクトリでなければエラーとする。"""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise InboxError(f"cannot open inbox: {exc.strerror}") from exc
    return fd


def _empty(dir_fd: int) -> None:
    """``inbox`` の中を空にする。シンボリックリンクはたどらず、リンク自体を削除する。"""
    for name in os.listdir(dir_fd):
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            # Linuxの rmtree はファイル記述子を使うため、シンボリックリンクをたどらない
            shutil.rmtree(name, dir_fd=dir_fd)
        else:
            os.unlink(name, dir_fd=dir_fd)


def _write(dir_fd: int, name: str, body: bytes, group: int) -> None:
    fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        _FILE_MODE,
        dir_fd=dir_fd,
    )
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(handle.fileno(), _FILE_MODE)  # umask の影響を受けないようにする
        if os.fstat(handle.fileno()).st_gid != group:
            # ai が読めるように、inbox と同じグループにする
            os.fchown(handle.fileno(), -1, group)
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())


def task_json(task: env.Task) -> bytes:
    data = {"v": TASK_JSON_VERSION, "task_id": task.task_id, "model": task.model}
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def prepare_inbox(directory: Path, task: env.Task, *, instruction: bytes, spec: bytes) -> None:
    """``inbox`` を空にして、``task.json``、指示、仕様を配置する（権限は0640）。"""
    dir_fd = _open_inbox(directory)
    try:
        group = os.fstat(dir_fd).st_gid
        _empty(dir_fd)
        _write(dir_fd, TASK_JSON, task_json(task), group)
        _write(dir_fd, INSTRUCTION_NAME, instruction, group)
        _write(dir_fd, SPEC_NAME, spec, group)
        os.fsync(dir_fd)
    except OSError as exc:
        raise InboxError(f"cannot prepare inbox: {exc.strerror}") from exc
    finally:
        os.close(dir_fd)


# --- 結果の送信 ---


async def post_result(board: Board, store: RecordStore, record: TaskRecord) -> bool:
    """``done`` の記録にある ``result`` を投稿し、成功したら送信済みとして記録する。

    投稿できない場合は記録を変更せずに偽を返す（次の起動時に再送する）。
    """
    if not record.needs_result_post or record.result_post is None:
        raise ValueError("no result waiting to be posted")
    try:
        await board.post(text.Post(record.result_post))
    except BoardError:
        log.warning("could not post result of %s", record.task_id)
        return False
    store.save(record.mark_result_posted())
    return True


# --- 作業の流れ ---


class AiTaskRunner:
    """AIの作業を実行する（:data:`sbx.linux.supervisor.TaskHandler`）。"""

    def __init__(
        self,
        *,
        store: RecordStore,
        board: Board,
        drive: Drive,
        system: System,
        clock: Clock,
        inbox: Path,
        collect: Collect,
        summary_limit: int,
        poll_interval: timedelta,
        gate_config: gates.GateConfig,
    ) -> None:
        self.store = store
        self.board = board
        self.drive = drive
        self.system = system
        self.clock = clock
        self.inbox = inbox
        self.collect = collect
        self.summary_limit = summary_limit
        self.poll_interval = poll_interval
        self.gate_config = gate_config

    async def __call__(self, task: env.Task) -> None:
        if task.action != env.AI_TASK:
            raise ValueError("not an ai_task")
        assert task.instruction_id is not None and task.spec_id is not None  # noqa: S101

        # 1. Google Driveから読み込む
        try:
            instruction = await self.drive.read(task.instruction_id)
            spec = await self.drive.read(task.spec_id)
            if not instruction.version or not spec.version:
                raise DriveError("version is missing")
        except DriveError as exc:
            log.warning("could not read %s from Drive: %s", task.task_id, exc)
            await self._reject(gates.drive_error(task))
            return

        # 許可したフォルダーの直下にあるかを確認する（拒否する場合は、応答する前に記録する）
        not_allowed = gates.check_folders(
            task,
            self.gate_config,
            instruction_parents=instruction.parents,
            spec_parents=spec.parents,
        )
        if not_allowed is not None:
            log.info("rejected %s: %s", task.task_id, not_allowed.ack.reason)
            self.store.save(TaskRecord.rejected(task, not_allowed.ack))
            await self.board.post(env.encode(not_allowed.ack))
            return

        # 2. inbox
        try:
            prepare_inbox(self.inbox, task, instruction=instruction.content, spec=spec.content)
        except InboxError as exc:
            log.error("could not prepare inbox for %s: %s", task.task_id, exc)
            await self._reject(gates.inbox_error(task))
            return

        # 3. 記録してから ack を送る
        versions = env.Versions(instruction=instruction.version, spec=spec.version)
        ack = env.Ack(task_id=task.task_id, status="accepted", versions=versions)
        record = TaskRecord.accepted(task, ack)
        self.store.save(record)
        await self.board.post(env.encode(ack))

        # 4. running として記録し、サービスを起動する
        running = record.to_running(self.clock.now())
        self.store.save(running)
        try:
            await self.system.start_ai_task()
        except ServiceStartError as exc:
            # AIは起動していない。成果物がないため、エラーとして報告される
            log.error("could not start ai-task.service for %s: %s", task.task_id, exc)

        # 5. 終了を待つ
        seconds = self.poll_interval.total_seconds()
        while self.system.is_ai_task_active():
            await self.clock.sleep(seconds)

        result = await self.collect(running)
        if result.task_id != running.task_id:
            raise RecoveryError("collected result is for another task")
        done = running.to_done(result, summary_limit=self.summary_limit)
        self.store.save(done)
        await post_result(self.board, self.store, done)

    async def _reject(self, reply: gates.Reply) -> None:
        # 一時的な拒否は記録しない（同じ作業IDで再送できるようにするため）
        await self.board.post(env.encode(reply.ack))

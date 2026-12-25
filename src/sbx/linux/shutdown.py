"""電源オフの指示を実行する。

1. ``done`` として記録し、``ack`` を送る
2. 実行中の作業があれば、途中経過（``progress.md`` の先頭）を要約として ``stopped`` の
   ``result`` を作成し、``done`` として記録してから送る。作りかけの成果物は保存しない
3. 電源を切る

記録を ``running`` のまま残すと、次の起動時に復旧の対象となり、結果が重複する。
それを防ぐため、電源を切る前に ``done`` とする。

実行中の処理は、:class:`sbx.linux.supervisor.Supervisor` が中止してから呼び出す。
``ai-task.service`` を停止する権限はないため、AIは電源オフによって終了する。

利用者の指示なので、画面にログインしている人がいても電源を切る。投稿に失敗した場合も
電源を切り、送れなかった ``result`` は次の起動時に再送する。
"""

from __future__ import annotations

import codecs
import logging
import os
import stat
from pathlib import Path
from typing import Final

from sbx.common import envelope as env
from sbx.linux.ai_task import post_result
from sbx.linux.ports import Board, BoardError, System
from sbx.linux.records import RecordError, RecordStore, TaskRecord

log = logging.getLogger(__name__)

PROGRESS_NAME: Final = "progress.md"
NO_PROGRESS: Final = "途中経過は記録されていません"
UNREADABLE_PROGRESS: Final = "途中経過を読み込めませんでした"
#: UTF-8の1文字は最大4バイト
_BYTES_PER_CHAR: Final = 4

_DIR_FLAGS: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ_FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class _Unreadable(Exception):
    pass


def read_progress_head(outbox: Path, limit: int) -> str | None:
    """``progress.md`` の先頭を ``limit`` 文字まで読み込む。なければ ``None`` を返す。

    シンボリックリンクはたどらない。読み込めない場合は :class:`_Unreadable` とする。
    不正な文字は置き換え、途中で切れた末尾の文字は取り除く。
    """
    try:
        dir_fd = os.open(outbox, _DIR_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _Unreadable(str(exc)) from exc
    try:
        try:
            fd = os.open(PROGRESS_NAME, _READ_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _Unreadable(str(exc)) from exc
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise _Unreadable("not a regular file")
        with os.fdopen(fd, "rb") as handle:
            try:
                body = handle.read(limit * _BYTES_PER_CHAR)
            except OSError as exc:
                raise _Unreadable(str(exc)) from exc
    finally:
        os.close(dir_fd)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    return decoder.decode(body, final=False)[:limit]


class ShutdownRunner:
    """電源オフの指示を実行する（:data:`sbx.linux.supervisor.TaskHandler`）。"""

    def __init__(
        self,
        *,
        store: RecordStore,
        board: Board,
        system: System,
        outbox_root: Path,
        summary_limit: int,
    ) -> None:
        self.store = store
        self.board = board
        self.system = system
        self.outbox_root = outbox_root
        self.summary_limit = summary_limit

    async def __call__(self, task: env.Task) -> None:
        if task.action != env.SHUTDOWN:
            raise ValueError("not a shutdown")
        try:
            await self._report(task)
        finally:
            # 途中で失敗しても、必ず電源を切る
            await self.system.power_off()

    async def _report(self, task: env.Task) -> None:
        # 1. 記録してから ack を送る
        ack = env.Ack(task_id=task.task_id, status="accepted")
        self.store.save(TaskRecord.done_without_result(task, ack))
        try:
            await self.board.post(env.encode(ack))
        except BoardError:
            log.warning("could not post ack of shutdown %s", task.task_id)

        # 2. 実行中の作業を stopped として記録し、result を送る
        for record in self._records():
            if record.state in ("accepted", "running"):
                record = record.to_done(self._stopped(record), summary_limit=self.summary_limit)
                self.store.save(record)
            if record.needs_result_post:
                await post_result(self.board, self.store, record)

    def _records(self) -> list[TaskRecord]:
        """読み込める記録を返す。壊れた記録は、次の起動時の復旧に任せる。"""
        out = []
        for task_id in self.store.task_ids():
            try:
                record = self.store.load(task_id)
            except RecordError:
                log.warning("record of %s is broken: left for the next boot", task_id)
                continue
            if record is not None:
                out.append(record)
        return out

    def _stopped(self, record: TaskRecord) -> env.Result:
        warnings: tuple[str, ...] = ()
        try:
            head = read_progress_head(self.outbox_root / record.task_id, self.summary_limit)
        except _Unreadable as exc:
            log.warning("could not read progress of %s: %s", record.task_id, exc)
            head, warnings = "", (UNREADABLE_PROGRESS,)
        if head is None:
            head, warnings = "", (NO_PROGRESS,)
        log.info("stopping %s", record.task_id)
        return env.Result(
            task_id=record.task_id,
            outcome="stopped",
            summary=head,
            warnings=warnings,
            versions=record.ack.versions,
        )

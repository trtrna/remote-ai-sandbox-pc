"""``frontend`` からの要求の受け付け（``/run/sbx/dispatch.sock``、0660）

利用者の権限と確認ボタン（:mod:`sbx.pi.access`）を確認してから、
:class:`~sbx.pi.dispatch.Dispatcher` に渡す。``frontend`` が作業の状態を変更する方法は、
このソケットだけとする。

通知はデータベースの履歴から作成する。``frontend`` が接続していない間の通知も、
再接続したときに送ることができる。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import stat
from pathlib import Path
from typing import Final

from sbx.common import envelope as env
from sbx.pi import protocol as pr
from sbx.pi.access import Access, Allow, Confirmed, Ignore, Invalid, NeedsConfirm, Refuse
from sbx.pi.config import DispatchConfig
from sbx.pi.dispatch import Dispatcher, DispatchError
from sbx.pi.people import Person
from sbx.pi.ports import Clock, Notice, Waker
from sbx.pi.state import Actor, NewTask, StateError, StateStore, TaskRow

log = logging.getLogger(__name__)

#: 履歴から1回に読み込む通知の件数
_NOTICE_BATCH: Final = 100
_ACTIVE: Final = ("queued", "posted", "accepted", "awaiting_boot")
_CONFIRMED_ACTIONS: Final = {"windows": env.BOOT_WINDOWS, "shutdown": env.SHUTDOWN}
#: ``/task`` で指定したファイルの保存先を表す値
_SOURCE: Final = "gdrive"


class HistoryNotifier:
    """:class:`~sbx.pi.dispatch.Dispatcher` に渡す通知の処理

    終了と取り消しは履歴に残るため、ここでは何もしない。:class:`DispatchServer` が
    履歴から読み込んで ``frontend`` に送る。
    """

    async def notify(self, notice: Notice) -> None:
        log.debug("notice for %s is in the history", notice.task_id)


def task_line(row: TaskRow) -> pr.TaskLine:
    return pr.TaskLine(
        task_id=row.task_id,
        action=row.action,
        state=row.state,
        outcome=row.outcome,
        cancel_reason=row.cancel_reason,
    )


def notice(seq: int, row: TaskRow) -> pr.Notice:
    location = row.location
    return pr.Notice(
        seq=seq,
        task=task_line(row),
        result_reason=row.result_reason,
        summary=row.summary,
        warnings=row.warnings,
        location_report=None if location is None else location.report,
        location_artifacts=None if location is None else location.artifacts,
    )


class DispatchServer:
    def __init__(
        self,
        *,
        config: DispatchConfig,
        dispatcher: Dispatcher,
        access: Access,
        store: StateStore,
        clock: Clock,
        waker: Waker,
    ) -> None:
        self.config = config
        self.dispatcher = dispatcher
        self.access = access
        self.store = store
        self.clock = clock
        self.waker = waker
        self._listeners: set[asyncio.Event] = set()
        store.on_event = self._changed

    def _changed(self) -> None:
        for listener in self._listeners:
            listener.set()

    # --- 要求の処理 ---

    async def handle(self, request: pr.Command | pr.Press | pr.StatusQuery) -> pr.Reply:
        try:
            match request:
                case pr.StatusQuery():
                    return pr.Reply("ok", status=self.status())
                case pr.Command():
                    return await self._command(request)
                case pr.Press():
                    return await self._press(request)
        except StateError:
            log.exception("could not change the state")
            return pr.Reply("error", reason="state_error")
        raise TypeError(f"unsupported request: {type(request).__name__}")

    async def _command(self, command: pr.Command) -> pr.Reply:
        decision = self.access.authorize(
            command.service,  # type: ignore[arg-type]
            command.user_id,
            command.operation,
            now=self.clock.now(),
        )
        match decision:
            case Ignore():
                log.info("ignored %s from someone not in the people table", command.operation)
                return pr.Reply("ignore")
            case Refuse():
                log.info("refused %s for %s", command.operation, decision.person.id)
                return pr.Reply("refused", operation=command.operation)
            case NeedsConfirm():
                return pr.Reply(
                    "needs_confirm",
                    operation=command.operation,
                    token=decision.token,
                    expires=env.format_expires(decision.expires),
                )
            case Allow():
                return await self._allowed(decision.person, command)
        raise TypeError(f"unexpected decision: {decision!r}")

    async def _allowed(self, person: Person, command: pr.Command) -> pr.Reply:
        operation = command.operation
        if operation == "status":
            return pr.Reply("ok", operation=operation, status=self.status())
        if operation == "task":
            limit = self.config.limits.max_reference_chars
            if any(len(value) > limit for value in command.args.values()):
                return pr.Reply("invalid", operation=operation, reason="too_long")
            row = await self.dispatcher.enqueue(
                NewTask.ai_task(
                    requested_by=person.id,
                    source=_SOURCE,
                    instruction_id=command.args["instruction"],
                    spec_id=command.args["spec"],
                    model=command.args["model"],
                )
            )
            return pr.Reply("ok", operation=operation, task_id=row.task_id)
        if operation == "start":
            try:
                await self.waker.wake()
            except Exception:
                log.exception("could not wake the PC")
                return pr.Reply("error", operation=operation, reason="wake_failed")
            return pr.Reply("ok", operation=operation)
        if operation == "cancel":
            return self._cancel(person, command.args["task_id"])
        raise ValueError(f"{operation} needs a confirmation")

    def _cancel(self, person: Person, task_id: str) -> pr.Reply:
        """開始前の作業を取り消す（実行中の作業は中止しない）。"""
        row = self.store.get(task_id) if env.is_valid_task_id(task_id) else None
        if row is None:
            return pr.Reply("invalid", operation="cancel", reason="unknown_task")
        if row.state != "queued":
            return pr.Reply("invalid", operation="cancel", task_id=task_id, reason="not_queued")
        self.store.transition(
            task_id, "cancelled", Actor.person(person.id), now=self.clock.now(), reason="user"
        )
        log.info("%s cancelled %s", person.id, task_id)
        return pr.Reply("ok", operation="cancel", task_id=task_id)

    async def _press(self, press: pr.Press) -> pr.Reply:
        decision = self.access.confirm(
            press.service,  # type: ignore[arg-type]
            press.user_id,
            press.token,
            now=self.clock.now(),
        )
        match decision:
            case Ignore():
                return pr.Reply("ignore")
            case Invalid():
                return pr.Reply("invalid", reason=decision.reason)
            case Confirmed():
                return await self._confirmed(decision)
        raise TypeError(f"unexpected decision: {decision!r}")

    async def _confirmed(self, confirmed: Confirmed) -> pr.Reply:
        operation = confirmed.operation
        task = NewTask.confirmed(
            _CONFIRMED_ACTIONS[operation],
            requested_by=confirmed.person.id,
            confirmed_by=confirmed.person.id,
            confirmed_at=confirmed.at,
        )
        try:
            row = await self.dispatcher.enqueue(task)
        except DispatchError:
            log.warning("could not take %s now", operation)
            return pr.Reply("error", operation=operation, reason="not_ready")
        if operation == "windows":
            # PCが起動していない場合に備えて、起動の信号も送る
            try:
                await self.waker.wake()
            except Exception:
                log.exception("could not wake the PC for %s", row.task_id)
                return pr.Reply(
                    "ok", operation=operation, task_id=row.task_id, reason="wake_failed"
                )
        return pr.Reply("ok", operation=operation, task_id=row.task_id)

    def status(self) -> pr.Status:
        return pr.Status(
            active=tuple(task_line(r) for r in self.store.tasks(_ACTIVE)),
            recent=tuple(
                task_line(r) for r in self.store.recent_finished(self.config.status_recent)
            ),
        )

    # --- 通知 ---

    async def stream(
        self, after: int | None, writer: asyncio.StreamWriter, closed: asyncio.Future[None]
    ) -> None:
        """接続が閉じられるまで、通知と状態の変化を送り続ける。"""
        listener = asyncio.Event()
        self._listeners.add(listener)
        cursor = self.store.last_event_id() if after is None else after
        seen = self.store.last_event_id()
        try:
            while True:
                listener.clear()
                while batch := self.store.finished_since(cursor, limit=_NOTICE_BATCH):
                    for seq, row in batch:
                        writer.write(pr.encode(notice(seq, row).to_dict()))
                        cursor = seq
                latest = self.store.last_event_id()
                if latest != seen:
                    writer.write(pr.encode(pr.Changed().to_dict()))
                    seen = latest
                await writer.drain()
                waiting = asyncio.ensure_future(listener.wait())
                try:
                    await asyncio.wait({waiting, closed}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    waiting.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await waiting
                if closed.done():
                    return
        finally:
            self._listeners.discard(listener)

    # --- ソケット ---

    async def serve(self, path: Path) -> asyncio.Server:
        """``path`` で接続を待つ。以前のソケットは削除する。ソケット以外があればエラーとする。"""
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(info.st_mode):
                raise StateError(f"{path} exists and is not a socket")
            path.unlink()
        server = await asyncio.start_unix_server(
            self._connection, path=os.fspath(path), limit=pr.MAX_LINE_BYTES
        )
        os.chmod(path, 0o660)
        return server

    async def _connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                message = await pr.read(reader)
                if message is None:
                    return
                request = pr.parse_request(message)
            except pr.ProtocolError as exc:
                log.warning("refused a broken request: %s", exc)
                writer.write(pr.encode(pr.Reply("error", reason="bad_request").to_dict()))
                await writer.drain()
                return
            if isinstance(request, pr.Subscribe):
                closed = asyncio.ensure_future(_wait_closed(reader))
                try:
                    await self.stream(request.after, writer, closed)
                finally:
                    closed.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await closed
                return
            reply = await self.handle(request)
            writer.write(pr.encode(reply.to_dict()))
            await writer.drain()
        except (ConnectionError, OSError):
            log.info("frontend went away")
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()


async def _wait_closed(reader: asyncio.StreamReader) -> None:
    """接続が閉じられるまで待つ（``subscribe`` の後に届いた内容は使わない）。"""
    while await reader.read(4096):
        pass

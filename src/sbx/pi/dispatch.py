"""作業の順番の管理と、PCへの指示

- ``hello`` を受け取ると、応答を待っている作業があれば、同じ作業IDで再送する。
  なければ次の作業を送る
- ``result`` を受け取ると、次の作業を送る。作業がなければ ``idle`` を送る
- 作業の優先順位は、Windowsでの起動が最優先で、AIの作業は予約した順とする
- Windowsでの起動が指示されると、開始前のAIの作業を取り消す
- 電源オフの指示は、作業中でもすぐに送る。期限内に応答がなければ取り消し、再送しない
- 一時的な理由（``transient``）で拒否された作業は、次の ``result`` か ``hello`` の後に再送する。
  設定した回数拒否されたら取り消す
- 再送しても実行できない理由（``permanent``）で拒否された作業は、すぐに取り消す
- AIの利用上限に達した場合は、予約済みの作業を取り消す
- 同じ作業の ``result`` は、最初の1回だけ処理する
- ``supervisor`` のBot以外の投稿は処理しない
- 時刻が同期するまで指示を送らない

受信した投稿は、確認する前にそのまま履歴に保存する。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime

from sbx.common import envelope as env
from sbx.pi.config import DispatchConfig
from sbx.pi.ports import Board, BoardError, Clock, IncomingPost, Notice, Notifier
from sbx.pi.state import Actor, NewTask, StateStore, TaskRow, TransitionError

log = logging.getLogger(__name__)

_ACCEPTED_STATE = {
    env.AI_TASK: "accepted",
    env.BOOT_WINDOWS: "awaiting_boot",
    env.SHUTDOWN: "done",
}


class DispatchError(RuntimeError):
    """現在は指示を受け付けられない。"""


class Dispatcher:
    def __init__(
        self,
        *,
        config: DispatchConfig,
        store: StateStore,
        board: Board,
        clock: Clock,
        notifier: Notifier,
    ) -> None:
        self.config = config
        self.store = store
        self.board = board
        self.clock = clock
        self.notifier = notifier
        #: 最後に受け取った ``hello`` の ``boot_id``（``idle`` に含める）
        self._boot_id: str | None = None

    # --- 全体 ---

    async def run(self) -> None:
        """時刻の同期を待ってから、投稿の受信と、期限の定期的な確認を行う。"""
        await self.clock.wait_synced()
        log.info("clock is synced: dispatching")
        reading: asyncio.Future[IncomingPost] | None = None
        try:
            while True:
                if reading is None:
                    reading = asyncio.ensure_future(self.board.next_post())
                timer = asyncio.ensure_future(
                    self.clock.sleep(self.config.queue.check_interval.total_seconds())
                )
                try:
                    done, _ = await asyncio.wait(
                        {reading, timer}, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    await _cancel(timer)
                if reading in done:
                    incoming = reading.result()
                    reading = None
                    await self.handle(incoming)
                else:
                    await self.check()
        finally:
            if reading is not None:
                await _cancel(reading)

    # --- 投稿の受信 ---

    async def handle(self, incoming: IncomingPost) -> None:
        now = self.clock.now()
        post = incoming.post
        self.store.record_board_post(
            message_id=incoming.message_id,
            author_id=post.author_id,
            webhook_id=post.webhook_id,
            content=post.content,
            now=now,
        )
        if post.author_id != self.config.linux_board_bot_id or post.webhook_id is not None:
            log.info("ignored a board post that is not from the linux board bot")
            return
        try:
            message = env.parse(post.content)
        except env.EnvelopeError as exc:
            log.warning("ignored a broken board post: %s", exc)
            return
        actor = Actor.linux(incoming.message_id)
        match message:
            case env.Hello(to="pi"):
                await self._on_hello(message, now)
            case env.Ack(to="pi"):
                await self._on_ack(message, actor, now)
            case env.Result(to="pi"):
                await self._on_result(message, actor, now)
            case _:
                log.warning("ignored a board post of an unexpected type")

    async def _on_hello(self, hello: env.Hello, now: datetime) -> None:
        log.info("hello from %s (last_task_id=%s)", hello.boot_id, hello.last_task_id)
        self._boot_id = hello.boot_id
        waiting = self._waiting()
        if not waiting:
            await self._post_next(now)
            return
        for row in waiting:
            reposted = self.store.repost(
                row.task_id, expires=now + self.config.queue.task_expires, now=now
            )
            await self._publish(reposted)

    async def _on_ack(self, ack: env.Ack, actor: Actor, now: datetime) -> None:
        row = self.store.get(ack.task_id)
        if row is None:
            log.warning("ack for an unknown task %s", ack.task_id)
            return
        try:
            if ack.status == "accepted":
                versions = ack.versions if row.action == env.AI_TASK else None
                moved = self.store.transition(
                    row.task_id,
                    _ACCEPTED_STATE[row.action],
                    actor,
                    now=now,
                    versions=versions,
                )
                if moved.state == "done":
                    await self._notify(moved.task_id, "finished", None)
            elif ack.kind == "permanent":
                self.store.transition(row.task_id, "cancelled", actor, now=now, reason="permanent")
                await self._notify(row.task_id, "cancelled", "permanent")
            else:
                moved = self.store.transition(row.task_id, "queued", actor, now=now)
                log.info("%s was rejected (%s): back to the queue", row.task_id, ack.reason)
                if moved.rejections >= self.config.queue.transient_retry_limit:
                    await self._cancel(moved.task_id, "too_many_rejections", now)
        except TransitionError as exc:
            log.warning("ignored ack for %s: %s", ack.task_id, exc)

    async def _on_result(self, result: env.Result, actor: Actor, now: datetime) -> None:
        if not self.store.apply_result(result, actor, now=now):
            log.info("result for %s was not used (kept in history)", result.task_id)
            return
        await self._notify(result.task_id, "finished", result.outcome)
        if result.outcome == "limit":
            for row in self.store.tasks(("queued",)):
                await self._cancel(row.task_id, "limit", now)
        await self._post_next(now)

    # --- 指示の送信 ---

    def _waiting(self) -> list[TaskRow]:
        """応答を待っている作業を返す。電源オフは再送しないため含めない。"""
        return [r for r in self.store.tasks(("posted", "accepted")) if r.action != env.SHUTDOWN]

    async def _post_next(self, now: datetime) -> None:
        """次の作業か ``idle`` を送る。応答を待っている作業があれば何もしない。"""
        if self._waiting():
            return
        queued = self.store.tasks(("queued",))
        boot = [r for r in queued if r.action == env.BOOT_WINDOWS]
        chosen = (boot or queued or [None])[0]
        expires = now + self.config.queue.task_expires
        if chosen is not None:
            row = self.store.transition(
                chosen.task_id, "posted", Actor.dispatch(), now=now, expires=expires
            )
            await self._publish(row)
        elif self._boot_id is None:
            log.warning("no hello known: cannot post idle")
        else:
            await self._send(env.Idle(expires=expires, boot_id=self._boot_id))

    async def _publish(self, row: TaskRow) -> None:
        assert row.expires is not None  # noqa: S101
        task = env.Task(
            task_id=row.task_id,
            action=row.action,
            expires=row.expires,
            source=row.source,
            instruction_id=row.instruction_id,
            spec_id=row.spec_id,
            model=row.model,
        )
        await self._send(task)

    async def _send(self, message: env.Task | env.Idle) -> None:
        try:
            await self.board.post(env.encode(message))
        except BoardError:
            # 状態は変更しない。次の hello での再送か、期限切れによる取り消しで対応する
            log.warning("could not post to the board")

    # --- 予約 ---

    async def enqueue(self, task: NewTask) -> TaskRow:
        """作業を予約する（権限と確認ボタンは、呼び出し元で確認する）。電源オフは即時。"""
        now = self.clock.now()
        if task.action == env.SHUTDOWN:
            if not self.clock.synced():
                raise DispatchError("clock is not synced yet")
            row = self.store.create_task(task, now=now)
            row = self.store.transition(
                row.task_id,
                "posted",
                Actor.dispatch(),
                now=now,
                expires=now + self.config.queue.shutdown_expires,
            )
            await self._publish(row)
            return row
        if task.action == env.BOOT_WINDOWS:
            for queued in self.store.tasks(("queued",)):
                if queued.action == env.AI_TASK:
                    await self._cancel(queued.task_id, "boot_windows", now)
        return self.store.create_task(task, now=now)

    # --- 期限 ---

    async def check(self) -> None:
        """予約、電源オフの指示、応答、Windowsの起動報告の期限を確認する。"""
        now = self.clock.now()
        queue = self.config.queue
        for row in self.store.tasks(("queued",)):
            if now - row.created_at >= queue.queue_ttl:
                await self._cancel(row.task_id, "queue_expired", now)
        for row in self.store.tasks(("posted", "accepted")):
            if row.action == env.SHUTDOWN:
                if row.expires is not None and now >= row.expires:
                    await self._cancel(row.task_id, "expired", now)
                continue
            last = self.store.last_activity(row.task_id)
            if last is not None and now - last >= queue.no_response:
                await self._cancel(row.task_id, "no_response", now)
        for row in self.store.tasks(("awaiting_boot",)):
            started = row.awaiting_boot_at
            if started is not None and now - started >= queue.awaiting_boot:
                await self._cancel(row.task_id, "boot_expired", now)

    # --- 取り消しと通知 ---

    async def _cancel(self, task_id: str, reason: str, now: datetime) -> None:
        self.store.transition(task_id, "cancelled", Actor.dispatch(), now=now, reason=reason)
        log.info("cancelled %s: %s", task_id, reason)
        await self._notify(task_id, "cancelled", reason)

    async def _notify(self, task_id: str, kind: str, reason: str | None) -> None:
        notice = Notice(task_id=task_id, kind=kind, reason=reason)  # type: ignore[arg-type]
        try:
            await self.notifier.notify(notice)
        except Exception:
            # 通知に失敗しても処理を続ける
            log.exception("could not notify about %s", task_id)


async def _cancel(future: asyncio.Future[object] | asyncio.Future[IncomingPost]) -> None:
    if future.done():
        return
    future.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await future

"""``supervisor`` の処理の流れ

1. ネットワークへの接続と時刻の同期を待つ（systemdの起動順で実現する）
2. Discordへの接続を待つ。制限時間内に接続できなければ電源を切る
3. 前回の異常終了から復旧し、未送信の ``result`` を送る（:mod:`sbx.linux.recovery`）。
   ``ai-task.service`` が動作中であれば、終了を待ってから復旧する
4. ``hello`` を送る
5. 応答を待つ。制限時間内に応答がなければ電源を切る
6. ``task`` を受け取ったら、実行前チェック（:mod:`sbx.common.gates`）を行い、作業を実行する
7. ``idle`` を受け取ったら電源を切る

- 画面にログインしている人がいる場合は、自動では電源を切らず、指示を待ち続ける
- ``hello`` より後の投稿だけを処理する（以前の指示に応答しないようにするため）
- 作業中は、制限時間による電源オフを行わない。作業中も投稿を受け取り、電源オフの指示に対応する
- 電源オフの指示を受け取ったら、実行中の処理を中止してから実行する
- 壊れた記録は別の名前に変更し、お知らせを投稿して処理を続ける。その作業には応答しない
- 各作業の処理は、:mod:`sbx.linux.ai_task`、:mod:`sbx.linux.boot_windows`、
  :mod:`sbx.linux.shutdown` で行う
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import datetime, timedelta

from sbx.common import envelope as env
from sbx.common import gates, text
from sbx.linux.ai_task import post_result
from sbx.linux.config import SupervisorConfig
from sbx.linux.ports import Board, BoardError, Clock, IncomingPost, System
from sbx.linux.records import RecordError, RecordStore, TaskRecord
from sbx.linux.recovery import Collect, recover

log = logging.getLogger(__name__)


class Finish(enum.Enum):
    """:meth:`Supervisor.run` が終了した理由"""

    #: Discordに接続できなかった
    NO_DISCORD = "no_discord"
    #: 制限時間内に応答がなかった
    NO_REPLY = "no_reply"
    #: ``idle`` を受け取った
    IDLE = "idle"
    #: 電源オフの指示を実行した
    SHUTDOWN = "shutdown"
    #: Windowsで起動するために再起動した
    REBOOT = "reboot"


#: 指示を受け取ったときの処理。``ack`` の送信もこの中で行う。
#: 電源オフや再起動によって終了する場合は :class:`Finish` を返す
TaskHandler = Callable[[env.Task], Awaitable["Finish | None"]]

#: 完了を待たずに投稿の受信を続ける操作（実行中は、チェック7で新しい作業を拒否する）
_BACKGROUND = frozenset({env.AI_TASK, env.BOOT_WINDOWS})


class _AiTaskService:
    """復旧の処理に渡す、``ai-task.service`` の状態"""

    def __init__(self, system: System) -> None:
        self._system = system

    def is_active(self) -> bool:
        return self._system.is_ai_task_active()


class Supervisor:
    def __init__(
        self,
        *,
        config: SupervisorConfig,
        store: RecordStore,
        board: Board,
        system: System,
        clock: Clock,
        handlers: Mapping[str, TaskHandler],
        collect: Collect,
    ) -> None:
        missing = env.ACTIONS - set(handlers)
        if missing:
            raise ValueError(f"no handler for: {', '.join(sorted(missing))}")
        self.config = config
        self.store = store
        self.board = board
        self.system = system
        self.clock = clock
        self.handlers = dict(handlers)
        self.collect = collect
        self._hello_id: int | None = None
        self._job: asyncio.Future[Finish | None] | None = None
        self._newly_quarantined: list[str] = []

    # --- 全体 ---

    async def run(self) -> Finish:
        try:
            return await self._run()
        finally:
            await self._cancel_job()

    async def _run(self) -> Finish:
        if not await self._connect():
            return Finish.NO_DISCORD
        await self._recover()
        hello = env.Hello(boot_id=self.system.boot_id(), last_task_id=self.store.last_task_id())
        self._hello_id = await self.board.post(env.encode(hello))
        log.info("hello posted (last_task_id=%s)", hello.last_task_id)
        return await self._serve(self.config.timing.hello_reply_timeout)

    # --- 1〜2：Discordへの接続 ---

    async def _connect(self) -> bool:
        connecting = asyncio.ensure_future(self.board.connect())
        try:
            done = await self._wait({connecting}, self.config.timing.discord_connect_timeout)
            if not done:
                if not self.system.has_seat0_session():
                    log.warning("could not connect to Discord: powering off")
                    await self.system.power_off()
                    return False
                log.warning("could not connect to Discord, but seat0 is in use: keep waiting")
                await connecting
            connecting.result()
            return True
        finally:
            await _cancel(connecting)

    # --- 3：復旧 ---

    async def _recover(self) -> None:
        async def once() -> tuple[list[TaskRecord], TaskRecord | None, list[str]]:
            outcome = await recover(
                self.store,
                service=_AiTaskService(self.system),
                collect=self.collect,
                summary_limit=self.config.summary_chars,
            )
            return outcome.pending, outcome.still_running, outcome.quarantined

        pending, still_running, quarantined = await once()
        while still_running is not None:
            # supervisor だけが再起動した場合は、AIの終了を待ってから成果物を検査する
            log.info("%s is still running: waiting for ai-task.service", still_running.task_id)
            poll = self.config.timing.service_poll_interval.total_seconds()
            while self.system.is_ai_task_active():
                await self.clock.sleep(poll)
            pending, still_running, more = await once()
            quarantined += more

        await self._notify_broken(quarantined)
        for record in pending:
            # 投稿できない場合は、次の起動時に再送する
            await post_result(self.board, self.store, record)

    # --- 5〜7：指示の受信 ---

    async def _serve(self, first_wait: timedelta) -> Finish:
        deadline: datetime | None = self.clock.now() + first_wait
        reading: asyncio.Future[IncomingPost] | None = None
        try:
            while True:
                if reading is None:
                    reading = asyncio.ensure_future(self.board.next_post())
                waits: set[asyncio.Future[object]] = {reading}  # type: ignore[arg-type]
                if self._job is not None:
                    waits.add(self._job)  # type: ignore[arg-type]
                    timeout = None  # 作業中は制限時間を設けない
                elif deadline is None:
                    timeout = None  # 画面にログインしている人がいるため、制限時間を設けずに待つ
                else:
                    timeout = deadline - self.clock.now()
                done = await self._wait(waits, timeout)

                if self._job is not None and self._job in done:
                    job, self._job = self._job, None
                    finished = job.result()  # 作業の処理で例外が発生したら、supervisor も終了する
                    if finished is not None:
                        return finished
                    deadline = self.clock.now() + self.config.timing.next_task_timeout
                if reading in done:
                    incoming = reading.result()
                    reading = None
                    finish, deadline = await self._handle(incoming, deadline)
                    if finish is not None:
                        return finish
                elif not done:
                    if await self._auto_power_off():
                        return Finish.NO_REPLY
                    deadline = None
        finally:
            if reading is not None:
                await _cancel(reading)

    async def _handle(
        self, incoming: IncomingPost, deadline: datetime | None
    ) -> tuple[Finish | None, datetime | None]:
        if self._hello_id is not None and incoming.message_id <= self._hello_id:
            log.info("ignored a post older than hello")
            return None, deadline

        decision = gates.evaluate(
            incoming.post,
            config=self.config.gates,
            now=self.clock.now(),
            boot_id=self.system.boot_id(),
            stored_ack=self._stored_ack,
            capacity=gates.Capacity(
                busy=self._job is not None,
                free_disk_bytes=self.system.free_disk_bytes(),
            ),
        )
        broken, self._newly_quarantined = self._newly_quarantined, []
        await self._notify_broken(broken)
        answered = self.clock.now() + self.config.timing.next_task_timeout

        match decision:
            case gates.Drop(reason=reason):
                # 応答せず、待ち時間も延長しない
                log.info("dropped a board post: %s", reason)
                return None, deadline
            case gates.Resend(ack=ack):
                log.info("resending the stored ack for %s", ack.task_id)
                await self.board.post(env.encode(ack))
                return None, answered
            case gates.Reply(ack=ack, record=record, task=task):
                if record:
                    self.store.save(TaskRecord.rejected(task, ack))
                log.info("rejected %s: %s (%s)", ack.task_id, ack.reason, ack.kind)
                await self.board.post(env.encode(ack))
                return None, answered
            case gates.Accept(task=task):
                return await self._start(task), deadline
            case gates.AcceptIdle():
                if self._job is not None:
                    # 実行中の作業を続け、終了してから次の指示を待つ
                    log.warning("ignored idle while a task is running")
                    return None, deadline
                if await self._auto_power_off():
                    return Finish.IDLE, deadline
                return None, None
        raise AssertionError(f"unknown decision: {decision!r}")  # pragma: no cover

    async def _start(self, task: env.Task) -> Finish | None:
        handler = self.handlers[task.action]
        log.info("accepted %s (%s)", task.task_id, task.action)
        if task.action in _BACKGROUND:
            # 実行中の作業があれば、チェック7で拒否している
            assert self._job is None  # noqa: S101
            self._job = asyncio.ensure_future(handler(task))
            return None
        # 電源オフ：実行中の処理を中止してから実行する
        await self._cancel_job()
        await handler(task)
        return Finish.SHUTDOWN

    def _stored_ack(self, task_id: str) -> env.Ack | gates.ProcessedWithoutAck | None:
        """チェック5に使う ``ack`` を返す。壊れた記録は別の名前に変更し、処理済みとして扱う。"""
        try:
            return self.store.stored_ack(task_id)
        except RecordError:
            self.store.quarantine(task_id)
            self._newly_quarantined.append(task_id)
            return gates.PROCESSED_WITHOUT_ACK

    # --- 電源の操作とお知らせ ---

    async def _auto_power_off(self) -> bool:
        """自動で電源を切る。画面にログインしている人がいる場合は、電源を切らずに偽を返す。"""
        if self.system.has_seat0_session():
            log.info("seat0 is in use: not powering off")
            await self._notice(self.config.notices.seat0_session)
            return False
        await self._notice(self.config.notices.no_instruction)
        await self.system.power_off()
        return True

    async def _notify_broken(self, task_ids: Iterable[str]) -> None:
        for task_id in task_ids:
            log.error("record of %s was broken and has been moved aside", task_id)
            await self._notice(self.config.notices.broken(task_id=task_id))

    async def _notice(self, message: str) -> None:
        """お知らせを投稿する。失敗しても処理を続ける。"""
        try:
            await self.board.post(text.Post(message))
        except BoardError:
            log.warning("could not post a notice")

    # --- 待機 ---

    async def _wait(
        self, waits: set[asyncio.Future[object]], timeout: timedelta | None
    ) -> set[asyncio.Future[object]]:
        """いずれかが完了するか、``timeout`` を過ぎるまで待つ。過ぎた場合は空の集合を返す。"""
        timer: asyncio.Future[None] | None = None
        pending: set[asyncio.Future[object]] = set(waits)
        if timeout is not None:
            seconds = max(timeout.total_seconds(), 0.0)
            timer = asyncio.ensure_future(self.clock.sleep(seconds))
            pending.add(timer)  # type: ignore[arg-type]
        try:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if timer is not None:
                await _cancel(timer)
        return {f for f in done if f is not timer}

    async def _cancel_job(self) -> None:
        if self._job is not None:
            await _cancel(self._job)
            self._job = None


async def _cancel(future: asyncio.Future[object] | asyncio.Future[None]) -> None:
    if future.done():
        return
    future.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await future

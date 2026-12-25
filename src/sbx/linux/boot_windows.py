"""Windowsでの起動を実行する。

1. ``sbx-boot-windows.service`` を起動する。このサービスが、起動先がWindowsであることを確認し、
   次回の起動先を変更する。確認できない場合は、何も変更せずに拒否する
2. ``done`` として記録し、``ack`` を送ってから再起動する

再起動後に復旧の対象にならないように、``ack`` を送る前に ``done`` として記録する。

``ack`` を投稿できなくても再起動する。再送された場合は、保存済みの ``ack`` を返す。
再起動に失敗した場合は、ログに残して次の指示を待つ。次回の起動先は変更済みなので、
次に電源を入れるとWindowsが起動する。
"""

from __future__ import annotations

import logging

from sbx.common import envelope as env
from sbx.common import gates
from sbx.linux.ports import Board, BoardError, PowerError, ServiceStartError, System
from sbx.linux.records import RecordStore, TaskRecord
from sbx.linux.supervisor import Finish

log = logging.getLogger(__name__)


class BootWindowsRunner:
    """Windowsでの起動を実行する（:data:`sbx.linux.supervisor.TaskHandler`）。"""

    def __init__(self, *, store: RecordStore, board: Board, system: System) -> None:
        self.store = store
        self.board = board
        self.system = system

    async def __call__(self, task: env.Task) -> Finish | None:
        if task.action != env.BOOT_WINDOWS:
            raise ValueError("not a boot_windows")

        # 1. 起動先を確認し、次回の起動先を変更する
        try:
            await self.system.start_boot_windows()
        except ServiceStartError as exc:
            log.error("sbx-boot-windows.service failed for %s: %s", task.task_id, exc)
            reply = gates.boot_entry_mismatch(task)
            self.store.save(TaskRecord.rejected(task, reply.ack))
            await self.board.post(env.encode(reply.ack))
            return None

        # 2. 記録してから ack を送り、再起動する
        ack = env.Ack(task_id=task.task_id, status="accepted")
        self.store.save(TaskRecord.done_without_result(task, ack))
        try:
            await self.board.post(env.encode(ack))
        except BoardError:
            log.warning("could not post ack of boot_windows %s", task.task_id)
        try:
            await self.system.reboot()
        except PowerError as exc:
            log.error("could not reboot for %s: %s", task.task_id, exc)
            return None
        return Finish.REBOOT

"""異常終了からの復旧（起動時に実行する）

- ``accepted``：AIは起動していない。作業を実行せず、エラーの ``result`` を作成する
- ``running``：``ai-task.service`` が停止していることを確認し、成果物を検査して
  ``result`` を作成する
- ``done`` で未送信：保存済みの ``result`` を再送する

ここでは投稿せず、送る内容を :class:`Recovery` で返す。投稿と送信済みの記録は呼び出し元が行う。

``supervisor`` だけが再起動し、``ai-task.service`` がまだ動作している場合は、
:attr:`Recovery.still_running` で返す。呼び出し元は終了するまで待つ。

壊れた記録は別の名前に変更し、:attr:`Recovery.quarantined` で返す。呼び出し元が利用者に知らせる。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final, Protocol

from sbx.common import envelope as env
from sbx.linux.records import RecordStore, TaskRecord

INTERRUPTED_BEFORE_START: Final = "interrupted_before_start"


class RecoveryError(RuntimeError):
    """記録の内容に矛盾があり、復旧できない。"""


class AiTaskService(Protocol):
    """``ai-task.service`` の状態を調べるインターフェース"""

    def is_active(self) -> bool:
        """動作中であれば真を返す。"""
        ...


#: ``running`` の作業の成果物を検査し、``result`` を作成する
#: （:class:`sbx.linux.collect.Collector`）。
#: 例外を発生させず、エラーの ``result`` を返す
Collect = Callable[[TaskRecord], Awaitable[env.Result]]


@dataclass(frozen=True)
class Recovery:
    #: 投稿する記録（作業IDの順）。すべて ``done`` で、``result`` を含む
    pending: list[TaskRecord] = field(default_factory=list)
    #: ``ai-task.service`` がまだ動作している作業
    still_running: TaskRecord | None = None
    #: 壊れていたため、別の名前に変更した記録の作業ID
    quarantined: list[str] = field(default_factory=list)


def _interrupted(record: TaskRecord) -> env.Result:
    return env.Result(
        task_id=record.task_id,
        outcome="error",
        reason=INTERRUPTED_BEFORE_START,
        versions=record.ack.versions,
    )


async def recover(
    store: RecordStore,
    *,
    service: AiTaskService,
    collect: Collect,
    summary_limit: int,
) -> Recovery:
    """復旧を行い、投稿する記録を返す。複数回呼び出しても、``result`` は重複しない。"""
    store.remove_temp_files()
    swept = store.sweep()
    records = swept.records

    running = [r for r in records if r.state == "running"]
    active = bool(running) and service.is_active()
    still_running = max(running, key=lambda r: (r.started_at, r.task_id)) if active else None

    for record in records:
        if record.state == "accepted":
            store.save(record.to_done(_interrupted(record), summary_limit=summary_limit))
        elif record.state == "running" and record is not still_running:
            result = await collect(record)
            if result.task_id != record.task_id:
                raise RecoveryError("collected result is for another task")
            store.save(record.to_done(result, summary_limit=summary_limit))

    pending = [r for r in store.all() if r.needs_result_post]
    return Recovery(pending=pending, still_running=still_running, quarantined=swept.quarantined)

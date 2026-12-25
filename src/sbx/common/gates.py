"""作業用Linuxで行う、実行前チェックの3〜7。通信を行わない純粋な関数で構成する。

1（利用者）と2（確認ボタン）は、Raspberry Piの ``dispatch`` が確認する。

判定の順番：

1. チェック3：送信元が ``dispatch`` のBotで、Webhookではない。満たさなければ応答しない
2. 形式：``task`` または ``idle`` として読み込める。満たさなければ応答しない
3. チェック4：宛先が ``linux`` である（満たさなければ応答しない）。有効期限内である
   （過ぎていれば ``transient`` として拒否する）
4. チェック5：処理済みの作業ではない。処理済みなら、保存済みの ``ack`` を再送する。
   記録が壊れていて再送できない場合（:data:`PROCESSED_WITHOUT_ACK`）は応答しない
5. チェック6：許可された操作とモデルである（満たさなければ ``permanent`` として拒否し、記録する）
6. チェック7：ほかの作業を実行中でなく、空き容量が足りている
   （満たさなければ ``transient`` として拒否する）

Google Driveからの読み込み、ファイルの保存場所、Windowsの起動番号は、この判定の後に確認する。
応答は、:func:`drive_error`、:func:`check_folders`、:func:`boot_entry_mismatch` で作成する。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from sbx.common import envelope as env

# 拒否の理由
EXPIRED: Final = "expired"
BUSY: Final = "busy"
DISK_LOW: Final = "disk_low"
DRIVE_ERROR: Final = "drive_error"
#: Google Driveからは読み込めたが、``/srv/ai-inbox`` に配置できなかった
INBOX_ERROR: Final = "inbox_error"
UNKNOWN_ACTION: Final = "unknown_action"
UNKNOWN_SOURCE: Final = "unknown_source"
INSTRUCTION_NOT_ALLOWED: Final = "instruction_not_allowed"
SPEC_NOT_ALLOWED: Final = "spec_not_allowed"
MODEL_NOT_ALLOWED: Final = "model_not_allowed"
BOOT_ENTRY_MISMATCH: Final = "boot_entry_mismatch"

#: ``ai_task`` で使用できる ``source``
GDRIVE: Final = "gdrive"


@dataclass(frozen=True)
class BoardPost:
    """連絡用チャンネルの投稿"""

    author_id: int
    webhook_id: int | None
    content: str


@dataclass(frozen=True)
class GateConfig:
    """実行前チェックの設定。値は ``/etc/supervisor/config.toml`` から読み込む。"""

    pi_board_bot_id: int
    expires_skew: timedelta
    #: 指示の保存を許可するフォルダー（直下のファイルだけ）
    instruction_folder_ids: frozenset[str]
    #: 仕様の保存を許可するフォルダー（直下のファイルだけ）
    spec_folder_ids: frozenset[str]
    models: frozenset[str]
    min_free_disk_bytes: int


@dataclass(frozen=True)
class Capacity:
    """チェック7で使う、判定時点の状態"""

    busy: bool
    free_disk_bytes: int


@dataclass(frozen=True)
class Drop:
    """応答しない（ログにだけ残す）。処理済みとして記録しない。"""

    reason: str


@dataclass(frozen=True)
class Resend:
    """処理済みの作業。保存済みの ``ack`` を再送し、何も実行しない。"""

    ack: env.Ack


@dataclass(frozen=True)
class Reply:
    """拒否の応答を返す。``record`` が真なら、応答の内容とともに処理済みとして記録する。"""

    ack: env.Ack
    record: bool
    #: 拒否した指示（操作の種類を記録するために使う）
    task: env.Task


@dataclass(frozen=True)
class Accept:
    """チェック3〜7を通過した（Google Drive、保存場所、起動番号はこの後に確認する）。"""

    task: env.Task


@dataclass(frozen=True)
class AcceptIdle:
    """今回の起動に対する ``idle``。電源を切る処理に進む。"""

    idle: env.Idle


Decision = Drop | Resend | Reply | Accept | AcceptIdle


@dataclass(frozen=True)
class ProcessedWithoutAck:
    """処理済みだが、記録が壊れていて ``ack`` を再送できない。"""


#: ``stored_ack`` が返す値。何も実行せず、応答もしない
PROCESSED_WITHOUT_ACK: Final = ProcessedWithoutAck()

StoredAck = Callable[[str], env.Ack | ProcessedWithoutAck | None]


def _transient(task: env.Task, reason: str) -> Reply:
    ack = env.Ack(task_id=task.task_id, status="rejected", kind="transient", reason=reason)
    return Reply(ack=ack, record=False, task=task)


def _permanent(task: env.Task, reason: str) -> Reply:
    ack = env.Ack(task_id=task.task_id, status="rejected", kind="permanent", reason=reason)
    return Reply(ack=ack, record=True, task=task)


def drive_error(task: env.Task) -> Reply:
    """指示または仕様を、Google Driveから読み込めなかった。"""
    return _transient(task, DRIVE_ERROR)


def inbox_error(task: env.Task) -> Reply:
    """``/srv/ai-inbox`` に配置できなかった。記録と応答の前なので、一時的な拒否とする。"""
    return _transient(task, INBOX_ERROR)


def boot_entry_mismatch(task: env.Task) -> Reply:
    """次回の起動先がWindowsであることを確認できなかった。"""
    return _permanent(task, BOOT_ENTRY_MISMATCH)


def check_folders(
    task: env.Task,
    config: GateConfig,
    *,
    instruction_parents: frozenset[str],
    spec_parents: frozenset[str],
) -> Reply | None:
    """指示と仕様が、許可したフォルダーの直下にあるかを確認する。

    親フォルダーはGoogle Driveから読み込むまで分からないため、読み込んだ後に呼び出す。
    ``*_parents`` は親フォルダーのID（ゴミ箱にあるファイルの場合は空）。
    """
    if task.action != env.AI_TASK:
        raise ValueError("the folder check is only for ai_task")
    if not instruction_parents & config.instruction_folder_ids:
        return _permanent(task, INSTRUCTION_NOT_ALLOWED)
    if not spec_parents & config.spec_folder_ids:
        return _permanent(task, SPEC_NOT_ALLOWED)
    return None


def _gate6(task: env.Task, config: GateConfig) -> Reply | None:
    if task.action not in env.ACTIONS:
        return _permanent(task, UNKNOWN_ACTION)
    if task.action == env.AI_TASK:
        if task.source != GDRIVE:
            return _permanent(task, UNKNOWN_SOURCE)
        if task.model not in config.models:
            return _permanent(task, MODEL_NOT_ALLOWED)
    return None


def _gate7(task: env.Task, config: GateConfig, capacity: Capacity) -> Reply | None:
    if task.action in (env.AI_TASK, env.BOOT_WINDOWS) and capacity.busy:
        return _transient(task, BUSY)
    if task.action == env.AI_TASK and capacity.free_disk_bytes < config.min_free_disk_bytes:
        return _transient(task, DISK_LOW)
    return None


def evaluate(
    post: BoardPost,
    *,
    config: GateConfig,
    now: datetime,
    boot_id: str,
    stored_ack: StoredAck,
    capacity: Capacity,
) -> Decision:
    """投稿1件に対してチェック3〜7を行い、応答を決める。

    ``stored_ack`` は、処理済みの作業の ``ack`` を返す関数（なければ ``None``、壊れている場合は
    :data:`PROCESSED_WITHOUT_ACK`）。
    ``boot_id`` は今回の起動を表すIDで、以前の起動に対する ``idle`` を除外するために使う。
    """
    # チェック3：送信元
    if post.webhook_id is not None:
        return Drop("webhook")
    if post.author_id != config.pi_board_bot_id:
        return Drop("not_pi_board_bot")

    # 形式
    try:
        message = env.parse(post.content)
    except env.EnvelopeError:
        return Drop("broken")
    if not isinstance(message, env.Task | env.Idle):
        return Drop("wrong_type")

    # チェック4：宛先と有効期限
    if message.to != "linux":
        return Drop("wrong_to")
    expired = env.is_expired(message.expires, now, config.expires_skew)

    if isinstance(message, env.Idle):
        if message.boot_id != boot_id:
            return Drop("stale_idle")
        if expired:
            return Drop("expired_idle")
        return AcceptIdle(message)

    task = message
    if expired:
        return _transient(task, EXPIRED)

    # チェック5：重複
    previous = stored_ack(task.task_id)
    if isinstance(previous, ProcessedWithoutAck):
        return Drop("processed_without_ack")
    if previous is not None:
        return Resend(previous)

    # チェック6、7
    return _gate6(task, config) or _gate7(task, config, capacity) or Accept(task)

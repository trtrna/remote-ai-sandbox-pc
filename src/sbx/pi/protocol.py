"""``frontend`` と ``dispatch`` の通信の形式（``/run/sbx/dispatch.sock``）

- Unixソケットで、1行に1つのJSONを送る。1行の長さに上限を設ける
- 1回の接続で、1つの要求と1つの応答をやり取りする。``subscribe`` の場合は接続を維持し、
  通知（``notice``）と状態の変化（``changed``）を送り続ける
- 接続していない間の通知は、再接続したときに ``after`` で指定した番号の次から送る

``frontend`` はDiscordのユーザーIDをそのまま渡し、利用者の権限は ``dispatch`` が確認する。
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Final, Literal

VERSION: Final = 1
#: 1行の長さの上限（改行を含むバイト数）
MAX_LINE_BYTES: Final = 65536
SERVICES: Final = ("discord", "telegram")
#: 利用者が指示できる操作（``sbx.pi.access.OPERATIONS`` と一致させる）
OPERATIONS: Final = ("status", "task", "start", "cancel", "windows", "shutdown")
#: 操作ごとの引数
ARGS: Final[dict[str, frozenset[str]]] = {
    "status": frozenset(),
    "task": frozenset({"instruction", "spec", "model"}),
    "start": frozenset(),
    "cancel": frozenset({"task_id"}),
    "windows": frozenset(),
    "shutdown": frozenset(),
}
#: 引数の文字数の上限（``dispatch`` は、設定した上限でも確認する）
MAX_ARG_CHARS: Final = 1000

Outcome = Literal["ignore", "refused", "ok", "needs_confirm", "invalid", "error"]
OUTCOMES: Final = ("ignore", "refused", "ok", "needs_confirm", "invalid", "error")

_USER_ID: Final = re.compile(r"[0-9]{1,32}", re.ASCII)
_TOKEN: Final = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
#: 引数に使える文字：空白と制御文字を除くASCII（ファイルID、モデル名、作業ID）
_ARG_VALUE: Final = re.compile(r"[\x21-\x7e]+", re.ASCII)
_WORD: Final = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)


def is_arg_value(value: str) -> bool:
    """引数として使える値かどうかを返す（空白と制御文字を除くASCII）。"""
    return _ARG_VALUE.fullmatch(value) is not None and len(value) <= MAX_ARG_CHARS


class ProtocolError(ValueError):
    """通信の形式が正しくない。"""


# --- 1行の読み書き ---


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ProtocolError(f"duplicate key: {key}")
        out[key] = value
    return out


def _reject_constant(name: str) -> Any:
    raise ProtocolError(f"not allowed: {name}")


def encode(obj: dict[str, Any]) -> bytes:
    line = json.dumps({"v": VERSION, **obj}, ensure_ascii=False, separators=(",", ":"))
    data = line.encode("utf-8") + b"\n"
    if len(data) > MAX_LINE_BYTES:
        raise ProtocolError("line is too long")
    return data


def decode(line: bytes) -> dict[str, Any]:
    if len(line) > MAX_LINE_BYTES:
        raise ProtocolError("line is too long")
    try:
        obj = json.loads(
            line.decode("utf-8"),
            object_pairs_hook=_reject_duplicates,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError("not a JSON line") from exc
    if not isinstance(obj, dict) or obj.get("v") != VERSION or not isinstance(obj.get("type"), str):
        raise ProtocolError("unknown version or type")
    return obj


async def read(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    """1行を読み込む。接続が閉じられた場合は ``None`` を返す。"""
    try:
        line = await reader.readuntil(b"\n")
    except asyncio.IncompleteReadError as exc:
        if exc.partial:
            raise ProtocolError("line is not finished") from exc
        return None
    except asyncio.LimitOverrunError as exc:
        raise ProtocolError("line is too long") from exc
    return decode(line)


def _keys(obj: dict[str, Any], keys: set[str]) -> None:
    if set(obj) != keys | {"v", "type"}:
        raise ProtocolError(f"{obj['type']} has wrong keys")


def _match(value: object, pattern: re.Pattern[str], name: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ProtocolError(f"{name} has wrong shape")
    return value


def _optional_str(value: object, name: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ProtocolError(f"{name} must be a string")
    return value


def _int(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ProtocolError(f"{name} must be a non-negative integer")
    return value


# --- 要求（frontend → dispatch） ---


@dataclass(frozen=True)
class Command:
    """利用者のコマンド。``user_id`` はサービスのユーザーID（数字の文字列）。"""

    service: str
    user_id: str
    operation: str
    args: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "command",
            "service": self.service,
            "user_id": self.user_id,
            "operation": self.operation,
            "args": dict(self.args),
        }


@dataclass(frozen=True)
class Press:
    """確認ボタンが押された。"""

    service: str
    user_id: str
    token: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "press",
            "service": self.service,
            "user_id": self.user_id,
            "token": self.token,
        }


@dataclass(frozen=True)
class StatusQuery:
    """状態の表示を更新するための問い合わせ（利用者の操作ではない）"""

    def to_dict(self) -> dict[str, Any]:
        return {"type": "status"}


@dataclass(frozen=True)
class Subscribe:
    """通知を受け取る。``after`` は最後に受け取った番号。``None`` なら新しい通知だけを受け取る。"""

    after: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"type": "subscribe", "after": self.after}


Request = Command | Press | StatusQuery | Subscribe


def parse_request(obj: dict[str, Any]) -> Request:
    kind = obj["type"]
    if kind == "command":
        _keys(obj, {"service", "user_id", "operation", "args"})
        operation = obj["operation"]
        if operation not in OPERATIONS:
            raise ProtocolError("unknown operation")
        args = obj["args"]
        if not isinstance(args, dict) or set(args) != ARGS[operation]:
            raise ProtocolError(f"{operation} has wrong args")
        for name, value in args.items():
            _match(value, _ARG_VALUE, name)
            if len(value) > MAX_ARG_CHARS:
                raise ProtocolError(f"{name} is too long")
        return Command(
            service=_service(obj["service"]),
            user_id=_match(obj["user_id"], _USER_ID, "user_id"),
            operation=operation,
            args=dict(args),
        )
    if kind == "press":
        _keys(obj, {"service", "user_id", "token"})
        return Press(
            service=_service(obj["service"]),
            user_id=_match(obj["user_id"], _USER_ID, "user_id"),
            token=_match(obj["token"], _TOKEN, "token"),
        )
    if kind == "status":
        _keys(obj, set())
        return StatusQuery()
    if kind == "subscribe":
        _keys(obj, {"after"})
        after = obj["after"]
        return Subscribe(after=None if after is None else _int(after, "after"))
    raise ProtocolError("unknown request")


def _service(value: object) -> str:
    if value not in SERVICES:
        raise ProtocolError("unknown service")
    assert isinstance(value, str)  # noqa: S101
    return value


# --- 応答と通知（dispatch → frontend） ---


@dataclass(frozen=True)
class TaskLine:
    """状態の表示に使う、作業1件の情報。AIが作成した文章は含まない。"""

    task_id: str
    action: str
    state: str
    outcome: str | None = None
    cancel_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "action": self.action,
            "state": self.state,
            "outcome": self.outcome,
            "cancel_reason": self.cancel_reason,
        }

    @classmethod
    def from_dict(cls, obj: object) -> TaskLine:
        if not isinstance(obj, dict) or set(obj) != {
            "task_id",
            "action",
            "state",
            "outcome",
            "cancel_reason",
        }:
            raise ProtocolError("task line has wrong keys")
        return cls(
            task_id=_match(obj["task_id"], _ARG_VALUE, "task_id"),
            action=_match(obj["action"], _WORD, "action"),
            state=_match(obj["state"], _WORD, "state"),
            outcome=None if obj["outcome"] is None else _match(obj["outcome"], _WORD, "outcome"),
            cancel_reason=None
            if obj["cancel_reason"] is None
            else _match(obj["cancel_reason"], _WORD, "cancel_reason"),
        )


@dataclass(frozen=True)
class Status:
    #: 終了していない作業（予約した順）
    active: tuple[TaskLine, ...]
    #: 最近終了した作業（新しい順）
    recent: tuple[TaskLine, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": [t.to_dict() for t in self.active],
            "recent": [t.to_dict() for t in self.recent],
        }

    @classmethod
    def from_dict(cls, obj: object) -> Status:
        if not isinstance(obj, dict) or set(obj) != {"active", "recent"}:
            raise ProtocolError("status has wrong keys")
        lists = [obj["active"], obj["recent"]]
        if not all(isinstance(v, list) for v in lists):
            raise ProtocolError("status lists must be lists")
        return cls(
            active=tuple(TaskLine.from_dict(t) for t in obj["active"]),
            recent=tuple(TaskLine.from_dict(t) for t in obj["recent"]),
        )


@dataclass(frozen=True)
class Reply:
    outcome: Outcome
    #: 確認が必要な操作、または確認済みの操作
    operation: str | None = None
    task_id: str | None = None
    #: 確認ボタンの識別子と有効期限（ISO 8601）
    token: str | None = None
    expires: str | None = None
    #: ``invalid`` または ``error`` の理由
    reason: str | None = None
    status: Status | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "reply",
            "outcome": self.outcome,
            "operation": self.operation,
            "task_id": self.task_id,
            "token": self.token,
            "expires": self.expires,
            "reason": self.reason,
            "status": None if self.status is None else self.status.to_dict(),
        }


def parse_reply(obj: dict[str, Any]) -> Reply:
    if obj["type"] != "reply":
        raise ProtocolError("not a reply")
    _keys(obj, {"outcome", "operation", "task_id", "token", "expires", "reason", "status"})
    outcome = obj["outcome"]
    if outcome not in OUTCOMES:
        raise ProtocolError("unknown outcome")
    operation = obj["operation"]
    if operation is not None and operation not in OPERATIONS:
        raise ProtocolError("unknown operation")
    reason = obj["reason"]
    return Reply(
        outcome=outcome,
        operation=operation,
        task_id=_optional_str(obj["task_id"], "task_id"),
        token=None if obj["token"] is None else _match(obj["token"], _TOKEN, "token"),
        expires=_optional_str(obj["expires"], "expires"),
        reason=None if reason is None else _match(reason, _WORD, "reason"),
        status=None if obj["status"] is None else Status.from_dict(obj["status"]),
    )


@dataclass(frozen=True)
class Notice:
    """終了または取り消した作業の通知

    ``summary``、``warnings``、保存先には、AIが作成した文章が含まれることがある。
    表示するときは :func:`sbx.common.text.notification` でコードブロックに入れる。
    """

    seq: int
    task: TaskLine
    result_reason: str | None = None
    summary: str | None = None
    warnings: tuple[str, ...] = ()
    location_report: str | None = None
    location_artifacts: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "notice",
            "seq": self.seq,
            "task": self.task.to_dict(),
            "result_reason": self.result_reason,
            "summary": self.summary,
            "warnings": list(self.warnings),
            "location_report": self.location_report,
            "location_artifacts": self.location_artifacts,
        }


@dataclass(frozen=True)
class Changed:
    """状態が変わったことの通知（表示を更新するきっかけになる）"""

    def to_dict(self) -> dict[str, Any]:
        return {"type": "changed"}


def parse_stream(obj: dict[str, Any]) -> Notice | Changed:
    kind = obj["type"]
    if kind == "changed":
        _keys(obj, set())
        return Changed()
    if kind != "notice":
        raise ProtocolError("unknown stream message")
    _keys(
        obj,
        {
            "seq",
            "task",
            "result_reason",
            "summary",
            "warnings",
            "location_report",
            "location_artifacts",
        },
    )
    warnings = obj["warnings"]
    if not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings):
        raise ProtocolError("warnings must be a list of strings")
    result_reason = obj["result_reason"]
    return Notice(
        seq=_int(obj["seq"], "seq"),
        task=TaskLine.from_dict(obj["task"]),
        result_reason=None if result_reason is None else _match(result_reason, _WORD, "reason"),
        summary=_optional_str(obj["summary"], "summary"),
        warnings=tuple(warnings),
        location_report=_optional_str(obj["location_report"], "location_report"),
        location_artifacts=_optional_str(obj["location_artifacts"], "location_artifacts"),
    )

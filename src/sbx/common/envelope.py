"""Raspberry Piと作業用Linuxが交換するメッセージの形式（``SBX2`` と1行のJSON）

- 種類は ``hello``、``task``、``idle``、``ack``、``result`` の5つ
- 未知の項目、重複した項目、型の異なる値があれば :class:`EnvelopeError` とする
- ``to`` の値は確認せず、実行前チェック（:mod:`sbx.common.gates`）に任せる
- ``action`` は形式だけを確認し、許可された操作かどうかは実行前チェックに任せる
- AIが作成した文章を含む ``result`` は、:func:`encode_result` で作成する
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from sbx.common import text

PREFIX: Final = "SBX2 "
VERSION: Final = 2

#: 作業IDの形式。``\d`` が全角数字などに一致しないように、ASCIIに限定する
TASK_ID_PATTERN: Final = re.compile(r"t-\d{8}-\d{4}", re.ASCII)
_ACTION_PATTERN: Final = re.compile(r"[a-z][a-z0-9_]{0,31}", re.ASCII)
_REASON_PATTERN: Final = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
_BOOT_ID_PATTERN: Final = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII
)
_EXPIRES_PATTERN: Final = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", re.ASCII)
_EXPIRES_FORMAT: Final = "%Y-%m-%dT%H:%M:%SZ"

AI_TASK: Final = "ai_task"
BOOT_WINDOWS: Final = "boot_windows"
SHUTDOWN: Final = "shutdown"
#: 許可された操作
ACTIONS: Final = frozenset({AI_TASK, BOOT_WINDOWS, SHUTDOWN})

Status = Literal["accepted", "rejected"]
Kind = Literal["transient", "permanent"]
OUTCOMES: Final = frozenset(
    {"done", "partial", "soft_timeout", "hard_timeout", "stopped", "limit", "error"}
)

_AI_TASK_FIELDS: Final = ("source", "instruction_id", "spec_id", "model")


class EnvelopeError(ValueError):
    """メッセージの形式が正しくない。応答せず、ログにだけ残す。"""


def is_valid_task_id(value: object) -> bool:
    return isinstance(value, str) and TASK_ID_PATTERN.fullmatch(value) is not None


def format_expires(value: datetime) -> str:
    """有効期限を文字列に変換する（UTC、秒単位）。"""
    if value.tzinfo is None:
        raise ValueError("expires must be timezone-aware")
    return value.astimezone(UTC).strftime(_EXPIRES_FORMAT)


def parse_expires(value: object) -> datetime:
    if not isinstance(value, str) or _EXPIRES_PATTERN.fullmatch(value) is None:
        raise EnvelopeError("expires has wrong shape")
    try:
        return datetime.strptime(value, _EXPIRES_FORMAT).replace(tzinfo=UTC)
    except ValueError as exc:
        raise EnvelopeError("expires is not a valid time") from exc


def is_expired(expires: datetime, now: datetime, skew: timedelta) -> bool:
    """``skew`` で許容する時計のずれを含めて、有効期限を過ぎていれば真を返す。"""
    if now.tzinfo is None or expires.tzinfo is None:
        raise ValueError("times must be timezone-aware")
    return now > expires + skew


# --- メッセージ ---


@dataclass(frozen=True)
class Versions:
    """読み込んだ指示と仕様の版（``md5Checksum``。なければ ``headRevisionId``）"""

    instruction: str
    spec: str


@dataclass(frozen=True)
class Location:
    """成果物の保存先（Google DriveのID）"""

    report: str
    artifacts: str


@dataclass(frozen=True)
class Hello:
    boot_id: str
    last_task_id: str | None
    to: str = "pi"


@dataclass(frozen=True)
class Task:
    task_id: str
    action: str
    expires: datetime
    source: str | None = None
    instruction_id: str | None = None
    spec_id: str | None = None
    model: str | None = None
    to: str = "linux"


@dataclass(frozen=True)
class Idle:
    expires: datetime
    boot_id: str
    to: str = "linux"


@dataclass(frozen=True)
class Ack:
    task_id: str
    status: Status
    kind: Kind | None = None
    reason: str | None = None
    versions: Versions | None = None
    to: str = "pi"


@dataclass(frozen=True)
class Result:
    task_id: str
    outcome: str
    summary: str = ""
    warnings: tuple[str, ...] = field(default_factory=tuple)
    versions: Versions | None = None
    location: Location | None = None
    reason: str | None = None
    to: str = "pi"


Message = Hello | Task | Idle | Ack | Result


# --- 読み込み ---


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise EnvelopeError(f"duplicate key: {key}")
        out[key] = value
    return out


def _reject_constant(name: str) -> Any:
    raise EnvelopeError(f"constant not allowed: {name}")


def _check_keys(
    data: dict[str, Any],
    required: set[str],
    optional: frozenset[str] = frozenset(),
    *,
    top_level: bool = True,
) -> None:
    """必要な項目がそろい、未知の項目がないことを確認する。

    ``to`` の値はここでは確認せず、実行前チェックに任せる。
    """
    keys = set(data) - {"to"} if top_level else set(data)
    missing = required - keys
    if missing:
        raise EnvelopeError(f"missing keys: {sorted(missing)}")
    unknown = keys - required - optional
    if unknown:
        raise EnvelopeError(f"unknown keys: {sorted(unknown)}")


def _str(data: dict[str, Any], key: str) -> str:
    value = data[key]
    if not isinstance(value, str) or value == "":
        raise EnvelopeError(f"{key} must be a non-empty string")
    return value


def _task_id(data: dict[str, Any], key: str = "task_id") -> str:
    value = data[key]
    if not is_valid_task_id(value):
        raise EnvelopeError(f"{key} has wrong shape")
    return value


def _boot_id(data: dict[str, Any]) -> str:
    value = data["boot_id"]
    if not isinstance(value, str) or _BOOT_ID_PATTERN.fullmatch(value) is None:
        raise EnvelopeError("boot_id has wrong shape")
    return value


def _reason(data: dict[str, Any]) -> str:
    value = data["reason"]
    if not isinstance(value, str) or _REASON_PATTERN.fullmatch(value) is None:
        raise EnvelopeError("reason has wrong shape")
    return value


def _versions(value: Any) -> Versions:
    if not isinstance(value, dict):
        raise EnvelopeError("versions must be an object")
    _check_keys(value, {"instruction", "spec"}, top_level=False)
    return Versions(instruction=_str(value, "instruction"), spec=_str(value, "spec"))


def _location(value: Any) -> Location:
    if not isinstance(value, dict):
        raise EnvelopeError("location must be an object")
    _check_keys(value, {"report", "artifacts"}, top_level=False)
    return Location(report=_str(value, "report"), artifacts=_str(value, "artifacts"))


def _parse_hello(data: dict[str, Any]) -> Hello:
    _check_keys(data, {"boot_id", "last_task_id"})
    last = data["last_task_id"]
    if last is not None and not is_valid_task_id(last):
        raise EnvelopeError("last_task_id has wrong shape")
    return Hello(boot_id=_boot_id(data), last_task_id=last, to=data["to"])


def _parse_task(data: dict[str, Any]) -> Task:
    action = data.get("action")
    if not isinstance(action, str) or _ACTION_PATTERN.fullmatch(action) is None:
        raise EnvelopeError("action has wrong shape")
    if action == AI_TASK:
        _check_keys(data, {"task_id", "action", "expires", *_AI_TASK_FIELDS})
        return Task(
            task_id=_task_id(data),
            action=action,
            expires=parse_expires(data["expires"]),
            source=_str(data, "source"),
            instruction_id=_str(data, "instruction_id"),
            spec_id=_str(data, "spec_id"),
            model=_str(data, "model"),
            to=data["to"],
        )
    _check_keys(data, {"task_id", "action", "expires"})
    return Task(
        task_id=_task_id(data),
        action=action,
        expires=parse_expires(data["expires"]),
        to=data["to"],
    )


def _parse_idle(data: dict[str, Any]) -> Idle:
    _check_keys(data, {"expires", "boot_id"})
    return Idle(expires=parse_expires(data["expires"]), boot_id=_boot_id(data), to=data["to"])


def _parse_ack(data: dict[str, Any]) -> Ack:
    status = data.get("status")
    if status == "accepted":
        _check_keys(data, {"task_id", "status"}, frozenset({"versions"}))
        versions = _versions(data["versions"]) if "versions" in data else None
        return Ack(task_id=_task_id(data), status="accepted", versions=versions, to=data["to"])
    if status == "rejected":
        _check_keys(data, {"task_id", "status", "kind", "reason"})
        kind = data["kind"]
        if kind not in ("transient", "permanent"):
            raise EnvelopeError("kind has wrong value")
        return Ack(
            task_id=_task_id(data),
            status="rejected",
            kind=kind,
            reason=_reason(data),
            to=data["to"],
        )
    raise EnvelopeError("status has wrong value")


def _parse_result(data: dict[str, Any]) -> Result:
    _check_keys(
        data,
        {"task_id", "outcome", "summary", "warnings"},
        frozenset({"versions", "location", "reason"}),
    )
    outcome = data["outcome"]
    if outcome not in OUTCOMES:
        raise EnvelopeError("outcome has wrong value")
    summary = data["summary"]
    if not isinstance(summary, str):
        raise EnvelopeError("summary must be a string")
    warnings = data["warnings"]
    if not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings):
        raise EnvelopeError("warnings must be a list of strings")
    return Result(
        task_id=_task_id(data),
        outcome=outcome,
        summary=summary,
        warnings=tuple(warnings),
        versions=_versions(data["versions"]) if "versions" in data else None,
        location=_location(data["location"]) if "location" in data else None,
        reason=_reason(data) if "reason" in data else None,
        to=data["to"],
    )


_PARSERS = {
    "hello": _parse_hello,
    "task": _parse_task,
    "idle": _parse_idle,
    "ack": _parse_ack,
    "result": _parse_result,
}


def parse(content: str) -> Message:
    """投稿をメッセージとして読み込む。形式が正しくなければ :class:`EnvelopeError` とする。"""
    if not content.startswith(PREFIX):
        raise EnvelopeError("missing prefix")
    body = content[len(PREFIX) :]
    if "\n" in body or "\r" in body:
        raise EnvelopeError("message must be a single line")
    if not body.startswith("{"):
        raise EnvelopeError("body must be a JSON object")
    try:
        data = json.loads(
            body, object_pairs_hook=_reject_duplicates, parse_constant=_reject_constant
        )
    except (json.JSONDecodeError, RecursionError) as exc:
        raise EnvelopeError("broken JSON") from exc
    if not isinstance(data, dict):
        raise EnvelopeError("body must be a JSON object")
    version = data.pop("v", None)
    if type(version) is not int or version != VERSION:
        raise EnvelopeError("wrong version")
    kind = data.pop("type", None)
    parser = _PARSERS.get(kind) if isinstance(kind, str) else None
    if parser is None:
        raise EnvelopeError("unknown type")
    if not isinstance(data.get("to"), str):
        raise EnvelopeError("to must be a string")
    return parser(data)


# --- 作成 ---


def _check_task_id(value: str) -> None:
    if not is_valid_task_id(value):
        raise EnvelopeError("task_id has wrong shape")


def _versions_dict(value: Versions) -> dict[str, str]:
    return {"instruction": value.instruction, "spec": value.spec}


def _to_dict(message: Hello | Task | Idle | Ack) -> dict[str, Any]:
    head: dict[str, Any] = {"v": VERSION}
    if isinstance(message, Hello):
        head |= {"type": "hello", "to": message.to}
        body: dict[str, Any] = {"boot_id": message.boot_id, "last_task_id": message.last_task_id}
    elif isinstance(message, Task):
        _check_task_id(message.task_id)
        head |= {"type": "task", "to": message.to}
        body = {"task_id": message.task_id, "action": message.action}
        if message.action == AI_TASK:
            body |= {
                "source": message.source,
                "instruction_id": message.instruction_id,
                "spec_id": message.spec_id,
                "model": message.model,
            }
        body["expires"] = format_expires(message.expires)
    elif isinstance(message, Idle):
        head |= {"type": "idle", "to": message.to}
        body = {"expires": format_expires(message.expires), "boot_id": message.boot_id}
    elif isinstance(message, Ack):
        _check_task_id(message.task_id)
        head |= {"type": "ack", "to": message.to}
        body = {"task_id": message.task_id, "status": message.status}
        if message.status == "rejected":
            body |= {"kind": message.kind, "reason": message.reason}
        if message.versions is not None:
            body["versions"] = _versions_dict(message.versions)
    else:
        raise TypeError(f"unsupported message: {type(message).__name__}")
    return head | body


def _verified(content: str) -> text.Post:
    """作成したメッセージを読み直し、形式が正しいことを確認してから投稿に変換する。"""
    parse(content)
    return text.Post(content)


def encode(message: Hello | Task | Idle | Ack) -> text.Post:
    """AIが作成した文章を含まないメッセージを作成する。``result`` は :func:`encode_result` で。"""
    if isinstance(message, Result):
        raise TypeError("result carries AI text: use encode_result()")
    return _verified(PREFIX + text.board_json(_to_dict(message)))


def encode_result(result: Result, *, summary_limit: int) -> text.Post:
    """``result`` を作成する。

    要約と警告は :mod:`sbx.common.text` で処理する。要約は ``summary_limit`` 文字以内にし、
    投稿全体が2,000文字を超える場合は、要約、警告の順に短くする。
    """
    _check_task_id(result.task_id)
    head: dict[str, Any] = {
        "v": VERSION,
        "type": "result",
        "to": result.to,
        "task_id": result.task_id,
        "outcome": result.outcome,
    }
    tail: dict[str, Any] = {}
    if result.versions is not None:
        tail["versions"] = _versions_dict(result.versions)
    if result.location is not None:
        tail["location"] = {
            "report": result.location.report,
            "artifacts": result.location.artifacts,
        }
    if result.reason is not None:
        tail["reason"] = result.reason

    def render(summary: str, warnings: list[str]) -> str:
        body = head | tail | {"summary": summary, "warnings": warnings}
        return PREFIX + text.board_json(body)

    summary = text.clean(result.summary, summary_limit)
    warnings = [text.sanitize(w) for w in result.warnings]
    return _verified(text.fit(render, summary, warnings))

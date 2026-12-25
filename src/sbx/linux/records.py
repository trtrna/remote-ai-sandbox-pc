"""作業の記録（``/var/lib/supervisor/tasks/<作業ID>.json``）

- 作業ごとに1つのファイルに保存する。状態は ``accepted``、``rejected``、``running``、``done``
- ``ack`` と ``result`` は、同じ内容を再送できるように、投稿する文字列をそのまま保存する
- 一時ファイルに書き込んでから置き換え、書き込みの途中で異常終了しても壊れないようにする
- 作業IDの形式を確認してからパスに使う。シンボリックリンクはたどらない
- 壊れた記録は削除せず、``<作業ID>.broken`` に変更する（:meth:`RecordStore.quarantine`）。
  その作業は処理済みとして扱うが、``ack`` は再送できない

状態の変化::

    （新規）─┬─ accepted ─┬─ running ── done
             │             └──────────── done   （AIの起動前に異常終了した場合）
             ├─ rejected                          （再送しても実行できない理由で拒否した場合）
             └─ done                              （Windowsでの起動、電源オフ）
"""

from __future__ import annotations

import json
import os
import secrets
import stat
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from sbx.common import envelope as env
from sbx.common import gates

FORMAT_VERSION: Final = 1
_SUFFIX: Final = ".json"
_BROKEN_SUFFIX: Final = ".broken"
_TEMP_PREFIX: Final = ".tmp-"
_MAX_RECORD_BYTES: Final = 64 * 1024
_TIME_FORMAT: Final = "%Y-%m-%dT%H:%M:%SZ"

State = Literal["accepted", "rejected", "running", "done"]
_STATES: Final = frozenset({"accepted", "rejected", "running", "done"})
#: 応答する前に ``done`` とする操作（再起動や電源オフの後に、復旧の対象としないため）
_DONE_BEFORE_ACK: Final = frozenset({env.BOOT_WINDOWS, env.SHUTDOWN})


class RecordError(ValueError):
    """記録の形式が正しくないか、許可されていない状態の変更である。"""


def _format_time(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("time must be timezone-aware")
    return value.astimezone(UTC).strftime(_TIME_FORMAT)


def _parse_time(value: str) -> datetime:
    return datetime.strptime(value, _TIME_FORMAT).replace(tzinfo=UTC)


@dataclass(frozen=True)
class TaskRecord:
    """1つの作業の記録。作成時と変更時に、形式と状態の変化を確認する。"""

    task_id: str
    action: str
    state: State
    ack_post: str
    started_at: datetime | None = None
    result_post: str | None = None
    result_posted: bool = False

    def __post_init__(self) -> None:
        if not env.is_valid_task_id(self.task_id):
            raise RecordError("task_id has wrong shape")
        if self.state not in _STATES:
            raise RecordError("unknown state")
        ack = self.ack  # 形式と作業IDを確認する
        if self.state == "rejected":
            if ack.status != "rejected" or ack.kind != "permanent":
                raise RecordError("rejected record needs a permanent rejection")
        elif ack.status != "accepted":
            raise RecordError(f"{self.state} record needs an accepted ack")
        if self.state in ("accepted", "running") and self.action != env.AI_TASK:
            raise RecordError("only ai_task uses accepted and running")
        if (self.state == "running") != (self.started_at is not None):
            raise RecordError("started_at is set only while running")
        if self.result_post is not None:
            if self.state != "done":
                raise RecordError("result is kept only when done")
            self.result  # noqa: B018  形式と作業IDを確認する
        if self.result_posted and self.result_post is None:
            raise RecordError("cannot be posted without a result")

    # --- 内容 ---

    @property
    def ack(self) -> env.Ack:
        try:
            message = env.parse(self.ack_post)
        except env.EnvelopeError as exc:
            raise RecordError("stored ack is broken") from exc
        if not isinstance(message, env.Ack) or message.task_id != self.task_id:
            raise RecordError("stored ack does not match")
        return message

    @property
    def result(self) -> env.Result | None:
        if self.result_post is None:
            return None
        try:
            message = env.parse(self.result_post)
        except env.EnvelopeError as exc:
            raise RecordError("stored result is broken") from exc
        if not isinstance(message, env.Result) or message.task_id != self.task_id:
            raise RecordError("stored result does not match")
        return message

    @property
    def needs_result_post(self) -> bool:
        """``result`` をまだ送信できていない（次の起動時に再送する）。"""
        return self.state == "done" and self.result_post is not None and not self.result_posted

    # --- 作成 ---

    @classmethod
    def accepted(cls, task: env.Task, ack: env.Ack) -> TaskRecord:
        """AIの作業を受け付けた。``ack`` を送る前に保存する。"""
        return cls._new(task, ack, "accepted")

    @classmethod
    def rejected(cls, task: env.Task, ack: env.Ack) -> TaskRecord:
        """再送しても実行できない理由で拒否した。``ack`` を送る前に保存する。"""
        return cls._new(task, ack, "rejected")

    @classmethod
    def done_without_result(cls, task: env.Task, ack: env.Ack) -> TaskRecord:
        """Windowsでの起動または電源オフを受け付けた。``ack`` を送る前に保存する。"""
        if task.action not in _DONE_BEFORE_ACK:
            raise RecordError("only boot_windows and shutdown are done before ack")
        return cls._new(task, ack, "done")

    @classmethod
    def _new(cls, task: env.Task, ack: env.Ack, state: State) -> TaskRecord:
        if ack.task_id != task.task_id:
            raise RecordError("ack is for another task")
        try:
            ack_post = env.encode(ack).content
        except env.EnvelopeError as exc:
            raise RecordError("ack has wrong shape") from exc
        return cls(task_id=task.task_id, action=task.action, state=state, ack_post=ack_post)

    # --- 状態の変更 ---

    def to_running(self, now: datetime) -> TaskRecord:
        """``ai-task.service`` を起動する直前の状態にする。"""
        if self.state != "accepted":
            raise RecordError(f"cannot run from {self.state}")
        if now.tzinfo is None:
            raise ValueError("time must be timezone-aware")
        return replace(self, state="running", started_at=now.astimezone(UTC).replace(microsecond=0))

    def to_done(self, result: env.Result, *, summary_limit: int) -> TaskRecord:
        """``result`` を送る前の状態にする。AIが作成した文章は ``encode_result`` で処理する。"""
        if self.state not in ("accepted", "running"):
            raise RecordError(f"cannot finish from {self.state}")
        if result.task_id != self.task_id:
            raise RecordError("result is for another task")
        try:
            post = env.encode_result(result, summary_limit=summary_limit).content
        except env.EnvelopeError as exc:
            raise RecordError("result has wrong shape") from exc
        return replace(self, state="done", started_at=None, result_post=post, result_posted=False)

    def mark_result_posted(self) -> TaskRecord:
        if not self.needs_result_post:
            raise RecordError("no result waiting to be posted")
        return replace(self, result_posted=True)

    # --- JSON ----------------------------------------------------------------

    def to_json(self) -> dict[str, Any]:
        return {
            "v": FORMAT_VERSION,
            "task_id": self.task_id,
            "action": self.action,
            "state": self.state,
            "ack": self.ack_post,
            "started_at": _format_time(self.started_at) if self.started_at else None,
            "result": self.result_post,
            "result_posted": self.result_posted,
        }

    @classmethod
    def from_json(cls, data: Any) -> TaskRecord:
        if not isinstance(data, dict) or data.get("v") != FORMAT_VERSION:
            raise RecordError("unknown record format")
        expected = {
            "v",
            "task_id",
            "action",
            "state",
            "ack",
            "started_at",
            "result",
            "result_posted",
        }
        if set(data) != expected:
            raise RecordError("record has wrong keys")
        started = data["started_at"]
        result = data["result"]
        if started is not None and not isinstance(started, str):
            raise RecordError("started_at has wrong type")
        if result is not None and not isinstance(result, str):
            raise RecordError("result has wrong type")
        try:
            return cls(
                task_id=_expect(data, "task_id", str),
                action=_expect(data, "action", str),
                state=_expect(data, "state", str),  # type: ignore[arg-type]
                ack_post=_expect(data, "ack", str),
                started_at=None if started is None else _parse_time(started),
                result_post=result,
                result_posted=_expect(data, "result_posted", bool),
            )
        except ValueError as exc:
            if isinstance(exc, RecordError):
                raise
            raise RecordError("record has wrong values") from exc


def _expect(data: dict[str, Any], key: str, kind: type) -> Any:
    value = data[key]
    if type(value) is not kind:
        raise RecordError(f"{key} has wrong type")
    return value


@dataclass(frozen=True)
class Sweep:
    #: 読み込めた記録（作業IDの順）
    records: list[TaskRecord]
    #: 壊れていたため、別の名前に変更した記録の作業ID（作業IDの順）
    quarantined: list[str]


class RecordStore:
    """作業の記録の保存場所（``/var/lib/supervisor/tasks/``）"""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _path(self, task_id: str) -> Path:
        if not env.is_valid_task_id(task_id):
            raise RecordError("task_id has wrong shape")
        return self.directory / f"{task_id}{_SUFFIX}"

    def load(self, task_id: str) -> TaskRecord | None:
        path = self._path(task_id)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return None
        except OSError as exc:  # シンボリックリンク（ELOOP）など
            raise RecordError(f"cannot open record: {exc.strerror}") from exc
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise RecordError("record is not a regular file")
            raw = handle.read(_MAX_RECORD_BYTES + 1)
        if len(raw) > _MAX_RECORD_BYTES:
            raise RecordError("record is too large")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RecordError("record is not valid JSON") from exc
        record = TaskRecord.from_json(data)
        if record.task_id != task_id:
            raise RecordError("record belongs to another task")
        return record

    def save(self, record: TaskRecord) -> None:
        path = self._path(record.task_id)
        body = json.dumps(record.to_json(), ensure_ascii=False, separators=(",", ":"))
        temp = self.directory / f"{_TEMP_PREFIX}{record.task_id}-{secrets.token_hex(4)}"
        fd = os.open(
            temp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(body.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        self._fsync_directory()

    def _record_ids(self) -> list[str]:
        """``<作業ID>.json`` という名前のファイルの作業IDを、順番に並べて返す。"""
        ids = []
        for entry in self.directory.iterdir():
            name = entry.name
            if name.endswith(_SUFFIX) and env.is_valid_task_id(name[: -len(_SUFFIX)]):
                ids.append(name[: -len(_SUFFIX)])
        return sorted(ids)

    def task_ids(self) -> list[str]:
        """記録がある作業IDを、順番に並べて返す。壊れているかどうかは確認しない。"""
        return self._record_ids()

    def all(self) -> list[TaskRecord]:
        """すべての記録を作業IDの順に返す。一時ファイルや、名前の形式が異なるファイルは含まない。

        壊れた記録があれば :class:`RecordError` とする。壊れた記録を除いて続ける場合は、
        :meth:`sweep` を使う。
        """
        out = []
        for task_id in self._record_ids():
            record = self.load(task_id)
            if record is not None:
                out.append(record)
        return out

    def sweep(self) -> Sweep:
        """すべての記録を読み込み、壊れたものは別の名前に変更する（起動時の復旧に使う）。"""
        records: list[TaskRecord] = []
        quarantined: list[str] = []
        for task_id in self._record_ids():
            try:
                record = self.load(task_id)
            except RecordError:
                self.quarantine(task_id)
                quarantined.append(task_id)
                continue
            if record is not None:
                records.append(record)
        return Sweep(records=records, quarantined=quarantined)

    def quarantine(self, task_id: str) -> Path:
        """壊れた記録を ``<作業ID>.broken`` に変更する。シンボリックリンクはたどらない。

        同じ名前のファイルがあれば上書きせず、``<作業ID>.broken-<乱数>`` とする。
        """
        source = self._path(task_id)
        target = self.directory / f"{task_id}{_BROKEN_SUFFIX}"
        while os.path.lexists(target):
            target = self.directory / f"{task_id}{_BROKEN_SUFFIX}-{secrets.token_hex(4)}"
        os.rename(source, target)
        self._fsync_directory()
        return target

    def is_quarantined(self, task_id: str) -> bool:
        """壊れた記録の作業かどうかを返す（処理済みだが、``ack`` は再送できない）。"""
        if not env.is_valid_task_id(task_id):
            raise RecordError("task_id has wrong shape")
        return os.path.lexists(self.directory / f"{task_id}{_BROKEN_SUFFIX}")

    def stored_ack(self, task_id: str) -> env.Ack | gates.ProcessedWithoutAck | None:
        """処理済みの作業であれば、保存済みの ``ack`` を返す。

        名前を変更した壊れた記録の作業は、:data:`~sbx.common.gates.PROCESSED_WITHOUT_ACK` を返す。
        記録が壊れていれば :class:`RecordError` とする（名前の変更と通知は呼び出し元が行う）。
        """
        if self.is_quarantined(task_id):
            return gates.PROCESSED_WITHOUT_ACK
        record = self.load(task_id)
        return None if record is None else record.ack

    def last_task_id(self) -> str | None:
        """最後に処理した作業ID（最も大きいもの）を返す。``hello`` に含める。

        ファイル名だけで判断し、壊れた記録も処理済みとして数える。
        """
        ids = self._record_ids()
        for entry in self.directory.iterdir():
            name = entry.name
            if _BROKEN_SUFFIX in name:
                task_id = name.split(_BROKEN_SUFFIX, 1)[0]
                if env.is_valid_task_id(task_id):
                    ids.append(task_id)
        return max(ids) if ids else None

    def _fsync_directory(self) -> None:
        dir_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def remove_temp_files(self) -> int:
        """異常終了した場合に残った一時ファイルを削除する（起動時の復旧に使う）。"""
        removed = 0
        for entry in self.directory.iterdir():
            if not entry.name.startswith(_TEMP_PREFIX):
                continue
            # Path.is_file(follow_symlinks=…) はPython 3.13以降の機能なので、lstat を使う
            if stat.S_ISREG(entry.lstat().st_mode):
                entry.unlink()
                removed += 1
        return removed

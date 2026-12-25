"""作業の状態と履歴を管理するデータベース（SQLite）

- 読み書きは ``dispatch`` だけが行う。ほかのユーザーが読めるファイルや、シンボリックリンクは使わない
- 認証情報や指示の本文は保存せず、ファイルIDと版だけを保存する
- 指示した利用者と、確認ボタンを押した利用者を内部IDで記録する
- 履歴は ``events``（状態の変化）と ``board_posts``（受信した投稿）に保存する。
  追記だけを許可し、変更と削除はトリガーで禁止する
- 状態の変化は :data:`_MOVES` で許可したものに限る。報告によって変更できるのは、
  報告した機器に対する作業だけとする
- AIが作成した文章は、文字数を制限して専用の列に保存する。状態や権限の判定には使わない
- 同じ作業の ``result`` は、最初の1回だけ反映する。2回目以降は履歴にだけ保存する

状態は ``queued``、``posted``、``accepted``、``awaiting_boot``、``done``、``cancelled`` の6つ。
作業IDは、UTCの日付と、日ごとの連番で作成する。

このモジュールでは許可する状態の変化だけを定義し、変更する時期は :mod:`sbx.pi.dispatch` で決める。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from sbx.common import envelope as env
from sbx.common import text

SCHEMA_VERSION: Final = 1

State = Literal["queued", "posted", "accepted", "awaiting_boot", "done", "cancelled"]
STATES: Final = ("queued", "posted", "accepted", "awaiting_boot", "done", "cancelled")
FINAL_STATES: Final = frozenset({"done", "cancelled"})
ActorKind = Literal["person", "dispatch", "linux", "windows"]

#: 取り消しの理由と、取り消すことができる主体
CANCEL_REASONS: Final[dict[str, ActorKind]] = {
    "user": "person",  # /cancel
    "permanent": "linux",  # ack（rejected、permanent）
    "too_many_rejections": "dispatch",  # 一時的な理由による拒否が、設定した回数に達した
    "queue_expired": "dispatch",  # 予約の期限切れ
    "no_response": "dispatch",  # 応答がない
    "boot_expired": "dispatch",  # Windowsの起動報告がない
    "boot_windows": "dispatch",  # Windowsでの起動が指示されたため、AIの作業を取り消した
    "limit": "dispatch",  # AIの利用上限に達した
    # 電源オフの指示に、期限内に応答がなかった
    "expired": "dispatch",
}

#: 投稿の文字数の上限。設定した上限に加えて、データベースの制約でも確認する
_POST_LIMIT: Final = text.POST_LIMIT
_INTERNAL_ID: Final = re.compile(r"[a-z][a-z0-9_-]{0,31}", re.ASCII)
_TIME_FORMAT: Final = "%Y-%m-%dT%H:%M:%SZ"
_MAX_DAILY_NUMBER: Final = 9999


class StateError(RuntimeError):
    """データベースを開けないか、設定が異なるか、作業IDの連番が上限に達した。"""


class TransitionError(StateError):
    """許可されていない状態の変化か、変更する権限がない。"""


# --- 設定 ---


@dataclass(frozen=True)
class ResultLimits:
    """``result`` から保存する文章の文字数と件数の上限"""

    summary_chars: int
    max_warning_chars: int
    max_warnings: int
    #: ファイルの版と保存先のID
    max_reference_chars: int


def parse_result_limits(data: dict[str, Any]) -> ResultLimits:
    """``dispatch.toml`` の ``[limits]`` を読み込む。"""
    section = data.get("limits")
    if not isinstance(section, dict):
        raise StateError("[limits] is missing")

    def number(key: str) -> int:
        value = section.get(key)
        if type(value) is not int or not 1 <= value <= _POST_LIMIT:
            raise StateError(f"limits.{key} must be an integer from 1 to {_POST_LIMIT}")
        return value

    return ResultLimits(
        summary_chars=number("summary_chars"),
        max_warning_chars=number("max_warning_chars"),
        max_warnings=number("max_warnings"),
        max_reference_chars=number("max_reference_chars"),
    )


# --- 値 ---


def _format_time(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("time must be timezone-aware")
    return value.astimezone(UTC).strftime(_TIME_FORMAT)


def _parse_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.strptime(value, _TIME_FORMAT).replace(tzinfo=UTC)


def is_internal_id(value: object) -> bool:
    """内部IDの形式かどうかを返す（英小文字で始まる英小文字・数字・``_``・``-``、32文字以内）。"""
    return isinstance(value, str) and _INTERNAL_ID.fullmatch(value) is not None


def _check_internal_id(value: str) -> str:
    if not is_internal_id(value):
        raise ValueError("internal id has wrong shape (use the id from the people table)")
    return value


@dataclass(frozen=True)
class Actor:
    """状態を変更した主体。``person`` は利用者の内部ID、``linux`` は投稿のIDを含む。"""

    kind: ActorKind
    id: str | None = None

    @classmethod
    def person(cls, internal_id: str) -> Actor:
        return cls("person", _check_internal_id(internal_id))

    @classmethod
    def dispatch(cls) -> Actor:
        return cls("dispatch")

    @classmethod
    def linux(cls, message_id: int) -> Actor:
        """``supervisor`` のBotの投稿（送信元を確認済み）"""
        return cls("linux", str(int(message_id)))

    @classmethod
    def windows(cls) -> Actor:
        """Windowsの起動報告（条件を確認済み）"""
        return cls("windows")


@dataclass(frozen=True)
class NewTask:
    action: str
    requested_by: str
    source: str | None = None
    instruction_id: str | None = None
    spec_id: str | None = None
    model: str | None = None
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None

    @classmethod
    def ai_task(
        cls, *, requested_by: str, source: str, instruction_id: str, spec_id: str, model: str
    ) -> NewTask:
        return cls(
            action=env.AI_TASK,
            requested_by=_check_internal_id(requested_by),
            source=source,
            instruction_id=instruction_id,
            spec_id=spec_id,
            model=model,
        )

    @classmethod
    def confirmed(
        cls, action: str, *, requested_by: str, confirmed_by: str, confirmed_at: datetime
    ) -> NewTask:
        """確認ボタンが必要な操作（Windowsでの起動、電源オフ）"""
        if action not in (env.BOOT_WINDOWS, env.SHUTDOWN):
            raise ValueError("only boot_windows and shutdown are confirmed")
        return cls(
            action=action,
            requested_by=_check_internal_id(requested_by),
            confirmed_by=_check_internal_id(confirmed_by),
            confirmed_at=confirmed_at,
        )


@dataclass(frozen=True)
class TaskRow:
    task_id: str
    action: str
    target: str
    state: State
    requested_by: str
    created_at: datetime
    cancel_reason: str | None = None
    source: str | None = None
    instruction_id: str | None = None
    spec_id: str | None = None
    model: str | None = None
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None
    #: 最後に送った指示の有効期限
    expires: datetime | None = None
    #: 一時的な理由で拒否された回数
    rejections: int = 0
    awaiting_boot_at: datetime | None = None
    versions: env.Versions | None = None
    outcome: str | None = None
    result_reason: str | None = None
    summary: str | None = None
    warnings: tuple[str, ...] = field(default_factory=tuple)
    location: env.Location | None = None
    #: 反映した ``result`` の投稿のID
    result_message_id: str | None = None


@dataclass(frozen=True)
class Event:
    id: int
    at: datetime
    task_id: str | None
    kind: str
    from_state: str | None
    to_state: str | None
    actor_kind: str
    actor_id: str | None
    reason: str | None


@dataclass(frozen=True)
class BoardPost:
    id: int
    received_at: datetime
    message_id: int
    author_id: int
    webhook_id: int | None
    content: str


# --- テーブル ---


def _in(values: Any) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


_SCHEMA: Final = f"""
CREATE TABLE tasks (
    task_id TEXT PRIMARY KEY
        CHECK (task_id GLOB 't-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9][0-9][0-9][0-9]'),
    action TEXT NOT NULL CHECK (action IN {_in(sorted(env.ACTIONS))}),
    target TEXT NOT NULL CHECK (target IN ('linux')),
    state TEXT NOT NULL CHECK (state IN {_in(STATES)}),
    cancel_reason TEXT CHECK (cancel_reason IN {_in(CANCEL_REASONS)}),
    source TEXT CHECK (length(source) <= {_POST_LIMIT}),
    instruction_id TEXT CHECK (length(instruction_id) <= {_POST_LIMIT}),
    spec_id TEXT CHECK (length(spec_id) <= {_POST_LIMIT}),
    model TEXT CHECK (length(model) <= {_POST_LIMIT}),
    requested_by TEXT NOT NULL CHECK (length(requested_by) BETWEEN 1 AND 32),
    confirmed_by TEXT CHECK (length(confirmed_by) BETWEEN 1 AND 32),
    confirmed_at TEXT,
    created_at TEXT NOT NULL,
    expires TEXT,
    rejections INTEGER NOT NULL DEFAULT 0 CHECK (rejections >= 0),
    awaiting_boot_at TEXT,
    version_instruction TEXT CHECK (length(version_instruction) <= {_POST_LIMIT}),
    version_spec TEXT CHECK (length(version_spec) <= {_POST_LIMIT}),
    outcome TEXT CHECK (outcome IN {_in(sorted(env.OUTCOMES))}),
    result_reason TEXT CHECK (length(result_reason) <= 64),
    summary TEXT CHECK (length(summary) <= {_POST_LIMIT}),
    warnings TEXT CHECK (length(warnings) <= {2 * _POST_LIMIT}),
    location_report TEXT CHECK (length(location_report) <= {_POST_LIMIT}),
    location_artifacts TEXT CHECK (length(location_artifacts) <= {_POST_LIMIT}),
    result_message_id TEXT,
    CHECK ((state = 'cancelled') = (cancel_reason IS NOT NULL)),
    CHECK ((confirmed_by IS NULL) = (confirmed_at IS NULL)),
    CHECK (action = 'ai_task' OR confirmed_by IS NOT NULL),
    CHECK (
        (action = 'ai_task' AND source IS NOT NULL AND instruction_id IS NOT NULL
            AND spec_id IS NOT NULL AND model IS NOT NULL)
        OR (action <> 'ai_task' AND source IS NULL AND instruction_id IS NULL
            AND spec_id IS NULL AND model IS NULL)
    ),
    CHECK ((version_instruction IS NULL) = (version_spec IS NULL)),
    CHECK ((location_report IS NULL) = (location_artifacts IS NULL)),
    CHECK ((outcome IS NULL) = (result_message_id IS NULL))
);

CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    task_id TEXT,
    kind TEXT NOT NULL
        CHECK (kind IN ('created', 'state', 'reposted', 'result', 'result_ignored')),
    from_state TEXT CHECK (from_state IN {_in(STATES)}),
    to_state TEXT CHECK (to_state IN {_in(STATES)}),
    actor_kind TEXT NOT NULL CHECK (actor_kind IN ('person', 'dispatch', 'linux', 'windows')),
    actor_id TEXT,
    reason TEXT CHECK (length(reason) <= 64)
);

CREATE TABLE board_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    webhook_id INTEGER,
    content TEXT NOT NULL
);

CREATE TRIGGER events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events is append only'); END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events is append only'); END;
CREATE TRIGGER board_posts_no_update BEFORE UPDATE ON board_posts
BEGIN SELECT RAISE(ABORT, 'board_posts is append only'); END;
CREATE TRIGGER board_posts_no_delete BEFORE DELETE ON board_posts
BEGIN SELECT RAISE(ABORT, 'board_posts is append only'); END;

PRAGMA user_version = {SCHEMA_VERSION};
"""

#: 許可する状態の変化：（変更前、変更後）→ 変更できる主体と操作の種類
_MOVES: Final[dict[tuple[str, str], dict[ActorKind, frozenset[str]]]] = {
    # 指示を送った
    ("queued", "posted"): {"dispatch": env.ACTIONS},
    # 一時的な理由で拒否されたため、予約に戻す
    ("posted", "queued"): {"linux": env.ACTIONS},
    # ack（accepted）
    ("posted", "accepted"): {"linux": frozenset({env.AI_TASK})},
    ("posted", "awaiting_boot"): {"linux": frozenset({env.BOOT_WINDOWS})},
    ("posted", "done"): {"linux": frozenset({env.SHUTDOWN})},
    # Windowsの起動報告を受け取った
    ("awaiting_boot", "done"): {"windows": frozenset({env.BOOT_WINDOWS})},
    # 取り消した
    ("queued", "cancelled"): {"person": env.ACTIONS, "dispatch": env.ACTIONS},
    ("posted", "cancelled"): {"linux": env.ACTIONS, "dispatch": env.ACTIONS},
    ("accepted", "cancelled"): {"dispatch": env.ACTIONS},
    ("awaiting_boot", "cancelled"): {"dispatch": env.ACTIONS},
}

#: 状態の変更時と ``result`` の反映時に更新する列
_UPDATABLE: Final = frozenset(
    {
        "state",
        "cancel_reason",
        "expires",
        "rejections",
        "awaiting_boot_at",
        "version_instruction",
        "version_spec",
        "outcome",
        "result_reason",
        "summary",
        "warnings",
        "location_report",
        "location_artifacts",
        "result_message_id",
    }
)

#: ``ack`` または ``result`` を待っている状態
_WAITING: Final = frozenset({"posted", "accepted"})

#: ``result`` によって ``done`` に変更できる状態（``ack`` が届かなかった場合は ``posted``）
_RESULT_FROM: Final = frozenset({"posted", "accepted"})


def _private(info: os.stat_result) -> bool:
    return info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) & 0o077 == 0


# --- 本体 ---


class StateStore:
    def __init__(self, path: Path, connection: sqlite3.Connection, limits: ResultLimits) -> None:
        self.path = path
        self.connection = connection
        self.limits = limits
        #: 履歴を追加するたびに呼び出す関数（状態の変化を ``frontend`` に知らせるために使う）
        self.on_event: Callable[[], None] | None = None

    @classmethod
    def open(cls, path: Path, *, limits: ResultLimits) -> StateStore:
        """データベースを開く。なければ0600の権限で作成する。安全でない保存場所の場合はエラーとする。"""
        try:
            parent = os.lstat(path.parent)
        except OSError as exc:
            raise StateError(f"cannot read {path.parent}") from exc
        if not stat.S_ISDIR(parent.st_mode) or not _private(parent):
            raise StateError(f"{path.parent} must be a directory only dispatch can use")
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except OSError as exc:
            raise StateError(f"cannot open {path}") from exc
        try:
            info = os.fstat(fd)
        finally:
            os.close(fd)
        if not stat.S_ISREG(info.st_mode) or not _private(info):
            raise StateError(f"{path} must be a file only dispatch can use")

        connection = sqlite3.connect(path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            # INSERT OR REPLACE による履歴の置き換えも、トリガーで禁止する
            connection.execute("PRAGMA recursive_triggers = ON")
            connection.execute("PRAGMA synchronous = FULL")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                connection.executescript(_SCHEMA)
            elif version != SCHEMA_VERSION:
                raise StateError(f"unknown schema version: {version}")
        except BaseException:
            connection.close()
            raise
        return cls(path, connection, limits)

    def close(self) -> None:
        self.connection.close()

    def columns(self, table: str) -> list[str]:
        if table not in ("tasks", "events", "board_posts"):
            raise ValueError("unknown table")
        return [row[1] for row in self.connection.execute(f"PRAGMA table_info({table})")]

    # --- 作業IDと作業 ---

    def new_task_id(self, now: datetime) -> str:
        """``t-<UTCの日付>-<日ごとの連番>`` の形式で作業IDを作成する。"""
        prefix = f"t-{now.astimezone(UTC):%Y%m%d}-"
        row = self.connection.execute(
            "SELECT max(task_id) FROM tasks WHERE substr(task_id, 1, 11) = ?", (prefix,)
        ).fetchone()
        number = 1 if row[0] is None else int(row[0][len(prefix) :]) + 1
        if number > _MAX_DAILY_NUMBER:
            raise StateError("no task_id left for today")
        return f"{prefix}{number:04d}"

    def create_task(self, task: NewTask, *, now: datetime) -> TaskRow:
        """作業を予約する（``queued``）。"""
        with self.connection:
            task_id = self.new_task_id(now)
            self.connection.execute(
                "INSERT INTO tasks (task_id, action, target, state, requested_by, created_at, "
                "source, instruction_id, spec_id, model, confirmed_by, confirmed_at) "
                "VALUES (?, ?, 'linux', 'queued', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    task.action,
                    task.requested_by,
                    _format_time(now),
                    task.source,
                    task.instruction_id,
                    task.spec_id,
                    task.model,
                    task.confirmed_by,
                    None if task.confirmed_at is None else _format_time(task.confirmed_at),
                ),
            )
            self._event(
                now, task_id, "created", None, "queued", Actor.person(task.requested_by), None
            )
        row = self.get(task_id)
        assert row is not None  # noqa: S101
        return row

    def get(self, task_id: str) -> TaskRow | None:
        self.connection.row_factory = sqlite3.Row
        try:
            row = self.connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        finally:
            self.connection.row_factory = None
        return None if row is None else _task_row(row)

    # --- 状態の変更 ---

    def transition(
        self,
        task_id: str,
        to: str,
        actor: Actor,
        *,
        now: datetime,
        reason: str | None = None,
        expires: datetime | None = None,
        versions: env.Versions | None = None,
    ) -> TaskRow:
        """状態を変更する。許可されていなければ :class:`TransitionError` とし、何も変更しない。"""
        with self.connection:
            row = self.get(task_id)
            if row is None:
                raise TransitionError(f"no such task: {task_id}")
            self._check_move(row, to, actor, reason)
            updates: dict[str, object] = {"state": to}
            if to == "cancelled":
                updates["cancel_reason"] = reason
            if to == "posted":
                if expires is None:
                    raise TransitionError("posting needs expires")
                updates["expires"] = _format_time(expires)
            if (row.state, to) == ("posted", "queued"):
                updates["rejections"] = row.rejections + 1
            if to == "awaiting_boot":
                updates["awaiting_boot_at"] = _format_time(now)
            if versions is not None:
                updates["version_instruction"] = self._reference(versions.instruction)
                updates["version_spec"] = self._reference(versions.spec)
            self._update(task_id, updates)
            self._event(now, task_id, "state", row.state, to, actor, reason)
        moved = self.get(task_id)
        assert moved is not None  # noqa: S101
        return moved

    def _check_move(self, row: TaskRow, to: str, actor: Actor, reason: str | None) -> None:
        if row.state in FINAL_STATES:
            raise TransitionError(f"{row.task_id} is already {row.state}")
        allowed = _MOVES.get((row.state, to), {})
        if row.action not in allowed.get(actor.kind, frozenset()):
            raise TransitionError(f"{actor.kind} cannot move {row.action} from {row.state} to {to}")
        # supervisor のBotの投稿で変更できるのは、作業用Linuxに対する作業だけ
        if actor.kind == "linux" and row.target != "linux":
            raise TransitionError("the linux board can change only tasks for linux")
        if to == "cancelled":
            if reason is None or CANCEL_REASONS.get(reason) != actor.kind:
                raise TransitionError(f"{actor.kind} cannot cancel for {reason}")
        elif reason is not None:
            raise TransitionError("only cancelling takes a reason")

    def repost(self, task_id: str, *, expires: datetime, now: datetime) -> TaskRow:
        """応答を待っている作業を、同じ作業IDと新しい有効期限で再送する状態にする。

        ``hello`` を受け取ったときに使う。電源オフの指示は再送しない。
        """
        with self.connection:
            row = self.get(task_id)
            if row is None:
                raise TransitionError(f"no such task: {task_id}")
            if row.state not in _WAITING or row.action == env.SHUTDOWN:
                raise TransitionError(f"cannot repost {row.action} in {row.state}")
            self._update(task_id, {"expires": _format_time(expires)})
            self._event(now, task_id, "reposted", row.state, row.state, Actor.dispatch(), None)
        moved = self.get(task_id)
        assert moved is not None  # noqa: S101
        return moved

    def last_activity(self, task_id: str) -> datetime | None:
        """最後に指示を送った時刻と、応答によって状態が変わった時刻のうち、新しいほうを返す。"""
        row = self.connection.execute(
            "SELECT max(at) FROM events WHERE task_id = ? AND kind IN ('state', 'reposted')",
            (task_id,),
        ).fetchone()
        return _parse_time(row[0])

    def tasks(self, states: tuple[str, ...]) -> list[TaskRow]:
        """指定した状態の作業を、予約した順に返す。"""
        unknown = set(states) - set(STATES)
        if unknown:
            raise ValueError(f"unknown state: {', '.join(sorted(unknown))}")
        marks = ", ".join("?" for _ in states)
        ids = self.connection.execute(
            f"SELECT task_id FROM tasks WHERE state IN ({marks}) ORDER BY task_id",  # noqa: S608
            states,
        ).fetchall()
        rows = [self.get(task_id) for (task_id,) in ids]
        return [r for r in rows if r is not None]

    # --- result ---

    def apply_result(self, result: env.Result, actor: Actor, *, now: datetime) -> bool:
        """``result`` を反映する。2回目以降や反映できない状態なら、履歴にだけ保存して偽を返す。"""
        if actor.kind != "linux":
            raise TransitionError("result comes only from the linux board")
        with self.connection:
            row = self.get(result.task_id)
            usable = (
                row is not None
                and row.target == "linux"
                and row.action == env.AI_TASK
                and row.state in _RESULT_FROM
                and row.outcome is None
            )
            if row is None or not usable:
                state = None if row is None else row.state
                self._event(now, result.task_id, "result_ignored", state, state, actor, None)
                return False
            limits = self.limits
            warnings = [
                text.clean(w, limits.max_warning_chars)
                for w in result.warnings[: limits.max_warnings]
            ]
            updates: dict[str, object] = {
                "state": "done",
                "outcome": result.outcome,
                "result_reason": result.reason,
                "summary": text.clean(result.summary, limits.summary_chars),
                "warnings": json.dumps(warnings, ensure_ascii=False, separators=(",", ":")),
                "result_message_id": actor.id,
            }
            if result.location is not None:
                updates["location_report"] = self._reference(result.location.report)
                updates["location_artifacts"] = self._reference(result.location.artifacts)
            if result.versions is not None:
                updates["version_instruction"] = self._reference(result.versions.instruction)
                updates["version_spec"] = self._reference(result.versions.spec)
            self._update(result.task_id, updates)
            self._event(now, result.task_id, "result", row.state, "done", actor, None)
        return True

    def _reference(self, value: str) -> str:
        return text.clean(value, self.limits.max_reference_chars)

    # --- 受信した投稿 ---

    def record_board_post(
        self,
        *,
        message_id: int,
        author_id: int,
        webhook_id: int | None,
        content: str,
        now: datetime,
    ) -> None:
        """受信した投稿を、そのまま履歴に保存する。"""
        with self.connection:
            self.connection.execute(
                "INSERT INTO board_posts (received_at, message_id, author_id, webhook_id, content) "
                "VALUES (?, ?, ?, ?, ?)",
                (_format_time(now), message_id, author_id, webhook_id, content),
            )

    # --- 履歴の読み込み ---

    def events(self, task_id: str) -> list[Event]:
        rows = self.connection.execute(
            "SELECT id, at, task_id, kind, from_state, to_state, actor_kind, actor_id, reason "
            "FROM events WHERE task_id = ? ORDER BY id",
            (task_id,),
        ).fetchall()
        return [
            Event(r[0], _parse_time(r[1]), r[2], r[3], r[4], r[5], r[6], r[7], r[8])  # type: ignore[arg-type]
            for r in rows
        ]

    def last_board_message_id(self) -> int | None:
        """最後に受信した投稿のメッセージIDを返す（起動時に、続きから読み込むために使う）。"""
        row = self.connection.execute("SELECT max(message_id) FROM board_posts").fetchone()
        return None if row[0] is None else int(row[0])

    def last_event_id(self) -> int:
        row = self.connection.execute("SELECT max(id) FROM events").fetchone()
        return 0 if row[0] is None else int(row[0])

    def finished_since(self, after: int, *, limit: int) -> list[tuple[int, TaskRow]]:
        """``after`` より後に終了または取り消した作業を、古い順に返す。

        利用者への通知に使う。番号は履歴の ``id``。
        """
        rows = self.connection.execute(
            "SELECT id, task_id FROM events WHERE id > ? AND kind IN ('state', 'result') "
            "AND to_state IN ('done', 'cancelled') ORDER BY id LIMIT ?",
            (after, limit),
        ).fetchall()
        found = [(int(event_id), self.get(task_id)) for event_id, task_id in rows]
        return [(event_id, row) for event_id, row in found if row is not None]

    def recent_finished(self, count: int) -> list[TaskRow]:
        """最近終了した作業を、新しい順に返す。"""
        rows = self.connection.execute(
            "SELECT task_id FROM events WHERE kind IN ('state', 'result') "
            "AND to_state IN ('done', 'cancelled') "
            "ORDER BY id DESC LIMIT ?",
            (count,),
        ).fetchall()
        found = [self.get(task_id) for (task_id,) in rows]
        return [r for r in found if r is not None]

    def board_posts(self) -> list[BoardPost]:
        rows = self.connection.execute(
            "SELECT id, received_at, message_id, author_id, webhook_id, content "
            "FROM board_posts ORDER BY id"
        ).fetchall()
        return [BoardPost(r[0], _parse_time(r[1]), r[2], r[3], r[4], r[5]) for r in rows]  # type: ignore[arg-type]

    # --- 書き込み ---

    def _update(self, task_id: str, updates: dict[str, object]) -> None:
        # 列の名前はコードで定義したものだけを使う（値は ? で渡す）
        unknown = set(updates) - _UPDATABLE
        if unknown:
            raise ValueError(f"cannot update: {', '.join(sorted(unknown))}")
        columns = ", ".join(f"{name} = ?" for name in updates)
        self.connection.execute(
            f"UPDATE tasks SET {columns} WHERE task_id = ?",  # noqa: S608
            (*updates.values(), task_id),
        )

    def _event(
        self,
        now: datetime,
        task_id: str | None,
        kind: str,
        from_state: str | None,
        to_state: str | None,
        actor: Actor,
        reason: str | None,
    ) -> None:
        self.connection.execute(
            "INSERT INTO events (at, task_id, kind, from_state, to_state, actor_kind, actor_id, "
            "reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (_format_time(now), task_id, kind, from_state, to_state, actor.kind, actor.id, reason),
        )
        if self.on_event is not None:
            self.on_event()


def _task_row(row: sqlite3.Row) -> TaskRow:
    versions = None
    if row["version_instruction"] is not None:
        versions = env.Versions(instruction=row["version_instruction"], spec=row["version_spec"])
    location = None
    if row["location_report"] is not None:
        location = env.Location(report=row["location_report"], artifacts=row["location_artifacts"])
    created_at = _parse_time(row["created_at"])
    assert created_at is not None  # noqa: S101
    return TaskRow(
        task_id=row["task_id"],
        action=row["action"],
        target=row["target"],
        state=row["state"],
        requested_by=row["requested_by"],
        created_at=created_at,
        cancel_reason=row["cancel_reason"],
        source=row["source"],
        instruction_id=row["instruction_id"],
        spec_id=row["spec_id"],
        model=row["model"],
        confirmed_by=row["confirmed_by"],
        confirmed_at=_parse_time(row["confirmed_at"]),
        expires=_parse_time(row["expires"]),
        rejections=row["rejections"],
        awaiting_boot_at=_parse_time(row["awaiting_boot_at"]),
        versions=versions,
        outcome=row["outcome"],
        result_reason=row["result_reason"],
        summary=row["summary"],
        warnings=tuple(json.loads(row["warnings"])) if row["warnings"] else (),
        location=location,
        result_message_id=row["result_message_id"],
    )

"""作業の結果の判定

次の順番で判定する。

1. ``hard_timeout``：サービスの制限時間を超えて強制終了した（``result.json`` は作成されない）
2. ``soft_timeout``：``timeout`` コマンドの終了コードが124
3. ``limit``：``claude.json`` に、設定した文字列（:attr:`OutcomeConfig.limit_markers`）が含まれる
4. ``error``：``result.json`` がないか、形式が正しくない
5. ``done``、``partial``：終了コードが0。報告があれば ``done``、なければ ``partial``
6. ``error``：終了コードが0以外

``stopped`` は ``/shutdown`` の処理で決めるため、ここでは返さない。

一時領域にコピーした成果物だけを読み込み、シンボリックリンクはたどらない。
AIが作成した内容は解釈せず、形式だけを確認する。
"""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path
from typing import Any, Final

from sbx.linux.collect import READ_CHUNK, REPORT_NAME, Verdict
from sbx.linux.config import OutcomeConfig
from sbx.linux.ports import System
from sbx.linux.records import TaskRecord

log = logging.getLogger(__name__)

RESULT_JSON: Final = "result.json"
CLAUDE_JSON: Final = "claude.json"
RESULT_JSON_VERSION: Final = 1
#: ``result.json`` のサイズの上限。超える場合は、形式が正しくないとみなす
MAX_RESULT_JSON_BYTES: Final = 4096
#: ``timeout`` コマンドが、制限時間により終了させた場合の終了コード
TIMEOUT_EXIT_CODE: Final = 124
#: ``RuntimeMaxSec`` を超えて終了した場合の、サービスの ``Result`` の値
SERVICE_RESULT_TIMEOUT: Final = "timeout"

NO_REPORT: Final = "no_report"
AI_EXIT_NONZERO: Final = "ai_exit_nonzero"
NO_RESULT_JSON: Final = "no_result_json"
BROKEN_RESULT_JSON: Final = "broken_result_json"

_READ_FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class _Broken(ValueError):
    pass


def _open_regular(path: Path) -> int | None:
    """リンクをたどらずに開く。なければ ``None``、通常のファイルでなければ :class:`_Broken`。"""
    try:
        fd = os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _Broken(str(exc)) from exc
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise _Broken("not a regular file")
    return fd


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise _Broken("duplicate key")
    return data


def read_exit_code(staged: Path) -> int | None:
    """``result.json`` の終了コード。なければ ``None``、形式が誤っていれば :class:`_Broken`。"""
    fd = _open_regular(staged / RESULT_JSON)
    if fd is None:
        return None
    with os.fdopen(fd, "rb") as handle:
        body = handle.read(MAX_RESULT_JSON_BYTES + 1)
    if len(body) > MAX_RESULT_JSON_BYTES:
        raise _Broken("too large")
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _Broken("not json") from exc
    if not isinstance(data, dict) or set(data) != {"v", "exit_code"}:
        raise _Broken("wrong keys")
    version, code = data["v"], data["exit_code"]
    if type(version) is not int or version != RESULT_JSON_VERSION:
        raise _Broken("wrong version")
    if type(code) is not int or not 0 <= code <= 255:
        raise _Broken("wrong exit code")
    return code


def _has_limit_marker(staged: Path, markers: tuple[str, ...]) -> bool:
    """``claude.json`` に、設定した文字列が含まれるかを調べる。読み込みの境界もまたいで調べる。"""
    if not markers:
        return False
    needles = [m.encode("utf-8") for m in markers]
    overlap = max(len(n) for n in needles) - 1
    try:
        fd = _open_regular(staged / CLAUDE_JSON)
    except _Broken:
        return False
    if fd is None:
        return False
    tail = b""
    with os.fdopen(fd, "rb") as handle:
        while chunk := handle.read(READ_CHUNK):
            window = tail + chunk
            if any(n in window for n in needles):
                return True
            tail = window[-overlap:] if overlap else b""
    return False


def _has_report(staged: Path) -> bool:
    try:
        return stat.S_ISREG((staged / REPORT_NAME).lstat().st_mode)
    except FileNotFoundError:
        return False


class OutcomeJudge:
    """作業の結果を判定する（:data:`sbx.linux.collect.Judge`）。"""

    def __init__(self, *, system: System, config: OutcomeConfig) -> None:
        self.system = system
        self.config = config

    async def __call__(self, record: TaskRecord, staged: Path) -> Verdict:
        if self.system.ai_task_result() == SERVICE_RESULT_TIMEOUT:
            return Verdict(outcome="hard_timeout")

        broken = False
        try:
            code = read_exit_code(staged)
        except _Broken as exc:
            log.warning("result.json of %s is broken: %s", record.task_id, exc)
            code, broken = None, True

        if code == TIMEOUT_EXIT_CODE:
            return Verdict(outcome="soft_timeout")
        if _has_limit_marker(staged, self.config.limit_markers):
            return Verdict(outcome="limit")
        if broken:
            return Verdict(outcome="error", reason=BROKEN_RESULT_JSON)
        if code is None:
            return Verdict(outcome="error", reason=NO_RESULT_JSON)
        if code != 0:
            log.warning("ai task %s exited with %d", record.task_id, code)
            return Verdict(outcome="error", reason=AI_EXIT_NONZERO)
        if _has_report(staged):
            return Verdict(outcome="done")
        return Verdict(outcome="partial", reason=NO_REPORT)

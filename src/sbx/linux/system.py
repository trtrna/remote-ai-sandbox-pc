"""OSの操作（:class:`~sbx.linux.ports.System` の実装）

``systemctl``、``loginctl``、``pgrep`` を実行する。これらを実行するのは、このモジュールだけとする。
シェルを使わず、引数のリストで実行する。

- ``sudo`` は使わず、polkitで許可した操作だけを行う。パスワードの入力は求めない
- コマンドは絶対パスで指定し、設定した制限時間内に終了させる
- 画面のログインは、``seat0`` の利用者のセッションだけを数える（ログイン画面は含めない）
- ``supervisor`` は ``/home`` を参照できないため、空き容量は設定したパスで調べる

状態を確認できない場合は :class:`SystemCommandError` とし、``supervisor`` を終了する。
状態が不明なまま停止中とみなすと、動作中のAIの成果物を処理するおそれがあるため。
終了した場合は、systemdが自動で再起動する。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from sbx.linux.config import SystemConfig
from sbx.linux.ports import PowerError, ServiceStartError

log = logging.getLogger(__name__)

SYSTEMCTL: Final = "/usr/bin/systemctl"
LOGINCTL: Final = "/usr/bin/loginctl"
PGREP: Final = "/usr/bin/pgrep"
BOOT_ID_PATH: Final = Path("/proc/sys/kernel/random/boot_id")

AI_TASK_UNIT: Final = "ai-task.service"
BOOT_WINDOWS_UNIT: Final = "sbx-boot-windows.service"
AI_USER: Final = "ai"
SEAT: Final = "seat0"

#: 停止中とみなす ``ActiveState`` の値
_STOPPED_STATES: Final = frozenset({"inactive", "failed"})
_BOOT_ID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
#: ``loginctl`` のセッションIDの形式。オプションと解釈される値を渡さないために確認する
_SESSION_ID: Final = re.compile(r"[A-Za-z0-9]{1,32}")
#: コマンドに渡す環境変数。出力を英語にし、色とページャーを無効にする
_ENV: Final = {
    "PATH": "/usr/bin:/bin",
    "LC_ALL": "C",
    "SYSTEMD_PAGER": "",
    "SYSTEMD_COLORS": "0",
}


class SystemCommandError(RuntimeError):
    """コマンドを実行できないか、結果を読み取れない。"""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str


Run = Callable[[Sequence[str], float], CommandResult]
RunAsync = Callable[[Sequence[str], float], Awaitable[CommandResult]]


def run_command(argv: Sequence[str], timeout: float) -> CommandResult:
    """シェルを使わずに、引数のリストでコマンドを実行する。"""
    try:
        done = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=_ENV,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemCommandError(f"{argv[0]} failed: {type(exc).__name__}") from exc
    return CommandResult(returncode=done.returncode, stdout=done.stdout)


async def run_command_async(argv: Sequence[str], timeout: float) -> CommandResult:
    """:func:`run_command` の非同期版。実行中も投稿を受信できる。"""
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_ENV,
        )
    except OSError as exc:
        raise SystemCommandError(f"{argv[0]} failed: {type(exc).__name__}") from exc
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise SystemCommandError(f"{argv[0]} took too long") from exc
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        raise
    assert process.returncode is not None  # noqa: S101
    return CommandResult(returncode=process.returncode, stdout=stdout.decode(errors="replace"))


def disk_free(path: Path) -> int:
    """``path`` のあるファイルシステムで、一般ユーザーが利用できる空き容量を返す。"""
    stats = os.statvfs(path)
    return stats.f_bavail * stats.f_frsize


class CommandSystem:
    def __init__(
        self,
        config: SystemConfig,
        *,
        run: Run = run_command,
        run_async: RunAsync = run_command_async,
        boot_id_path: Path = BOOT_ID_PATH,
        disk_free: Callable[[Path], int] = disk_free,
    ) -> None:
        self.config = config
        self._run = run
        self._run_async = run_async
        self.boot_id_path = boot_id_path
        self._disk_free = disk_free

    # --- 状態の確認 ---

    def _query(self, argv: Sequence[str]) -> str:
        result = self._run(argv, self.config.command_timeout.total_seconds())
        value = result.stdout.strip()
        if result.returncode != 0 or not value:
            raise SystemCommandError(f"{' '.join(argv[:3])} gave no answer")
        return value

    def boot_id(self) -> str:
        try:
            value = self.boot_id_path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise SystemCommandError("cannot read boot_id") from exc
        if not _BOOT_ID.fullmatch(value):
            raise SystemCommandError("boot_id has an unexpected form")
        return value

    def _show(self, prop: str) -> str:
        return self._query([SYSTEMCTL, "show", f"--property={prop}", "--value", AI_TASK_UNIT])

    def is_ai_task_active(self) -> bool:
        return self._show("ActiveState") not in _STOPPED_STATES

    def ai_task_result(self) -> str:
        return self._show("Result")

    def has_ai_processes(self) -> bool:
        result = self._run([PGREP, "-u", AI_USER], self.config.command_timeout.total_seconds())
        if result.returncode == 0:
            return True
        if result.returncode == 1:
            return False
        raise SystemCommandError(f"pgrep failed with {result.returncode}")

    def has_seat0_session(self) -> bool:
        timeout = self.config.command_timeout.total_seconds()
        listed = self._run([LOGINCTL, "show-seat", SEAT, "--property=Sessions", "--value"], timeout)
        if listed.returncode != 0:
            raise SystemCommandError("cannot list the sessions of seat0")
        session_ids = listed.stdout.split()
        for session_id in session_ids:
            if not _SESSION_ID.fullmatch(session_id):
                raise SystemCommandError("loginctl gave an unexpected session id")
        for session_id in session_ids:
            shown = self._run(
                [LOGINCTL, "show-session", session_id, "--property=Class", "--value"], timeout
            )
            if shown.returncode != 0:
                # 確認している間にログアウトした
                continue
            if shown.stdout.strip() == "user":
                return True
        return False

    def free_disk_bytes(self) -> int:
        return self._disk_free(self.config.free_disk_path)

    # --- polkitで許可した操作 ---

    async def _operate(self, args: Sequence[str], timeout: float) -> bool:
        argv = [SYSTEMCTL, "--no-ask-password", *args]
        try:
            result = await self._run_async(argv, timeout)
        except SystemCommandError:
            log.exception("systemctl %s did not finish", " ".join(args))
            return False
        if result.returncode != 0:
            log.error("systemctl %s failed with %d", " ".join(args), result.returncode)
            return False
        return True

    async def start_ai_task(self) -> None:
        if not await self._operate(
            ["start", AI_TASK_UNIT], self.config.start_timeout.total_seconds()
        ):
            raise ServiceStartError(f"could not start {AI_TASK_UNIT}")

    async def start_boot_windows(self) -> None:
        if not await self._operate(
            ["start", BOOT_WINDOWS_UNIT], self.config.start_timeout.total_seconds()
        ):
            raise ServiceStartError(f"{BOOT_WINDOWS_UNIT} failed")

    async def power_off(self) -> None:
        if not await self._operate(["poweroff"], self.config.command_timeout.total_seconds()):
            raise PowerError("could not power off")

    async def reboot(self) -> None:
        if not await self._operate(["reboot"], self.config.command_timeout.total_seconds()):
            raise PowerError("could not reboot")

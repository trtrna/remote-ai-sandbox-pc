"""OSの操作のテスト（sbx.linux.system）

コマンドを実行する関数をモックに置き換え、引数と出力の処理を確認する。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple

import pytest

from sbx.linux import system as sy
from sbx.linux.config import SystemConfig
from sbx.linux.ports import PowerError, ServiceStartError

BOOT_ID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"


class Call(NamedTuple):
    argv: tuple[str, ...]
    timeout: float


class FakeRunner:
    """コマンドごとに決めた返事を返す。決めていないコマンドは失敗（rc=1）にする。"""

    def __init__(self, answers: dict[tuple[str, ...], tuple[int, str]] | None = None) -> None:
        self.answers = dict(answers or {})
        self.calls: list[Call] = []

    def __call__(self, argv: Sequence[str], timeout: float) -> sy.CommandResult:
        self.calls.append(Call(tuple(argv), timeout))
        returncode, stdout = self.answers.get(tuple(argv), (1, ""))
        return sy.CommandResult(returncode=returncode, stdout=stdout)

    async def run_async(self, argv: Sequence[str], timeout: float) -> sy.CommandResult:
        return self(argv, timeout)


def config(tmp_path: Path) -> SystemConfig:
    return SystemConfig(
        command_timeout=timedelta(seconds=7),
        start_timeout=timedelta(seconds=90),
        free_disk_path=tmp_path,
    )


def make(tmp_path: Path, runner: FakeRunner, **kwargs: object) -> sy.CommandSystem:
    boot_id = tmp_path / "boot_id"
    boot_id.write_text(BOOT_ID + "\n", encoding="ascii")
    return sy.CommandSystem(
        config(tmp_path),
        run=runner,
        run_async=runner.run_async,
        boot_id_path=boot_id,
        **kwargs,  # type: ignore[arg-type]
    )


SHOW_ACTIVE = (sy.SYSTEMCTL, "show", "--property=ActiveState", "--value", "ai-task.service")
SHOW_RESULT = (sy.SYSTEMCTL, "show", "--property=Result", "--value", "ai-task.service")
SEAT0 = (sy.LOGINCTL, "show-seat", "seat0", "--property=Sessions", "--value")


def session_class(session_id: str) -> tuple[str, ...]:
    return (sy.LOGINCTL, "show-session", session_id, "--property=Class", "--value")


# --- 決まったコマンドだけを、絶対パスで呼ぶ ---------------------------------------------------


def test_commands_are_absolute_paths() -> None:
    for command in (sy.SYSTEMCTL, sy.LOGINCTL, sy.PGREP):
        assert Path(command).is_absolute()


# --- boot_id -----------------------------------------------------------------------------------


def test_boot_id_is_read_from_the_kernel_file(tmp_path: Path) -> None:
    assert make(tmp_path, FakeRunner()).boot_id() == BOOT_ID


def test_broken_boot_id_is_an_error(tmp_path: Path) -> None:
    system = make(tmp_path, FakeRunner())
    system.boot_id_path.write_text("not a boot id\n", encoding="ascii")
    with pytest.raises(sy.SystemCommandError):
        system.boot_id()


# --- ai-task.service の状態 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "active"),
    [
        ("active", True),
        ("activating", True),
        ("deactivating", True),
        ("reloading", True),
        ("inactive", False),
        ("failed", False),
    ],
)
def test_ai_task_is_active_unless_inactive_or_failed(
    tmp_path: Path, state: str, active: bool
) -> None:
    runner = FakeRunner({SHOW_ACTIVE: (0, state + "\n")})
    assert make(tmp_path, runner).is_ai_task_active() is active
    assert runner.calls == [Call(SHOW_ACTIVE, 7.0)]


@pytest.mark.parametrize("answer", [(1, ""), (0, ""), (0, "\n")])
def test_unknown_service_state_is_an_error(tmp_path: Path, answer: tuple[int, str]) -> None:
    """状態が不明なまま停止中とみなすと、動作中のAIの成果物を処理するおそれがある。"""
    with pytest.raises(sy.SystemCommandError):
        make(tmp_path, FakeRunner({SHOW_ACTIVE: answer})).is_ai_task_active()


def test_ai_task_result_is_the_service_result(tmp_path: Path) -> None:
    runner = FakeRunner({SHOW_RESULT: (0, "timeout\n")})
    assert make(tmp_path, runner).ai_task_result() == "timeout"


def test_unknown_ai_task_result_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(sy.SystemCommandError):
        make(tmp_path, FakeRunner({SHOW_RESULT: (1, "")})).ai_task_result()


# --- ai のプロセス --------------------------------------------------------------------------------


@pytest.mark.parametrize(("returncode", "found"), [(0, True), (1, False)])
def test_ai_processes_are_found_with_pgrep(tmp_path: Path, returncode: int, found: bool) -> None:
    argv = (sy.PGREP, "-u", "ai")
    runner = FakeRunner({argv: (returncode, "1234\n" if found else "")})
    assert make(tmp_path, runner).has_ai_processes() is found
    assert runner.calls == [Call(argv, 7.0)]


def test_pgrep_failure_is_an_error(tmp_path: Path) -> None:
    runner = FakeRunner({(sy.PGREP, "-u", "ai"): (2, "")})
    with pytest.raises(sy.SystemCommandError):
        make(tmp_path, runner).has_ai_processes()


# --- seat0 のセッション --------------------------------------------------------------------------


def test_user_session_on_seat0_counts_as_someone_at_the_screen(tmp_path: Path) -> None:
    runner = FakeRunner(
        {
            SEAT0: (0, "c1 3\n"),
            session_class("c1"): (0, "greeter\n"),
            session_class("3"): (0, "user\n"),
        }
    )
    assert make(tmp_path, runner).has_seat0_session() is True


def test_login_screen_alone_is_not_someone_at_the_screen(tmp_path: Path) -> None:
    runner = FakeRunner({SEAT0: (0, "c1\n"), session_class("c1"): (0, "greeter\n")})
    assert make(tmp_path, runner).has_seat0_session() is False


def test_no_session_on_seat0(tmp_path: Path) -> None:
    runner = FakeRunner({SEAT0: (0, "\n")})
    assert make(tmp_path, runner).has_seat0_session() is False
    assert len(runner.calls) == 1


def test_session_that_ended_meanwhile_is_not_counted(tmp_path: Path) -> None:
    runner = FakeRunner({SEAT0: (0, "5\n"), session_class("5"): (1, "")})
    assert make(tmp_path, runner).has_seat0_session() is False


def test_seat0_query_failure_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(sy.SystemCommandError):
        make(tmp_path, FakeRunner({SEAT0: (1, "")})).has_seat0_session()


@pytest.mark.parametrize("session_id", ["-p", "a/b", "1;2", "é"])
def test_strange_session_ids_are_not_passed_to_loginctl(tmp_path: Path, session_id: str) -> None:
    runner = FakeRunner({SEAT0: (0, session_id + "\n")})
    with pytest.raises(sy.SystemCommandError):
        make(tmp_path, runner).has_seat0_session()
    assert len(runner.calls) == 1


# --- 空き容量 ------------------------------------------------------------------------------------


def test_free_disk_is_measured_at_the_configured_path(tmp_path: Path) -> None:
    measured: list[Path] = []

    def disk_free(path: Path) -> int:
        measured.append(path)
        return 123

    system = make(tmp_path, FakeRunner(), disk_free=disk_free)
    assert system.free_disk_bytes() == 123
    assert measured == [tmp_path]


def test_real_disk_free_reads_the_file_system(tmp_path: Path) -> None:
    assert sy.disk_free(tmp_path) > 0


# --- polkit で許した操作 ----------------------------------------------------------------------


START_AI = (sy.SYSTEMCTL, "--no-ask-password", "start", "ai-task.service")
START_BOOT = (sy.SYSTEMCTL, "--no-ask-password", "start", "sbx-boot-windows.service")
POWEROFF = (sy.SYSTEMCTL, "--no-ask-password", "poweroff")
REBOOT = (sy.SYSTEMCTL, "--no-ask-password", "reboot")


@pytest.mark.asyncio
async def test_ai_task_is_started_without_asking_a_password(tmp_path: Path) -> None:
    runner = FakeRunner({START_AI: (0, "")})
    await make(tmp_path, runner).start_ai_task()
    assert runner.calls == [Call(START_AI, 90.0)]


@pytest.mark.asyncio
async def test_failed_start_of_ai_task_is_a_service_start_error(tmp_path: Path) -> None:
    with pytest.raises(ServiceStartError):
        await make(tmp_path, FakeRunner({START_AI: (1, "")})).start_ai_task()


@pytest.mark.asyncio
async def test_boot_windows_service_is_started(tmp_path: Path) -> None:
    runner = FakeRunner({START_BOOT: (0, "")})
    await make(tmp_path, runner).start_boot_windows()
    assert runner.calls == [Call(START_BOOT, 90.0)]


@pytest.mark.asyncio
async def test_failed_boot_windows_service_is_a_service_start_error(tmp_path: Path) -> None:
    """Boot0001 が Windows Boot Manager でなかったなど。

    supervisor は boot_entry_mismatch を返す。
    """
    with pytest.raises(ServiceStartError):
        await make(tmp_path, FakeRunner({START_BOOT: (1, "")})).start_boot_windows()


@pytest.mark.asyncio
async def test_power_off_and_reboot(tmp_path: Path) -> None:
    runner = FakeRunner({POWEROFF: (0, ""), REBOOT: (0, "")})
    system = make(tmp_path, runner)
    await system.power_off()
    await system.reboot()
    assert runner.calls == [Call(POWEROFF, 7.0), Call(REBOOT, 7.0)]


@pytest.mark.asyncio
async def test_power_operations_that_polkit_refuses_are_power_errors(tmp_path: Path) -> None:
    system = make(tmp_path, FakeRunner())
    with pytest.raises(PowerError):
        await system.power_off()
    with pytest.raises(PowerError):
        await system.reboot()


# --- コマンドを実行する関数 ---


def test_run_command_passes_the_argument_list_without_a_shell(tmp_path: Path) -> None:
    marker = tmp_path / "x; touch hacked"
    result = sy.run_command(["/bin/echo", str(marker)], 5)
    assert result == sy.CommandResult(returncode=0, stdout=f"{marker}\n")
    assert not (tmp_path / "hacked").exists()


def test_run_command_reports_a_missing_command_as_an_error(tmp_path: Path) -> None:
    with pytest.raises(sy.SystemCommandError):
        sy.run_command([str(tmp_path / "missing")], 5)


def test_run_command_that_takes_too_long_is_an_error() -> None:
    with pytest.raises(sy.SystemCommandError):
        sy.run_command(["/bin/sleep", "5"], 0.2)


@pytest.mark.asyncio
async def test_run_command_async_returns_the_exit_code() -> None:
    assert await sy.run_command_async(["/bin/sh", "-c", "exit 3"], 5) == sy.CommandResult(
        returncode=3, stdout=""
    )


@pytest.mark.asyncio
async def test_run_command_async_that_takes_too_long_is_an_error() -> None:
    with pytest.raises(sy.SystemCommandError):
        await sy.run_command_async(["/bin/sleep", "5"], 0.2)

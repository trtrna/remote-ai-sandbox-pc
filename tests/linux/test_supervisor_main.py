"""``supervisor`` の起動処理と、作業用Linuxの時計のテスト

各モジュールの組み合わせを、モックを使って確認する。
``run`` は test_supervisor_entry_point.py で確認する。
"""

from __future__ import annotations

import asyncio
import stat
from datetime import UTC, timedelta
from pathlib import Path

import pytest
from fakes import FakeBoard, FakeClock, FakeDrive, FakeSystem
from test_config import example_data

pytest.importorskip("discord")

from sbx.common import envelope as env
from sbx.linux import config as cfg
from sbx.linux import supervisor_main as sm
from sbx.linux.ai_task import AiTaskRunner
from sbx.linux.boot_windows import BootWindowsRunner
from sbx.linux.clock import SystemClock
from sbx.linux.ports import DriveError
from sbx.linux.shutdown import ShutdownRunner
from sbx.linux.supervisor import Supervisor


def configs(tmp_path: Path) -> tuple[cfg.SupervisorConfig, cfg.ServiceConfig]:
    """``/var/lib/supervisor`` に相当する ``state`` は、構築時に作成されている。"""
    (tmp_path / "state").mkdir(mode=0o700, exist_ok=True)
    data = example_data()
    data["paths"] = {
        "records": str(tmp_path / "state" / "tasks"),
        "staging": str(tmp_path / "state" / "staging"),
        "drive_token": str(tmp_path / "state" / "drive-token.json"),
        "inbox": str(tmp_path / "inbox"),
        "outbox": str(tmp_path / "outbox"),
    }
    return cfg.parse_config(data), cfg.parse_service_config(data)


def test_secret_names_and_default_config_follow_the_decision() -> None:
    assert sm.TOKEN_NAME == "discord-board-linux-token"
    assert sm.parse_args([]).config == Path("/etc/supervisor/config.toml")


def test_assemble_connects_every_action_to_its_runner(tmp_path: Path) -> None:
    config, service = configs(tmp_path)
    supervisor = sm.assemble(
        config,
        service,
        board=FakeBoard(),
        system=FakeSystem(),
        clock=FakeClock(),
        drive=FakeDrive(),
    )
    assert isinstance(supervisor, Supervisor)
    assert set(supervisor.handlers) == set(env.ACTIONS)
    assert isinstance(supervisor.handlers[env.AI_TASK], AiTaskRunner)
    assert isinstance(supervisor.handlers[env.BOOT_WINDOWS], BootWindowsRunner)
    assert isinstance(supervisor.handlers[env.SHUTDOWN], ShutdownRunner)
    assert supervisor.store.directory == service.paths.records


def test_assemble_creates_private_state_directories(tmp_path: Path) -> None:
    config, service = configs(tmp_path)
    sm.assemble(
        config,
        service,
        board=FakeBoard(),
        system=FakeSystem(),
        clock=FakeClock(),
        drive=FakeDrive(),
    )
    for path in (service.paths.records, service.paths.staging):
        assert path.is_dir()
        assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_missing_drive_login_does_not_stop_the_supervisor(tmp_path: Path) -> None:
    """更新トークンがない場合も起動する。AIの作業は一時的なエラーとして拒否するが、
    電源オフとWindowsでの起動は利用できる。
    """
    _, service = configs(tmp_path)
    creds = tmp_path / "creds"
    creds.mkdir()
    drive = sm.open_drive(service, environ={"CREDENTIALS_DIRECTORY": str(creds)})
    assert isinstance(drive, sm.UnavailableDrive)


@pytest.mark.asyncio
async def test_unavailable_drive_fails_every_call() -> None:
    drive = sm.UnavailableDrive("fake reason")
    with pytest.raises(DriveError):
        await drive.read("fake-id")
    with pytest.raises(DriveError):
        await drive.find("x", None, folder=True)
    with pytest.raises(DriveError):
        await drive.used_bytes()


# --- 時計 --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_system_clock_is_utc_and_sleeps() -> None:
    clock = SystemClock()
    before = clock.now()
    assert before.tzinfo is UTC
    await asyncio.wait_for(clock.sleep(0.01), 1)
    assert clock.now() - before >= timedelta(0)

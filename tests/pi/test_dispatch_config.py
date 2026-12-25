"""``dispatch`` の設定のテスト（sbx.pi.config）"""

from __future__ import annotations

import copy
import tomllib
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pi_fakes import LINUX_BOT, dispatch_example_text

from sbx.pi import config as cfg

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "dispatch.example.toml"


def example_data() -> dict[str, Any]:
    return tomllib.loads(dispatch_example_text())


CONFIG = cfg.parse_dispatch_config(example_data())


def test_example_config_has_the_queue_values() -> None:
    queue = CONFIG.queue
    assert queue.task_expires == timedelta(minutes=5)
    assert queue.shutdown_expires == timedelta(minutes=2)
    assert queue.queue_ttl == timedelta(hours=24)
    assert queue.no_response == timedelta(minutes=40)
    assert queue.transient_retry_limit == 3
    assert queue.awaiting_boot == timedelta(minutes=15)
    assert CONFIG.linux_board_bot_id == LINUX_BOT
    # 確認ボタンの期限（2分）。dispatch が確かめるので dispatch.toml にも置く
    assert CONFIG.confirm_timeout == timedelta(minutes=2)
    # frontend からの接続口と、状態の表示に含める作業の件数
    assert CONFIG.socket_path == Path("/run/sbx/dispatch.sock")
    assert CONFIG.status_recent == 3
    # Discordへの接続と起動処理
    assert CONFIG.board_channel_id == 777777777777777777
    assert CONFIG.board_catchup_limit == 100
    assert CONFIG.state_path == Path("/var/lib/sbx/state.sqlite3")
    assert CONFIG.people_path == Path("/etc/sbx/people.toml")
    # PCの起動と、Windowsの起動報告
    machine = CONFIG.machine
    assert machine.wol_mac == bytes.fromhex("00005e005301")
    assert (machine.wol_repeat, machine.wol_interval) == (3, timedelta(seconds=2))
    assert (machine.wol_broadcast, machine.wol_port) == ("255.255.255.255", 9)
    assert machine.windows_ip == "192.0.2.10"
    assert (machine.boot_report_host, machine.boot_report_port) == ("0.0.0.0", 8080)  # noqa: S104


def test_placeholder_bot_id_is_refused() -> None:
    with pytest.raises(cfg.ConfigError):
        cfg.parse_dispatch_config(tomllib.loads(EXAMPLE.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("queue", "task_expires_seconds", 0),
        ("queue", "transient_retry_limit", 0),
        ("queue", "queue_ttl_hours", "24"),
        ("queue", "no_response_minutes", True),
        ("discord", "linux_board_bot_id", "12x"),
        ("confirm", "timeout_seconds", 0),
        ("socket", "path", "run/sbx/dispatch.sock"),
        ("status", "recent_finished", 0),
        ("machine", "wol_mac", "00:00:5e:00:53"),
        ("machine", "wol_mac", "<PCの有線LANのMACアドレス>"),
        ("machine", "wol_repeat", 0),
        ("machine", "windows_ip", "windows.local"),
        ("machine", "windows_ip", "<WindowsのIPアドレス>"),
        ("machine", "boot_report_port", 70000),
        ("discord", "board_channel_id", "<連絡用チャンネルのID>"),
        ("board", "catchup_limit", 0),
        ("paths", "state", "state.sqlite3"),
    ],
)
def test_wrong_values_are_refused(section: str, key: str, value: object) -> None:
    data = copy.deepcopy(example_data())
    data[section][key] = value
    with pytest.raises(cfg.ConfigError):
        cfg.parse_dispatch_config(data)

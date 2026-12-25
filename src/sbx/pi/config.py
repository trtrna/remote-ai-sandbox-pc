"""``dispatch`` の設定（``/etc/sbx/dispatch.toml``）

ひな形は ``config/dispatch.example.toml``。期限や回数などの値は設定から読み込み、
コードには直接記述しない。
"""

from __future__ import annotations

import ipaddress
import re
import tomllib
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

from sbx.pi.state import ResultLimits, StateError, parse_result_limits


class ConfigError(ValueError):
    """設定の値が不足しているか、形式が正しくない。"""


@dataclass(frozen=True)
class QueueConfig:
    #: 指示の有効期限（投稿した時刻から）
    task_expires: timedelta
    #: 電源オフの指示の有効期限。過ぎても応答がなければ取り消す
    shutdown_expires: timedelta
    #: 予約した作業の有効期限（予約した時刻から）
    queue_ttl: timedelta
    #: 応答がないと判断するまでの時間（最後に送った時刻か、応答があった時刻から）
    no_response: timedelta
    #: 一時的な理由で拒否された場合に、取り消すまでの回数
    transient_retry_limit: int
    #: Windowsの起動報告を待つ時間
    awaiting_boot: timedelta
    #: 期限を確認する間隔
    check_interval: timedelta


@dataclass(frozen=True)
class MachineConfig:
    """PCの起動と、Windowsの起動報告に使う設定"""

    #: 有線LANのMACアドレス（6バイト）
    wol_mac: bytes
    wol_repeat: int
    wol_interval: timedelta
    wol_broadcast: str
    wol_port: int
    #: 起動報告を受け付けるIPアドレス
    windows_ip: str
    boot_report_host: str
    boot_report_port: int


_MAC: Final = re.compile(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}", re.ASCII)


@dataclass(frozen=True)
class DispatchConfig:
    #: ``supervisor`` のBotのユーザーID。このBotの投稿だけを報告として受け付ける
    linux_board_bot_id: int
    board_channel_id: int
    #: 起動時にさかのぼって読み込む投稿の件数
    board_catchup_limit: int
    state_path: Path
    people_path: Path
    queue: QueueConfig
    #: 確認ボタンの有効期限
    confirm_timeout: timedelta
    limits: ResultLimits
    #: ``frontend`` からの接続口（``/run/sbx/dispatch.sock``）
    socket_path: Path
    #: 状態の表示に含める、終了した作業の件数
    status_recent: int
    machine: MachineConfig


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name)
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] is missing")
    return value


def _positive(section: dict[str, Any], name: str, key: str) -> int:
    value = section.get(key)
    if type(value) is not int or value < 1:
        raise ConfigError(f"{name}.{key} must be a positive integer")
    return value


def _discord_id(section: dict[str, Any], name: str, key: str) -> int:
    value = section.get(key)
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        raise ConfigError(f"{name}.{key} must be a Discord ID written as a string of digits")
    return int(value)


def _ip(section: dict[str, Any], name: str, key: str) -> str:
    value = section.get(key)
    try:
        return str(ipaddress.ip_address(value))  # type: ignore[arg-type]
    except ValueError as exc:
        raise ConfigError(f"{name}.{key} must be an IP address") from exc


def _port(section: dict[str, Any], name: str, key: str) -> int:
    value = _positive(section, name, key)
    if value > 65535:
        raise ConfigError(f"{name}.{key} must be a port number")
    return value


def parse_machine_config(machine: dict[str, Any]) -> MachineConfig:
    mac = machine.get("wol_mac")
    if not isinstance(mac, str) or _MAC.fullmatch(mac) is None:
        raise ConfigError("machine.wol_mac must be a MAC address such as 00:11:22:33:44:55")
    return MachineConfig(
        wol_mac=bytes.fromhex(mac.replace(":", "")),
        wol_repeat=_positive(machine, "machine", "wol_repeat"),
        wol_interval=timedelta(seconds=_positive(machine, "machine", "wol_interval_seconds")),
        wol_broadcast=_ip(machine, "machine", "wol_broadcast"),
        wol_port=_port(machine, "machine", "wol_port"),
        windows_ip=_ip(machine, "machine", "windows_ip"),
        boot_report_host=_ip(machine, "machine", "boot_report_host"),
        boot_report_port=_port(machine, "machine", "boot_report_port"),
    )


def absolute_path(section: dict[str, Any], name: str, key: str) -> Path:
    value = section.get(key)
    if not isinstance(value, str) or not value.startswith("/"):
        raise ConfigError(f"{name}.{key} must be an absolute path")
    return Path(value)


def parse_dispatch_config(data: dict[str, Any]) -> DispatchConfig:
    discord = _section(data, "discord")
    queue = _section(data, "queue")
    confirm = _section(data, "confirm")
    socket = _section(data, "socket")
    status = _section(data, "status")
    machine = _section(data, "machine")
    board = _section(data, "board")
    paths = _section(data, "paths")
    try:
        limits = parse_result_limits(data)
    except StateError as exc:
        raise ConfigError(str(exc)) from exc
    return DispatchConfig(
        linux_board_bot_id=_discord_id(discord, "discord", "linux_board_bot_id"),
        board_channel_id=_discord_id(discord, "discord", "board_channel_id"),
        board_catchup_limit=_positive(board, "board", "catchup_limit"),
        state_path=absolute_path(paths, "paths", "state"),
        people_path=absolute_path(paths, "paths", "people"),
        queue=QueueConfig(
            task_expires=timedelta(seconds=_positive(queue, "queue", "task_expires_seconds")),
            shutdown_expires=timedelta(
                seconds=_positive(queue, "queue", "shutdown_expires_seconds")
            ),
            queue_ttl=timedelta(hours=_positive(queue, "queue", "queue_ttl_hours")),
            no_response=timedelta(minutes=_positive(queue, "queue", "no_response_minutes")),
            transient_retry_limit=_positive(queue, "queue", "transient_retry_limit"),
            awaiting_boot=timedelta(minutes=_positive(queue, "queue", "awaiting_boot_minutes")),
            check_interval=timedelta(seconds=_positive(queue, "queue", "check_seconds")),
        ),
        confirm_timeout=timedelta(seconds=_positive(confirm, "confirm", "timeout_seconds")),
        limits=limits,
        socket_path=absolute_path(socket, "socket", "path"),
        status_recent=_positive(status, "status", "recent_finished"),
        machine=parse_machine_config(machine),
    )


def load_dispatch_config(path: Path) -> DispatchConfig:
    with path.open("rb") as handle:
        return parse_dispatch_config(tomllib.load(handle))

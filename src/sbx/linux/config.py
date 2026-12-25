"""``supervisor`` の設定（``/etc/supervisor/config.toml``）

ひな形は ``config/supervisor.example.toml``。待ち時間や上限などの値は設定から読み込み、
コードには直接記述しない。
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

from sbx.common import envelope as env
from sbx.common import gates, text

_GB: Final = 1_000_000_000
#: お知らせの文面で、作業IDに置き換える部分
TASK_ID_FIELD: Final = "{task_id}"


class ConfigError(ValueError):
    """設定の値が不足しているか、形式が正しくない。"""


@dataclass(frozen=True)
class Timing:
    #: Discordへの接続を待つ時間。過ぎたら電源を切る
    discord_connect_timeout: timedelta
    #: ``hello`` への応答を待つ時間。過ぎたら電源を切る
    hello_reply_timeout: timedelta
    #: 作業の終了後、次の指示を待つ時間。過ぎたら電源を切る
    next_task_timeout: timedelta
    #: ``ai-task.service`` が終了したかを確認する間隔
    service_poll_interval: timedelta


@dataclass(frozen=True)
class Notices:
    """連絡用チャンネルに投稿するお知らせ（``SBX2`` で始まらないため、``dispatch`` は処理しない）"""

    #: 指示がないため、電源を切る場合
    no_instruction: str
    #: 画面にログインしている人がいるため、電源を切らない場合
    seat0_session: str
    #: 壊れた記録を別の名前に変更した場合（``{task_id}`` は作業IDに置き換わる）
    broken_record: str

    def broken(self, *, task_id: str) -> str:
        # 文面に含まれるほかの {} を解釈しないように、str.format は使わない
        return self.broken_record.replace(TASK_ID_FIELD, task_id)


@dataclass(frozen=True)
class CollectConfig:
    """成果物の検査に使う上限"""

    #: 合計サイズ（バイト）
    max_total_bytes: int
    #: ファイル数
    max_files: int
    #: ファイル名の文字数
    max_filename_length: int
    #: 報告の文字数。超えた分は省略する
    max_report_chars: int
    #: 警告1件の文字数
    max_warning_chars: int
    #: 警告の件数
    max_warnings: int
    #: AIのプロセスの終了を待つ時間。過ぎたら成果物を検査せず、エラーとする
    ai_exit_timeout: timedelta


@dataclass(frozen=True)
class OutcomeConfig:
    """結果の判定に使う設定"""

    #: ``claude.json`` にこの文字列が含まれていたら、利用上限に達したと判定する。
    #: 空の場合は判定しない
    limit_markers: tuple[str, ...]


@dataclass(frozen=True)
class DriveConfig:
    """Google Driveへの保存に使う設定"""

    #: 報告を保存するフォルダー（マイドライブの直下）
    reports_folder: str
    #: 成果物を保存するフォルダー（マイドライブの直下に作成し、作業ごとに分ける）
    artifacts_folder: str
    #: 使用量がこの値以上なら警告する（バイト）
    warn_bytes: int


@dataclass(frozen=True)
class SupervisorConfig:
    gates: gates.GateConfig
    timing: Timing
    #: 要約の文字数の上限
    summary_chars: int
    notices: Notices
    collect: CollectConfig
    outcome: OutcomeConfig
    drive: DriveConfig


# --- 読み込み ---


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name)
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] is missing")
    return value


def _get(section: dict[str, Any], name: str, key: str) -> Any:
    if key not in section:
        raise ConfigError(f"{name}.{key} is missing")
    return section[key]


def _int(section: dict[str, Any], name: str, key: str, *, minimum: int) -> int:
    value = _get(section, name, key)
    if type(value) is not int or value < minimum:
        raise ConfigError(f"{name}.{key} must be an integer >= {minimum}")
    return value


def _seconds(section: dict[str, Any], name: str, key: str) -> timedelta:
    return timedelta(seconds=_int(section, name, key, minimum=1))


def _discord_id(section: dict[str, Any], name: str, key: str) -> int:
    value = _get(section, name, key)
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    raise ConfigError(f"{name}.{key} must be a Discord ID written as a string of digits")


def _string_list(section: dict[str, Any], name: str, key: str) -> tuple[str, ...]:
    value = _get(section, name, key)
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{name}.{key} must be a list of strings")
    return tuple(value)


def _strings(section: dict[str, Any], name: str, key: str) -> frozenset[str]:
    return frozenset(_string_list(section, name, key))


def _folder_name(section: dict[str, Any], key: str) -> str:
    value = _get(section, "drive", key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"drive.{key} must be a non-empty string")
    if "/" in value or not value.isprintable():
        raise ConfigError(f"drive.{key} must be a plain folder name")
    return value


def _notice(section: dict[str, Any], key: str) -> str:
    value = _get(section, "notices", key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"notices.{key} must be a non-empty string")
    # Discordは先頭の空白を取り除くため、空白を除いて確認する
    if value.lstrip().startswith(env.PREFIX.strip()):
        raise ConfigError(f"notices.{key} must not look like a board message")
    if text.sanitize(value) != value:
        raise ConfigError(f"notices.{key} has control characters")
    try:
        text.Post(value)
    except ValueError as exc:
        raise ConfigError(f"notices.{key} is too long") from exc
    return value


def parse_config(data: dict[str, Any]) -> SupervisorConfig:
    """設定を読み込む。値の不足や形式の誤りがあれば :class:`ConfigError` とする。"""
    discord = _section(data, "discord")
    timing = _section(data, "timing")
    allowlist = _section(data, "allowlist")
    capacity = _section(data, "capacity")
    limits = _section(data, "limits")
    notices = _section(data, "notices")
    outcome = _section(data, "outcome")
    drive = _section(data, "drive")
    reports_folder = _folder_name(drive, "reports_folder")
    artifacts_folder = _folder_name(drive, "artifacts_folder")
    if reports_folder == artifacts_folder:
        raise ConfigError("drive.reports_folder and drive.artifacts_folder must differ")

    gate_config = gates.GateConfig(
        pi_board_bot_id=_discord_id(discord, "discord", "pi_board_bot_id"),
        expires_skew=timedelta(seconds=_int(timing, "timing", "expires_skew_seconds", minimum=0)),
        instruction_folder_ids=_strings(allowlist, "allowlist", "instruction_folder_ids"),
        spec_folder_ids=_strings(allowlist, "allowlist", "spec_folder_ids"),
        models=_strings(allowlist, "allowlist", "models"),
        min_free_disk_bytes=_int(capacity, "capacity", "min_free_disk_gb", minimum=0) * _GB,
    )
    broken = _notice(notices, "broken_record")
    if TASK_ID_FIELD not in broken:
        raise ConfigError(f"notices.broken_record must contain {TASK_ID_FIELD}")
    try:
        text.Post(broken.replace(TASK_ID_FIELD, "t-00000000-0000"))
    except ValueError as exc:
        raise ConfigError("notices.broken_record is too long") from exc
    return SupervisorConfig(
        gates=gate_config,
        timing=Timing(
            discord_connect_timeout=_seconds(timing, "timing", "discord_connect_timeout_seconds"),
            hello_reply_timeout=_seconds(timing, "timing", "hello_reply_timeout_seconds"),
            next_task_timeout=_seconds(timing, "timing", "next_task_timeout_seconds"),
            service_poll_interval=_seconds(timing, "timing", "service_poll_seconds"),
        ),
        summary_chars=_int(limits, "limits", "summary_chars", minimum=1),
        collect=CollectConfig(
            max_total_bytes=_int(limits, "limits", "max_total_bytes", minimum=1),
            max_files=_int(limits, "limits", "max_files", minimum=1),
            max_filename_length=_int(limits, "limits", "max_filename_length", minimum=1),
            max_report_chars=_int(limits, "limits", "max_report_chars", minimum=1),
            max_warning_chars=_int(limits, "limits", "max_warning_chars", minimum=10),
            max_warnings=_int(limits, "limits", "max_warnings", minimum=1),
            ai_exit_timeout=_seconds(timing, "timing", "ai_exit_timeout_seconds"),
        ),
        notices=Notices(
            no_instruction=_notice(notices, "no_instruction"),
            seat0_session=_notice(notices, "seat0_session"),
            broken_record=broken,
        ),
        outcome=OutcomeConfig(
            limit_markers=_string_list(outcome, "outcome", "limit_markers"),
        ),
        drive=DriveConfig(
            reports_folder=reports_folder,
            artifacts_folder=artifacts_folder,
            warn_bytes=_int(limits, "limits", "drive_warn_bytes", minimum=1),
        ),
    )


def load_config(path: Path) -> SupervisorConfig:
    with path.open("rb") as handle:
        return parse_config(tomllib.load(handle))


# --- 起動時に使う設定 ---


@dataclass(frozen=True)
class PathsConfig:
    """ファイルの保存場所"""

    #: 作業の記録（``tasks/<作業ID>.json``）
    records: Path
    #: 成果物を検査するための一時領域
    staging: Path
    #: Google Driveの更新トークン（書き換わることがあるため、``credentials/`` には置かない）
    drive_token: Path
    inbox: Path
    outbox: Path


@dataclass(frozen=True)
class SystemConfig:
    """OSの操作に使う設定"""

    #: 状態の確認と電源の操作を待つ時間
    command_timeout: timedelta
    #: サービスの起動を待つ時間
    start_timeout: timedelta
    #: 空き容量を調べるパス（``/home`` と同じファイルシステム）
    free_disk_path: Path


@dataclass(frozen=True)
class DriveApiConfig:
    """Google Driveとの通信に使う設定"""

    #: 分割アップロードの1回あたりのサイズ（256KiBの倍数）
    upload_chunk_bytes: int
    #: 一時的なエラー（5xx、429、通信エラー）で再試行する回数
    retries: int
    #: 1回の通信の制限時間
    http_timeout: timedelta


@dataclass(frozen=True)
class ServiceConfig:
    """``sbx-supervisor`` の起動時に使う設定"""

    board_channel_id: int
    paths: PathsConfig
    system: SystemConfig
    drive_api: DriveApiConfig


def _absolute(section: dict[str, Any], name: str, key: str) -> Path:
    value = _get(section, name, key)
    if not isinstance(value, str) or not value.startswith("/"):
        raise ConfigError(f"{name}.{key} must be an absolute path")
    return Path(value)


def parse_service_config(data: dict[str, Any]) -> ServiceConfig:
    """起動時に使う設定を読み込む。"""
    discord = _section(data, "discord")
    paths = _section(data, "paths")
    system = _section(data, "system")
    drive = _section(data, "drive")
    return ServiceConfig(
        board_channel_id=_discord_id(discord, "discord", "board_channel_id"),
        paths=PathsConfig(
            records=_absolute(paths, "paths", "records"),
            staging=_absolute(paths, "paths", "staging"),
            drive_token=_absolute(paths, "paths", "drive_token"),
            inbox=_absolute(paths, "paths", "inbox"),
            outbox=_absolute(paths, "paths", "outbox"),
        ),
        system=SystemConfig(
            command_timeout=_seconds(system, "system", "command_timeout_seconds"),
            start_timeout=_seconds(system, "system", "start_timeout_seconds"),
            free_disk_path=_absolute(system, "system", "free_disk_path"),
        ),
        drive_api=DriveApiConfig(
            upload_chunk_bytes=_int(drive, "drive", "upload_chunk_mb", minimum=1) * 1024 * 1024,
            retries=_int(drive, "drive", "retries", minimum=0),
            http_timeout=_seconds(drive, "drive", "http_timeout_seconds"),
        ),
    )


def load_all(path: Path) -> tuple[SupervisorConfig, ServiceConfig]:
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    return parse_config(data), parse_service_config(data)

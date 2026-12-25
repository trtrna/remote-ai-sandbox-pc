"""``supervisor`` の設定のテスト（sbx.linux.config）"""

import copy
import tomllib
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from sbx.linux import config as cfg

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "supervisor.example.toml"
FAKE_ID = "111111111111111111"


def example_data() -> dict[str, Any]:
    """ひな形の ``<...>`` を、テスト用の値に置き換えたもの"""
    raw = EXAMPLE.read_text(encoding="utf-8")
    for placeholder in ("<サーバーのID>", "<連絡用チャンネルのID>", "<dispatchのBotのユーザーID>"):
        raw = raw.replace(placeholder, FAKE_ID)
    return tomllib.loads(raw)


def with_value(section: str, key: str, value: object) -> dict[str, Any]:
    data = copy.deepcopy(example_data())
    data[section][key] = value
    return data


def test_example_file_has_every_value_the_supervisor_needs() -> None:
    config = cfg.parse_config(example_data())

    assert config.gates.pi_board_bot_id == int(FAKE_ID)
    assert config.gates.expires_skew == timedelta(minutes=2)
    assert config.gates.min_free_disk_bytes == 50 * 1_000_000_000
    assert config.timing.discord_connect_timeout == timedelta(minutes=5)
    assert config.timing.hello_reply_timeout == timedelta(minutes=5)
    assert config.timing.next_task_timeout == timedelta(minutes=5)
    assert config.timing.service_poll_interval > timedelta(0)
    assert config.summary_chars == 500
    assert config.notices.no_instruction == "指示がないので電源を切ります"
    assert config.collect.max_warning_chars == 200
    assert config.collect.max_warnings == 20
    assert config.collect.max_report_chars == 20000
    assert config.collect.ai_exit_timeout == timedelta(seconds=30)
    assert config.collect.max_files > 0 and config.collect.max_total_bytes > 0
    # 初期設定では、利用上限の判定に使う文字列は空
    assert config.outcome.limit_markers == ()
    assert config.drive.reports_folder == "sbx-reports"
    assert config.drive.artifacts_folder == "sbx-artifacts"
    assert config.drive.warn_bytes == 12_884_901_888


def test_load_config_reads_toml_file(tmp_path: Path) -> None:
    raw = EXAMPLE.read_text(encoding="utf-8")
    for placeholder in ("<サーバーのID>", "<連絡用チャンネルのID>", "<dispatchのBotのユーザーID>"):
        raw = raw.replace(placeholder, FAKE_ID)
    path = tmp_path / "config.toml"
    path.write_text(raw, encoding="utf-8")
    assert cfg.load_config(path) == cfg.parse_config(example_data())


def test_placeholder_ids_are_refused() -> None:
    raw = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config(raw)


def test_allowlists_are_read_as_sets() -> None:
    data = example_data()
    data["allowlist"] = {
        "instruction_folder_ids": ["fake-instruction-folder"],
        "spec_folder_ids": ["fake-spec-folder"],
        "models": ["fake-model"],
    }
    config = cfg.parse_config(data)
    assert config.gates.instruction_folder_ids == frozenset({"fake-instruction-folder"})
    assert config.gates.spec_folder_ids == frozenset({"fake-spec-folder"})
    assert config.gates.models == frozenset({"fake-model"})


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("timing", "hello_reply_timeout_seconds", 0),
        ("timing", "next_task_timeout_seconds", -1),
        ("timing", "discord_connect_timeout_seconds", "300"),
        ("timing", "service_poll_seconds", True),
        ("capacity", "min_free_disk_gb", -1),
        ("limits", "summary_chars", 0),
        ("limits", "max_warnings", 0),
        ("limits", "max_warning_chars", 5),
        ("limits", "max_files", "5000"),
        ("timing", "ai_exit_timeout_seconds", 0),
        ("discord", "pi_board_bot_id", "12x"),
        ("allowlist", "models", "fake-model"),
        ("allowlist", "models", [1]),
        ("allowlist", "instruction_folder_ids", "fake-instruction-folder"),
        ("allowlist", "spec_folder_ids", [1]),
        ("outcome", "limit_markers", "fake marker"),
        ("outcome", "limit_markers", [""]),
        ("outcome", "limit_markers", [1]),
        ("limits", "drive_warn_bytes", 0),
        ("drive", "reports_folder", ""),
        ("drive", "artifacts_folder", 1),
        ("drive", "reports_folder", "sbx/reports"),
        ("drive", "reports_folder", "sbx	reports"),
    ],
)
def test_wrong_values_are_refused(section: str, key: str, value: object) -> None:
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config(with_value(section, key, value))


def test_missing_value_is_refused() -> None:
    data = example_data()
    del data["timing"]["next_task_timeout_seconds"]
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config(data)


@pytest.mark.parametrize("key", ["no_instruction", "seat0_session", "broken_record"])
@pytest.mark.parametrize("value", ["", "SBX2 {}", " SBX2 {}", "x" * 2001])
def test_notice_that_could_be_read_as_a_board_message_is_refused(key: str, value: str) -> None:
    """お知らせは ``SBX2`` で始めない（メッセージとして処理されるのを防ぐため）。"""
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config(with_value("notices", key, value))


def test_broken_record_notice_must_name_the_task() -> None:
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config(with_value("notices", "broken_record", "記録が壊れていました"))


def test_broken_record_notice_inserts_task_id_literally() -> None:
    config = cfg.parse_config(with_value("notices", "broken_record", "壊れた：{task_id} {other}"))
    assert config.notices.broken(task_id="t-20261202-0001") == "壊れた：t-20261202-0001 {other}"


def test_limit_markers_are_read_in_order() -> None:
    config = cfg.parse_config(with_value("outcome", "limit_markers", ["fake b", "fake a"]))
    assert config.outcome.limit_markers == ("fake b", "fake a")


def test_report_and_artifact_folders_must_differ() -> None:
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config(with_value("drive", "artifacts_folder", "sbx-reports"))


# --- 起動時に使う設定 ---


def test_example_file_has_every_value_the_entry_point_needs() -> None:
    service = cfg.parse_service_config(example_data())

    assert service.board_channel_id == int(FAKE_ID)
    # ファイルの保存場所
    assert service.paths.records == Path("/var/lib/supervisor/tasks")
    assert service.paths.staging == Path("/var/lib/supervisor/staging")
    assert service.paths.drive_token == Path("/var/lib/supervisor/drive-token.json")
    assert service.paths.inbox == Path("/srv/ai-inbox")
    assert service.paths.outbox == Path("/srv/ai-outbox")
    assert service.system.command_timeout > timedelta(0)
    assert service.system.start_timeout > timedelta(0)
    # ProtectHome=yes なので /home は測れない。/home と同じファイルシステムのパスを測る
    assert service.system.free_disk_path == Path("/var/lib/supervisor")
    assert service.drive_api.upload_chunk_bytes == 8 * 1024 * 1024
    assert service.drive_api.retries == 3
    assert service.drive_api.http_timeout > timedelta(0)


def test_load_service_config_reads_both_parts(tmp_path: Path) -> None:
    raw = EXAMPLE.read_text(encoding="utf-8")
    for placeholder in ("<サーバーのID>", "<連絡用チャンネルのID>", "<dispatchのBotのユーザーID>"):
        raw = raw.replace(placeholder, FAKE_ID)
    path = tmp_path / "config.toml"
    path.write_text(raw, encoding="utf-8")
    config, service = cfg.load_all(path)
    assert config == cfg.parse_config(example_data())
    assert service == cfg.parse_service_config(example_data())


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("discord", "board_channel_id", "<連絡用チャンネルのID>"),
        ("paths", "records", "var/lib/supervisor/tasks"),
        ("paths", "inbox", 1),
        ("system", "command_timeout_seconds", 0),
        ("system", "start_timeout_seconds", "120"),
        ("system", "free_disk_path", "relative"),
        ("drive", "upload_chunk_mb", 0),
        ("drive", "retries", -1),
        ("drive", "http_timeout_seconds", 0),
    ],
)
def test_wrong_entry_point_values_are_refused(section: str, key: str, value: object) -> None:
    with pytest.raises(cfg.ConfigError):
        cfg.parse_service_config(with_value(section, key, value))

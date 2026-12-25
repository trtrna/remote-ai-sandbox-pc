"""Windowsの設定ファイルのテスト（タスクスケジューラのXML、設定のひな形）

スクリプトの動作は ``tests/windows/Send-BootReport.Tests.ps1`` で確認する。
"""

from __future__ import annotations

import re
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WINDOWS = ROOT / "deploy" / "windows"
NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
REPORTER_DIR = "C:\\ProgramData\\sbx\\reporter\\"
SCRIPT = "Send-BootReport.ps1"


def task() -> ET.Element:
    # 読むのはこのリポジトリのファイルだけ（外から来た XML ではない）
    return ET.parse(WINDOWS / "SbxBootReport.xml").getroot()  # noqa: S314


def text(path: str) -> str:
    element = task().find(path, NS)
    assert element is not None, path
    assert element.text is not None, path
    return element.text


def example_config() -> str:
    return (ROOT / "config" / "reporter.example.psd1").read_text(encoding="utf-8-sig")


def config_number(key: str) -> int:
    match = re.search(rf"^\s*{key}\s*=\s*(\d+)\b", example_config(), re.MULTILINE)
    assert match is not None, key
    return int(match.group(1))


def test_task_xml_has_no_encoding_declaration() -> None:
    # Register-ScheduledTask -Xml には文字列で渡す。UTF-8 の宣言があると
    # 「エンコードを切り替えることができません」というエラーになり、登録できない
    raw = (WINDOWS / "SbxBootReport.xml").read_text(encoding="utf-8")
    assert not raw.startswith("\ufeff")
    assert "<?xml" not in raw


def test_task_runs_at_system_startup() -> None:
    triggers = task().find("t:Triggers", NS)
    assert triggers is not None
    assert [child.tag for child in triggers] == [f"{{{NS['t']}}}BootTrigger"]
    assert text("t:Triggers/t:BootTrigger/t:Enabled") == "true"


def test_task_runs_as_the_standard_reporter_user_without_a_stored_password() -> None:
    principals = task().findall("t:Principals/t:Principal", NS)
    assert len(principals) == 1
    assert text("t:Principals/t:Principal/t:UserId") == "sbx-reporter"
    # 「ログオンしているかどうかにかかわらず実行」で、パスワードを保存しない
    assert text("t:Principals/t:Principal/t:LogonType") == "S4U"
    # 管理者権限では動かさない
    assert text("t:Principals/t:Principal/t:RunLevel") == "LeastPrivilege"
    action_context = task().find("t:Actions", NS)
    assert action_context is not None
    assert action_context.get("Context") == principals[0].get("id")


def test_task_runs_the_reporter_from_the_programdata_directory() -> None:
    execs = task().findall("t:Actions/t:Exec", NS)
    assert len(execs) == 1
    assert text("t:Actions/t:Exec/t:Command") == (
        "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
    )
    arguments = text("t:Actions/t:Exec/t:Arguments")
    assert arguments.endswith(f'-File "{REPORTER_DIR}{SCRIPT}"')
    for flag in ("-NoProfile", "-NonInteractive"):
        assert flag in arguments.split()


def test_reporter_directory_is_the_documented_one() -> None:
    permissions = (ROOT / "docs" / "permissions.md").read_text(encoding="utf-8")
    assert f"| `{REPORTER_DIR}` |" in permissions
    assert (WINDOWS / "reporter" / SCRIPT).is_file()


def test_task_time_limit_is_longer_than_the_reporter_gives_up() -> None:
    match = re.fullmatch(r"PT(\d+)M", text("t:Settings/t:ExecutionTimeLimit"))
    assert match is not None
    assert int(match.group(1)) * 60 > config_number("GiveUpSeconds")
    assert text("t:Settings/t:MultipleInstancesPolicy") == "IgnoreNew"


def test_task_does_not_wait_for_battery_or_network_conditions() -> None:
    """起動のたびに必ず動く（ネットワークを待つのはスクリプトの送り直し）。"""
    assert text("t:Settings/t:DisallowStartIfOnBatteries") == "false"
    assert text("t:Settings/t:RunOnlyIfNetworkAvailable") == "false"
    assert text("t:Settings/t:RunOnlyIfIdle") == "false"
    assert text("t:Settings/t:Enabled") == "true"


def test_example_config_uses_the_dispatch_port_and_a_placeholder_address() -> None:
    dispatch = tomllib.loads(
        (ROOT / "config" / "dispatch.example.toml").read_text(encoding="utf-8")
    )
    assert config_number("Port") == dispatch["machine"]["boot_report_port"]
    assert re.search(r"^\s*PiAddress\s*=\s*'<[^>]+>'", example_config(), re.MULTILINE)


def test_example_config_gives_up_before_awaiting_boot_expires() -> None:
    dispatch = tomllib.loads(
        (ROOT / "config" / "dispatch.example.toml").read_text(encoding="utf-8")
    )
    assert config_number("RetrySeconds") == 10
    assert config_number("GiveUpSeconds") == 600
    assert config_number("GiveUpSeconds") < dispatch["queue"]["awaiting_boot_minutes"] * 60


def test_powershell_files_start_with_a_bom() -> None:
    """Windows PowerShell 5.1 は BOM のない UTF-8 を別の文字コードとして読む。"""
    for path in [WINDOWS / "reporter" / SCRIPT, ROOT / "config" / "reporter.example.psd1"]:
        assert path.read_bytes().startswith(b"\xef\xbb\xbf"), path

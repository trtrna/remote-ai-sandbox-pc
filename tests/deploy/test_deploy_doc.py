"""``docs/deploy.md`` が、``deploy/`` と ``config/`` のファイルと一致するかを確認するテスト

ファイル名、配置先、所有者、権限、サービス名を照合する。
``docs/permissions.md`` の「ファイルとディレクトリ」の表とも照合する。
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs" / "deploy.md"
PERMISSIONS = ROOT / "docs" / "permissions.md"
UNITS = sorted((ROOT / "deploy").glob("*/systemd/*.service"))
# CI と手元で使う道具。実機には置かない
NOT_INSTALLED = {"deploy/linux/verify-units.sh", "deploy/pi/verify-units.sh"}
# ファイルの先頭に記載した配置先：「/etc/nftables.conf（root:root 0644）」の形式
HEADER = re.compile(r"(/[A-Za-z0-9_./-]+)（([a-z_-]+:[a-z_-]+) (0[0-7]{3})）")
# 1列目がコードになっている、表の行
ROW = re.compile(r"^\|\s*`([^`]+)`\s*\|(.*)\|\s*$")
# 文書に記載しているが、リポジトリには含まれないサービス（OSに含まれるもの）
SYSTEM_UNITS = {
    "nftables.service",
    "systemd-time-wait-sync.service",
    "systemd-timesyncd.service",
    "systemd-tmpfiles-clean.service",
}


def doc() -> str:
    return DOC.read_text(encoding="utf-8")


def cells(rest: str) -> list[str]:
    return [cell.strip().strip("`").strip() for cell in rest.split("|")]


def doc_rows() -> dict[str, list[list[str]]]:
    """表の行を、1列目の値ごとにまとめる（同じ値が複数あってもよい）。"""
    rows: dict[str, list[list[str]]] = {}
    for line in doc().splitlines():
        match = ROW.match(line)
        if match:
            rows.setdefault(match.group(1), []).append(cells(match.group(2)))
    return rows


def repo_files() -> list[str]:
    files = [*(ROOT / "deploy").rglob("*"), *(ROOT / "config").rglob("*")]
    return sorted(
        path.relative_to(ROOT).as_posix()
        for path in files
        if path.is_file() and "__pycache__" not in path.parts and path.name != ".gitkeep"
    )


def headers() -> dict[str, tuple[str, str, str]]:
    """ファイルの先頭に記載した配置先、所有者:グループ、権限を返す。"""
    found: dict[str, tuple[str, str, str]] = {}
    for name in repo_files():
        head = "\n".join((ROOT / name).read_text(encoding="utf-8-sig").splitlines()[:3])
        match = HEADER.search(head)
        if match:
            found[name] = (match.group(1), match.group(2), match.group(3))
    return found


def unit_values(unit: Path, key: str) -> list[str]:
    prefix = f"{key}="
    return [
        line.removeprefix(prefix).strip()
        for line in unit.read_text(encoding="utf-8").splitlines()
        if line.startswith(prefix)
    ]


def credentials() -> list[tuple[str, str, str]]:
    """``LoadCredential=`` のサービス、名前、保存場所を返す。"""
    found = []
    for unit in UNITS:
        for value in unit_values(unit, "LoadCredential"):
            name, _, path = value.partition(":")
            found.append((unit.name, name, path))
    return found


def permissions_table() -> dict[str, tuple[str, str]]:
    """``docs/permissions.md`` の表から、パスごとの所有者と権限を返す。"""
    text = PERMISSIONS.read_text(encoding="utf-8")
    section = text.split("## ファイルとディレクトリ", 1)[1].split("\n## ", 1)[0]
    table: dict[str, tuple[str, str]] = {}
    for line in section.splitlines():
        match = ROW.match(line)
        if not match or not match.group(1).startswith("/"):
            continue
        rest = cells(match.group(2))
        mode = re.search(r"\d{4}", rest[1])
        if ":" in rest[0] and mode:
            table[match.group(1).rstrip("/")] = (rest[0], mode.group(0))
    return table


def test_deploy_doc_exists() -> None:
    assert DOC.is_file()


@pytest.mark.parametrize("name", [n for n in repo_files() if n not in NOT_INSTALLED])
def test_every_deploy_and_config_file_is_in_the_doc(name: str) -> None:
    assert name in doc_rows(), f"{name} が docs/deploy.md の表にない"


def test_files_named_in_the_doc_exist() -> None:
    named = set(re.findall(r"`((?:deploy|config)/[^`\s\[]+)`", doc()))
    assert named
    missing = sorted(name for name in named if not (ROOT / name).exists())
    assert missing == []


@pytest.mark.parametrize("name", sorted(headers()))
def test_install_row_matches_the_file_header(name: str) -> None:
    """表の配置先、所有者、権限が、ファイルの先頭の記載と一致する。"""
    rows = doc_rows()[name]
    assert [row[:3] for row in rows] == [list(headers()[name])]


def test_installed_files_match_the_permissions_table() -> None:
    """配置先の所有者と権限が、permissions.md の「ファイルとディレクトリ」の表と同じ。"""
    table = permissions_table()
    compared = set()
    for key, rows in doc_rows().items():
        for row in rows:
            path, *rest = [key, *row] if key.startswith("/") else row
            # 「環境に合わせて変更する値」の表の行には、所有者と権限がない
            if path in table and len(rest) >= 2:
                owner, mode = rest[:2]
                assert table[path] == (owner, mode), path
                compared.add(path)
    assert compared >= {
        "/etc/claude-code/managed-settings.json",
        "/etc/polkit-1/rules.d/50-sbx-supervisor.rules",
        "/etc/sbx/people.toml",
        "/etc/sbx/dispatch.toml",
        "/etc/sbx/frontend.toml",
        "/etc/sbx/credentials/discord-board-pi-token",
        "/etc/sbx/credentials/discord-frontend-token",
        "/usr/local/lib/sbx/boot-windows.sh",
    }


@pytest.mark.parametrize(("unit", "name", "path"), credentials())
def test_load_credential_files_are_placed(unit: str, name: str, path: str) -> None:
    """``LoadCredential=`` で渡すファイルは、root だけが読める権限で保存する。"""
    rows = doc_rows()
    assert [row[:2] for row in rows[path]] == [["root:root", "0600"]]
    assert permissions_table()[path.rsplit("/", 1)[0]] == ("root:root", "0700")
    assert name in doc()


def test_entry_points_in_the_doc_are_in_pyproject() -> None:
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "scripts"
    ]
    used = set(re.findall(r"/opt/(?:sbx|supervisor)/venv/bin/([A-Za-z0-9_-]+)", doc()))
    for unit in UNITS:
        for value in unit_values(unit, "ExecStart"):
            if "/venv/bin/" in value:
                assert value in doc()
                used.add(value.rsplit("/", 1)[1])
    assert used
    assert used <= set(scripts) | {"pip", "python"}


def test_venvs_are_installed_with_their_extras() -> None:
    text = doc()
    assert re.search(r"/opt/supervisor/venv/bin/pip install [^\n]*\[linux\]", text)
    assert re.search(r"/opt/sbx/venv/bin/pip install [^\n]*\[pi\]", text)


def test_drive_login_runs_as_supervisor_with_the_same_credential() -> None:
    """``sbx-drive-login`` は ``supervisor.service`` と同じ ``LoadCredential=`` で走らせる。"""
    [value] = [
        v
        for v in unit_values(ROOT / "deploy/linux/systemd/supervisor.service", "LoadCredential")
        if v.startswith("google-oauth-client:")
    ]
    command = re.search(r"sudo systemd-run [^`]*?sbx-drive-login", doc(), re.S)
    assert command
    text = command.group(0)
    assert "--uid=supervisor" in text
    assert f"-p LoadCredential={value}" in text
    assert "/opt/supervisor/venv/bin/sbx-drive-login" in text


def test_claude_bin_default_and_drop_in() -> None:
    [value] = [
        v
        for v in unit_values(ROOT / "deploy/linux/systemd/ai-task.service", "Environment")
        if v.startswith("CLAUDE_BIN=")
    ]
    text = doc()
    assert value.removeprefix("CLAUDE_BIN=") in text
    assert "/etc/systemd/system/ai-task.service.d/claude-bin.conf" in text


def test_enabled_units_are_listed_for_both_machines() -> None:
    sections = [part.split("\n## ", 1)[0] for part in doc().split("### 自動起動\n")[1:]]
    linux, pi = (part.split("を有効にします", 1)[0] for part in sections)
    common = {"nftables.service", "systemd-time-wait-sync.service"}
    named = re.compile(r"`([a-z0-9-]+\.service)`")
    assert set(named.findall(linux)) == common | {"sbx-wol-link.service", "supervisor.service"}
    assert set(named.findall(pi)) == common | {"dispatch.service", "frontend.service"}


def test_firewall_is_checked_before_it_is_applied() -> None:
    assert "sudo nft -c -f" in doc()
    assert "/etc/nftables.d/sbx-local.nft" in doc()


def test_units_named_in_the_doc_exist() -> None:
    ours = {unit.name for unit in UNITS}
    named = set(re.findall(r"\b[a-z0-9-]+\.service\b", doc()))
    assert named - ours - SYSTEM_UNITS == set()
    assert ours <= named


def test_windows_task_registration_matches_the_xml() -> None:
    xml = (ROOT / "deploy/windows/SbxBootReport.xml").read_text(encoding="utf-8")
    [register] = re.findall(r"\$s\.GetFolder[^\n]+", xml)
    [script] = re.findall(r'-File "([^"]+)"', xml)
    folder = script.rsplit("\\", 1)[0]
    text = doc()
    assert register.strip() in text
    assert script in text
    assert f"`{folder}\\`" in text


MANAGED = ROOT / "deploy/linux/claude-code/managed-settings.json"


def test_managed_settings_are_the_provisional_two_keys() -> None:
    """Claude Codeの管理設定を、必要な2つの項目に限定する。

    権限の確認をすべて省略するモードを禁止し、利用上限に達した場合は待たずに終了する。
    ``disableAutoMode`` は、run.sh の ``--permission-mode auto`` が使えなくなるため設定しない。
    """
    data = json.loads(MANAGED.read_text(encoding="utf-8"))
    assert data == {
        "permissions": {"disableBypassPermissionsMode": "disable"},
        "autoContinueAtUsageLimit": False,
    }
    assert "disableAutoMode" not in MANAGED.read_text(encoding="utf-8")

"""Raspberry Piの設定ファイルのテスト（systemd、tmpfiles.d、nftables）"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

pytest.importorskip("discord")

from sbx.pi import dispatch_main, frontend_main

ROOT = Path(__file__).resolve().parents[2]
PI = ROOT / "deploy" / "pi"


def unit(name: str) -> dict[str, dict[str, list[str]]]:
    """ユニットのファイルを ``{節: {キー: [値, ...]}}`` に読む（同じキーは並べる）。"""
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    for raw in (PI / "systemd" / name).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        assert current is not None, f"{name}: key outside a section"
        key, _, value = line.partition("=")
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


def example(name: str) -> dict[str, object]:
    return tomllib.loads((ROOT / "config" / name).read_text(encoding="utf-8"))


# --- dispatch.service ---------------------------------------------------------------------


def test_dispatch_service_runs_the_entry_point_as_dispatch() -> None:
    sv = unit("dispatch.service")
    assert sv["Service"]["User"] == ["dispatch"]
    assert sv["Service"]["Group"] == ["dispatch"]
    assert sv["Service"]["ExecStart"] == ["/opt/sbx/venv/bin/sbx-dispatch"]
    assert sv["Service"]["Restart"] == ["always"]
    assert sv["Install"]["WantedBy"] == ["multi-user.target"]


def test_dispatch_starts_after_the_clock_is_synced() -> None:
    """時刻が同期するまで起動を待つ（Raspberry Pi 3B+には、時刻を保持する部品がないため）。"""
    after = unit("dispatch.service")["Unit"]["After"][0].split()
    assert {"time-sync.target", "network-online.target", "nftables.service"} <= set(after)


def test_dispatch_receives_only_its_own_token() -> None:
    creds = unit("dispatch.service")["Service"]["LoadCredential"]
    name = dispatch_main.TOKEN_NAME
    assert creds == [f"{name}:/etc/sbx/credentials/{name}"]
    assert name == "discord-board-pi-token"


def test_dispatch_writes_only_its_state_and_the_socket_directory() -> None:
    sv = unit("dispatch.service")["Service"]
    assert sv["NoNewPrivileges"] == ["yes"]
    assert sv["ProtectSystem"] == ["strict"]
    assert sv["ProtectHome"] == ["yes"]
    assert sv["PrivateTmp"] == ["yes"]
    # /var/lib/sbx（dispatch:dispatch 0700）
    assert sv["StateDirectory"] == ["sbx"]
    assert sv["StateDirectoryMode"] == ["0700"]
    assert sv["ReadWritePaths"] == ["/run/sbx"]
    assert sv["UMask"] == ["0077"]


def test_dispatch_paths_match_the_example_config() -> None:
    config = example("dispatch.example.toml")
    paths = config["paths"]
    socket = config["socket"]
    assert isinstance(paths, dict) and isinstance(socket, dict)
    assert Path(paths["state"]).parent == Path("/var/lib/sbx")
    assert Path(socket["path"]).parent == Path("/run/sbx")


# --- frontend.service ---------------------------------------------------------------------


def test_frontend_service_runs_the_entry_point_as_frontend() -> None:
    sv = unit("frontend.service")
    assert sv["Service"]["User"] == ["frontend"]
    assert sv["Service"]["Group"] == ["frontend"]
    assert sv["Service"]["ExecStart"] == ["/opt/sbx/venv/bin/sbx-frontend"]
    assert sv["Service"]["Restart"] == ["always"]
    assert "dispatch.service" in sv["Unit"]["After"][0].split()
    assert sv["Install"]["WantedBy"] == ["multi-user.target"]


def test_frontend_receives_only_its_own_token() -> None:
    """``frontend`` には、PCに指示を送るBotのトークンを渡さない。"""
    creds = unit("frontend.service")["Service"]["LoadCredential"]
    name = frontend_main.TOKEN_NAME
    assert creds == [f"{name}:/etc/sbx/credentials/{name}"]
    assert name == "discord-frontend-token"


def test_frontend_is_confined_like_dispatch() -> None:
    sv = unit("frontend.service")["Service"]
    assert sv["NoNewPrivileges"] == ["yes"]
    assert sv["ProtectSystem"] == ["strict"]
    assert sv["ProtectHome"] == ["yes"]
    assert sv["PrivateTmp"] == ["yes"]
    # /var/lib/sbx-frontend（frontend:frontend 0700）。作業の状態は書き込めない
    assert sv["StateDirectory"] == ["sbx-frontend"]
    assert sv["StateDirectoryMode"] == ["0700"]
    assert "ReadWritePaths" not in sv
    assert sv["UMask"] == ["0077"]


def test_frontend_state_path_matches_the_example_config() -> None:
    paths = example("frontend.example.toml")["paths"]
    assert isinstance(paths, dict)
    assert Path(paths["state"]).parent == Path("/var/lib/sbx-frontend")


@pytest.mark.parametrize("name", ["dispatch.service", "frontend.service"])
def test_pi_units_never_set_the_test_root(name: str) -> None:
    assert "SBX_TEST_ROOT" not in (PI / "systemd" / name).read_text(encoding="utf-8")


# --- tmpfiles.d（ソケットのディレクトリ） ----------------------------------------------------


def test_socket_directory_makes_the_socket_belong_to_frontend() -> None:
    lines = [
        line.split()
        for line in (PI / "tmpfiles.d" / "sbx.conf").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert lines == [["d", "/run/sbx", "2750", "dispatch", "frontend", "-"]]


# --- nftables ----------------------------------------------------------------------------


def nft() -> str:
    return (PI / "nftables.conf").read_text(encoding="utf-8")


def rules(chain: str) -> list[str]:
    body = nft()
    start = body.index(f"chain {chain} {{")
    end = body.index("}", start)
    return [line.strip() for line in body[start:end].splitlines()[1:] if line.strip()]


def test_nftables_reads_the_local_values_from_a_separate_file() -> None:
    """家庭内LANのアドレス範囲とWindowsのIPアドレスは、リポジトリに含めない（ひな形だけ）。"""
    body = nft()
    assert body.startswith("#!/usr/sbin/nft -f\n")
    assert 'include "/etc/nftables.d/sbx-local.nft"' in body
    local = (PI / "sbx-local.example.nft").read_text(encoding="utf-8")
    for name in ("HOME_LAN", "WINDOWS_IP", "BOOT_REPORT_PORT", "WOL_BROADCAST", "WOL_PORT"):
        assert f"define {name} = " in local


def test_input_allows_only_ssh_from_home_and_boot_report_from_windows() -> None:
    chain = rules("input")
    assert chain[0] == "type filter hook input priority filter; policy drop;"
    assert "ip saddr $HOME_LAN tcp dport 22 accept" in chain
    assert "ip saddr $WINDOWS_IP tcp dport $BOOT_REPORT_PORT accept" in chain
    accepts = [r for r in chain if r.endswith("accept")]
    assert accepts == [
        'iif "lo" accept',
        "ct state established,related accept",
        "udp sport 67 udp dport 68 accept",
        "ip saddr $HOME_LAN tcp dport 22 accept",
        "ip saddr $WINDOWS_IP tcp dport $BOOT_REPORT_PORT accept",
    ]


def test_output_allows_only_the_documented_traffic_and_apt() -> None:
    chain = rules("output")
    assert chain[0] == "type filter hook output priority filter; policy drop;"
    accepts = [r for r in chain if r.endswith("accept")]
    assert accepts == [
        'oif "lo" accept',
        "ct state established,related accept",
        "udp dport 67 meta skuid 0 accept",
        "udp dport 53 accept",
        "tcp dport 53 accept",
        'udp dport 123 meta skuid "systemd-timesync" accept',
        'ip daddr $WOL_BROADCAST udp dport $WOL_PORT meta skuid "dispatch" accept',
        "tcp dport 443 accept",
        'tcp dport 80 meta skuid "_apt" accept',
    ]


def test_forward_is_closed() -> None:
    assert rules("forward") == ["type filter hook forward priority filter; policy drop;"]

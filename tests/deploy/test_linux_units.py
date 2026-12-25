"""作業用Linuxの設定ファイルのテスト（systemd、polkit、nftables）"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

# supervisor_main は discord.py を読む（3.11 の audioop の警告は importorskip で抑える）
pytest.importorskip("discord")

from sbx.linux import drive_auth, supervisor_main

ROOT = Path(__file__).resolve().parents[2]
LINUX = ROOT / "deploy" / "linux"


def unit(name: str) -> dict[str, dict[str, list[str]]]:
    """ユニットのファイルを ``{節: {キー: [値, ...]}}`` に読む（同じキーは並べる）。"""
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    for raw in (LINUX / "systemd" / name).read_text(encoding="utf-8").splitlines():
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


def one(sections: dict[str, dict[str, list[str]]], section: str, key: str) -> str:
    values = sections[section][key]
    assert len(values) == 1, (section, key, values)
    return values[0]


# --- supervisor.service -----------------------------------------------------------------


def test_supervisor_service_runs_the_entry_point_as_supervisor() -> None:
    sv = unit("supervisor.service")
    assert one(sv, "Service", "User") == "supervisor"
    assert one(sv, "Service", "Group") == "supervisor"
    assert one(sv, "Service", "ExecStart") == "/opt/supervisor/venv/bin/sbx-supervisor"
    assert one(sv, "Install", "WantedBy") == "multi-user.target"


def test_supervisor_service_is_confined_as_documented() -> None:
    sv = unit("supervisor.service")["Service"]
    assert sv["NoNewPrivileges"] == ["yes"]
    assert sv["ProtectHome"] == ["yes"]
    assert sv["ProtectSystem"] == ["strict"]
    assert sv["PrivateTmp"] == ["yes"]
    assert sv["ReadWritePaths"] == ["/var/lib/supervisor /srv/ai-inbox"]
    # inbox のファイルは 0640（ai が読める）。umask で読めなくしない
    assert sv["UMask"] == ["0027"]


def test_supervisor_service_starts_after_network_time_and_firewall() -> None:
    sv = unit("supervisor.service")["Unit"]
    after = one({"Unit": sv}, "Unit", "After").split()
    assert {"network-online.target", "time-sync.target", "nftables.service"} <= set(after)
    assert "network-online.target" in one({"Unit": sv}, "Unit", "Wants").split()


def test_supervisor_service_powers_off_after_five_failures_in_ten_minutes() -> None:
    sv = unit("supervisor.service")
    assert one(sv, "Service", "Restart") == "on-failure"
    assert one(sv, "Unit", "StartLimitIntervalSec") == "10min"
    assert one(sv, "Unit", "StartLimitBurst") == "5"
    assert one(sv, "Unit", "FailureAction") == "poweroff"


def test_supervisor_service_receives_its_secrets_by_load_credential() -> None:
    creds = unit("supervisor.service")["Service"]["LoadCredential"]
    assert sorted(creds) == sorted(
        [
            f"{supervisor_main.TOKEN_NAME}:/etc/supervisor/credentials/{supervisor_main.TOKEN_NAME}",
            f"{drive_auth.CLIENT_CREDENTIAL}:/etc/supervisor/credentials/"
            f"{drive_auth.CLIENT_CREDENTIAL}",
        ]
    )


# --- ai-task.service ---------------------------------------------------------------------


def test_ai_task_service_is_confined_as_documented() -> None:
    ai = unit("ai-task.service")["Service"]
    assert ai["Type"] == ["exec"]  # oneshot だと RuntimeMaxSec が効かない
    assert ai["User"] == ["ai"]
    assert ai["Group"] == ["ai"]
    assert ai["NoNewPrivileges"] == ["yes"]
    assert ai["PrivateDevices"] == ["yes"]
    assert ai["PrivateTmp"] == ["yes"]
    assert ai["ProtectSystem"] == ["strict"]
    assert ai["ReadWritePaths"] == ["/home/ai /srv/ai-outbox"]
    assert ai["RuntimeMaxSec"] == ["1800"]
    assert ai["KillMode"] == ["mixed"]
    # outbox のファイルは 0640（ファイルとディレクトリの表）
    assert ai["UMask"] == ["0027"]
    assert ai["LoadCredential"] == [
        "claude-oauth-token:/etc/ai-task/credentials/claude-oauth-token"
    ]


def test_ai_task_service_checks_firewall_and_cleans_up_as_root_before_starting() -> None:
    ai = unit("ai-task.service")
    assert ai["Service"]["ExecStartPre"] == [
        "+/usr/local/lib/ai-task/check-firewall.sh",
        "+/usr/local/lib/ai-task/cleanup.sh",
    ]
    assert one(ai, "Service", "ExecStart") == "/usr/local/lib/ai-task/run.sh"
    assert "nftables.service" in one(ai, "Unit", "After").split()


def test_ai_task_service_gives_the_outbox_back_to_supervisor_after_stopping() -> None:
    ai = unit("ai-task.service")["Service"]
    assert ai["ExecStopPost"] == [
        "+/usr/bin/chgrp -R -h supervisor /srv/ai-outbox",
        "+/usr/bin/chmod -R g+rX /srv/ai-outbox",
    ]


def test_ai_task_service_is_not_started_at_boot() -> None:
    """起動するのは supervisor だけ（polkit で許した start）。"""
    assert "Install" not in unit("ai-task.service")


# --- sbx-boot-windows.service -------------------------------------------------------------


def test_boot_windows_service_is_a_oneshot_that_runs_the_script() -> None:
    bw = unit("sbx-boot-windows.service")
    assert one(bw, "Service", "Type") == "oneshot"
    assert one(bw, "Service", "ExecStart") == "/usr/local/lib/sbx/boot-windows.sh"
    assert "User" not in bw["Service"]  # root
    assert "Install" not in bw


# --- sbx-wol-link.service
# 有線LANが無効なまま電源を切ると、Wake-on-LANで起動できない。電源を切る直前だけ有効にし、
# IPアドレスは割り当てない。 ---


def test_wol_link_does_nothing_at_boot_and_raises_the_link_only_when_stopped() -> None:
    wl = unit("sbx-wol-link.service")
    assert one(wl, "Service", "Type") == "oneshot"
    assert one(wl, "Service", "RemainAfterExit") == "yes"
    assert one(wl, "Service", "ExecStart") == "/usr/bin/true"
    assert one(wl, "Service", "ExecStop") == "/usr/bin/ip link set dev enp5s0 arp off up"
    assert "User" not in wl["Service"]  # root
    assert one(wl, "Install", "WantedBy") == "multi-user.target"


def test_wol_link_never_gives_the_wired_link_an_address() -> None:
    body = (LINUX / "systemd" / "sbx-wol-link.service").read_text(encoding="utf-8")
    for word in ("addr", "dhcp", "dhclient", "nmcli", "ethtool", "ExecStartPre", "ExecStartPost"):
        assert word not in body.split("[Unit]", 1)[1], word


def test_wol_link_is_stopped_while_the_firewall_is_still_loaded() -> None:
    """止めるときは起動の逆順。``After=nftables.service`` なら nftables より先に止まる。"""
    wl = unit("sbx-wol-link.service")
    assert "nftables.service" in one(wl, "Unit", "After").split()
    # 既定の依存（shutdown.target の前に止まる）を外さない
    assert "DefaultDependencies" not in wl["Unit"]


# --- テスト用の差し替えをユニットで使わない ---------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["supervisor.service", "ai-task.service", "sbx-boot-windows.service", "sbx-wol-link.service"],
)
def test_units_never_set_the_test_root(name: str) -> None:
    assert "SBX_TEST_ROOT" not in (LINUX / "systemd" / name).read_text(encoding="utf-8")


# --- polkit ------------------------------------------------------------------------------


def polkit(stage: int) -> str:
    return (LINUX / "polkit" / f"50-sbx-supervisor.stage{stage}.rules").read_text(encoding="utf-8")


def test_stage3_allows_only_the_documented_operations() -> None:
    rules = polkit(3)
    assert set(re.findall(r'unit === "([^"]+)"', rules)) == {
        "ai-task.service",
        "sbx-boot-windows.service",
    }
    assert re.findall(r'lookup\("verb"\) === "([^"]+)"', rules) == ["start"]
    assert set(re.findall(r'action\.id === "([^"]+)"', rules)) == {
        "org.freedesktop.systemd1.manage-units",
        "org.freedesktop.login1.power-off",
        "org.freedesktop.login1.power-off-multiple-sessions",
        "org.freedesktop.login1.reboot",
        "org.freedesktop.login1.reboot-multiple-sessions",
    }


def test_stage1_allows_only_power_off() -> None:
    rules = polkit(1)
    assert '"org.freedesktop.login1.power-off"' in rules
    assert '"org.freedesktop.login1.power-off-multiple-sessions"' in rules
    assert "manage-units" not in rules
    assert "reboot" not in rules


def test_stage2_adds_only_the_start_of_ai_task() -> None:
    rules = polkit(2)
    assert "manage-units" in rules
    assert 'unit === "ai-task.service"' in rules
    assert "sbx-boot-windows.service" not in rules
    assert "reboot" not in rules


@pytest.mark.parametrize("stage", [1, 2, 3])
def test_every_stage_refuses_other_users_and_ignore_inhibit(stage: int) -> None:
    rules = polkit(stage)
    assert 'if (subject.user !== "supervisor") return polkit.Result.NOT_HANDLED;' in rules
    assert "ignore-inhibit" not in rules
    assert '"stop"' not in rules and '"restart"' not in rules
    assert rules.rstrip().endswith("return polkit.Result.NOT_HANDLED;\n});")


# --- nftables ----------------------------------------------------------------------------


def test_nftables_drops_by_default_and_allows_only_the_documented_traffic() -> None:
    conf = (LINUX / "nftables.conf").read_text(encoding="utf-8")
    assert conf.startswith("#!/usr/bin/nft -f\n")
    assert len(re.findall(r"type filter hook \w+ priority filter; policy drop;", conf)) == 3
    output = [
        line.strip()
        for line in conf.split("chain output {", 1)[1].split("}", 1)[0].splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert [line for line in output if line.endswith("accept")] == [
        'oif "lo" accept',
        "ct state established,related accept",
        "udp dport 67 meta skuid 0 accept",
        "ip daddr @dns4 udp dport 53 accept",
        "ip daddr @dns4 tcp dport 53 accept",
        'udp dport 123 meta skuid "systemd-timesync" accept',
        'tcp dport 443 meta skuid "supervisor" accept',
        'tcp dport 443 meta skuid "ai" accept',
        'tcp dport 443 meta skuid "alpm" accept',
        "tcp dport 443 meta skuid 0 accept",
        'tcp dport 443 meta skuid "admin" accept',
    ]
    # プライベートアドレスと IPv6 は、HTTPS を許可する行より前で拒否する
    first_https = next(i for i, line in enumerate(output) if "dport 443" in line)
    assert output.index("ip daddr @blocked4 drop") < first_https
    assert output.index("meta nfproto ipv6 drop") < first_https


def test_firewall_check_looks_for_the_chain_the_rules_define() -> None:
    """check-firewall.sh が見る ``inet sandbox output`` の既定が drop であること。"""
    conf = (LINUX / "nftables.conf").read_text(encoding="utf-8")
    assert "table inet sandbox {" in conf
    assert "type filter hook output priority filter; policy drop;" in conf

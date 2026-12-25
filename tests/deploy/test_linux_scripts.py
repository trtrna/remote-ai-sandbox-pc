"""作業用Linuxのシェルスクリプトのテスト

実際の claude、nft、efibootmgr は実行しない。環境変数 ``SBX_TEST_ROOT`` を設定し、
パスとコマンドの場所をテスト用に差し替える。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="bash と Linux のパスが要る")

LINUX = Path(__file__).resolve().parents[2] / "deploy" / "linux"
RUN = LINUX / "ai-task" / "run.sh"
CLEANUP = LINUX / "ai-task" / "cleanup.sh"
CHECK_FIREWALL = LINUX / "ai-task" / "check-firewall.sh"
BOOT_WINDOWS = LINUX / "sbx" / "boot-windows.sh"

TASK_ID = "t-20261206-0001"
MODEL = "fake-model"


def write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


class Root:
    """``SBX_TEST_ROOT`` の中身。"""

    def __init__(self, tmp_path: Path) -> None:
        self.path = tmp_path / "root"
        self.bin = self.path / "bin"
        self.bin.mkdir(parents=True)
        self.inbox = self.path / "srv" / "ai-inbox"
        self.outbox = self.path / "srv" / "ai-outbox"
        self.runs = self.path / "home" / "ai" / "runs"
        for directory in (self.inbox, self.outbox, self.runs):
            directory.mkdir(parents=True)
        self.creds = tmp_path / "creds"
        self.creds.mkdir()
        self.log = tmp_path / "log"

    def env(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": "/usr/bin:/bin",
            "SBX_TEST_ROOT": str(self.path),
            "CREDENTIALS_DIRECTORY": str(self.creds),
            # run.sh が claude に渡さないことを確かめる
            "LEAKED_SECRET": "fake-leak",
            **extra,
        }

    def run(self, script: Path, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", str(script)],
            env=self.env(**extra),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )


@pytest.fixture
def root(tmp_path: Path) -> Root:
    return Root(tmp_path)


# --- run.sh --------------------------------------------------------------------------------


def fake_claude(root: Root, *, exit_code: int = 0) -> None:
    """引数と環境を記録し、標準出力に JSON を書く claude。"""
    write_exec(
        root.bin / "claude",
        f"""#!{sys.executable}
import json, os, sys
with open({str(root.log)!r}, "w", encoding="utf-8") as f:
    json.dump({{"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd()}}, f)
print(json.dumps({{"type": "result", "result": "fake"}}))
sys.exit({exit_code})
""",
    )


def prepare_run(root: Root, task: dict[str, object] | None = None, *, exit_code: int = 0) -> None:
    os.symlink(sys.executable, root.bin / "python3")
    timeout = shutil.which("timeout")
    assert timeout is not None
    os.symlink(timeout, root.bin / "timeout")
    fake_claude(root, exit_code=exit_code)
    body = task if task is not None else {"v": 1, "task_id": TASK_ID, "model": MODEL}
    (root.inbox / "task.json").write_text(json.dumps(body), encoding="utf-8")
    (root.creds / "claude-oauth-token").write_text("fake-claude-token\n", encoding="utf-8")


def logged(root: Root) -> dict[str, object]:
    data: dict[str, object] = json.loads(root.log.read_text(encoding="utf-8"))
    return data


def test_run_starts_claude_in_a_new_home_and_writes_result(root: Root) -> None:
    prepare_run(root)
    done = root.run(RUN)
    assert done.returncode == 0, done.stderr

    task_dir = root.runs / TASK_ID
    home, work = task_dir / "home", task_dir / "work"
    out = root.outbox / TASK_ID
    for directory in (task_dir, home, work):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert (out / "project").is_dir()
    assert json.loads((out / "result.json").read_text(encoding="utf-8")) == {"v": 1, "exit_code": 0}
    assert json.loads((out / "claude.json").read_text(encoding="utf-8"))["result"] == "fake"

    call = logged(root)
    argv = call["argv"]
    assert isinstance(argv, list)
    assert argv[0] == "-p"
    assert argv[2:] == [
        "--model",
        MODEL,
        "--output-format",
        "json",
        "--permission-mode",
        "auto",
        "--permission-prompts",
        "none",
    ]
    prompt = argv[1]
    for place in (
        str(root.inbox / "命令書.md"),
        str(root.inbox / "仕様書.md"),
        str(work),
        str(out / "project"),
        str(out / "作業完了.md"),
        str(out / "progress.md"),
    ):
        assert place in prompt
    assert call["cwd"] == str(work)


def test_run_gives_claude_only_the_documented_environment(root: Root) -> None:
    prepare_run(root)
    assert root.run(RUN).returncode == 0
    env = logged(root)["env"]
    assert isinstance(env, dict)
    assert env["HOME"] == str(root.runs / TASK_ID / "home")
    assert env["DISABLE_AUTOUPDATER"] == "1"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "fake-claude-token"
    assert "LEAKED_SECRET" not in env
    assert "CREDENTIALS_DIRECTORY" not in env
    assert "SBX_TEST_ROOT" not in env


@pytest.mark.parametrize("code", [1, 124])
def test_run_records_the_exit_code_of_claude(root: Root, code: int) -> None:
    """124 は timeout コマンドの時間切れ（soft_timeout）。"""
    prepare_run(root, exit_code=code)
    assert root.run(RUN).returncode == 0
    result = json.loads((root.outbox / TASK_ID / "result.json").read_text(encoding="utf-8"))
    assert result == {"v": 1, "exit_code": code}


@pytest.mark.parametrize(
    "task",
    [
        {"v": 1, "task_id": "../etc", "model": MODEL},
        {"v": 1, "task_id": "t-2026-0001", "model": MODEL},
        {"v": 2, "task_id": TASK_ID, "model": MODEL},
        {"v": 1, "task_id": TASK_ID, "model": "-x"},
        {"v": 1, "task_id": TASK_ID, "model": ""},
        {"v": 1, "task_id": TASK_ID, "model": MODEL, "extra": 1},
        {"v": 1, "task_id": TASK_ID},
    ],
)
def test_run_refuses_a_wrong_task_json_without_starting_claude(
    root: Root, task: dict[str, object]
) -> None:
    prepare_run(root, task)
    assert root.run(RUN).returncode != 0
    assert not root.log.exists()
    assert list(root.outbox.iterdir()) == []
    assert list(root.runs.iterdir()) == []


def test_run_refuses_to_reuse_an_old_task_home(root: Root) -> None:
    """作業ごとに新しいホームディレクトリを作成する。すでに存在する場合は中止する。"""
    prepare_run(root)
    (root.runs / TASK_ID).mkdir()
    assert root.run(RUN).returncode != 0
    assert not root.log.exists()


def test_run_refuses_to_start_without_the_token(root: Root) -> None:
    prepare_run(root)
    (root.creds / "claude-oauth-token").unlink()
    assert root.run(RUN).returncode != 0
    assert not root.log.exists()


# --- cleanup.sh ----------------------------------------------------------------------------


def make_tasks(base: Path, count: int) -> list[str]:
    names = [f"t-20261206-{n:04d}" for n in range(1, count + 1)]
    for name in names:
        (base / name / "inner").mkdir(parents=True)
        (base / name / "inner" / "file").write_text("x", encoding="utf-8")
    return names


def test_cleanup_keeps_the_newest_three_in_both_places(root: Root) -> None:
    for base in (root.runs, root.outbox):
        make_tasks(base, 5)
    done = root.run(CLEANUP)
    assert done.returncode == 0, done.stderr
    for base in (root.runs, root.outbox):
        assert sorted(p.name for p in base.iterdir()) == [
            "t-20261206-0003",
            "t-20261206-0004",
            "t-20261206-0005",
        ]


def test_cleanup_keeps_the_configured_number(root: Root) -> None:
    make_tasks(root.runs, 4)
    assert root.run(CLEANUP, AI_TASK_KEEP_RUNS="1").returncode == 0
    assert [p.name for p in root.runs.iterdir()] == ["t-20261206-0004"]


@pytest.mark.parametrize("keep", ["", "x", "-1", "1 2"])
def test_cleanup_refuses_a_wrong_keep_count(root: Root, keep: str) -> None:
    make_tasks(root.runs, 4)
    assert root.run(CLEANUP, AI_TASK_KEEP_RUNS=keep).returncode != 0
    assert len(list(root.runs.iterdir())) == 4


def test_cleanup_does_not_follow_links(root: Root, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep-me").write_text("x", encoding="utf-8")
    make_tasks(root.runs, 4)
    # 最も古い名前のシンボリックリンクと、削除される作業の中のシンボリックリンク
    os.symlink(outside, root.runs / "t-20261205-0001")
    (root.runs / "t-20261206-0001" / "link").symlink_to(outside)
    assert root.run(CLEANUP).returncode == 0
    assert sorted(p.name for p in root.runs.iterdir()) == [
        "t-20261206-0002",
        "t-20261206-0003",
        "t-20261206-0004",
    ]
    assert (outside / "keep-me").exists()


def test_cleanup_leaves_names_that_are_not_tasks(root: Root) -> None:
    make_tasks(root.runs, 4)
    (root.runs / "notes").mkdir()
    assert root.run(CLEANUP).returncode == 0
    assert (root.runs / "notes").is_dir()
    assert len(list(root.runs.iterdir())) == 4


def test_cleanup_refuses_a_linked_base_directory(root: Root, tmp_path: Path) -> None:
    real = tmp_path / "real-runs"
    real.mkdir()
    make_tasks(real, 5)
    root.runs.rmdir()
    os.symlink(real, root.runs)
    assert root.run(CLEANUP).returncode != 0
    assert len(list(real.iterdir())) == 5


# --- check-firewall.sh ---------------------------------------------------------------------


def fake_nft(root: Root, policy: str | None) -> None:
    if policy is None:
        body = "#!/bin/sh\necho 'Error: No such file or directory' >&2\nexit 1\n"
    else:
        body = f"""#!/bin/sh
[ "$*" = "list chain inet sandbox output" ] || exit 2
cat <<'EOF'
table inet sandbox {{
	chain output {{
		type filter hook output priority filter; policy {policy};
	}}
}}
EOF
"""
    write_exec(root.bin / "nft", body)


def test_firewall_check_passes_when_output_policy_is_drop(root: Root) -> None:
    fake_nft(root, "drop")
    assert root.run(CHECK_FIREWALL).returncode == 0


@pytest.mark.parametrize("policy", ["accept", None])
def test_firewall_check_stops_the_task_without_the_rules(root: Root, policy: str | None) -> None:
    fake_nft(root, policy)
    assert root.run(CHECK_FIREWALL).returncode != 0


# --- boot-windows.sh -----------------------------------------------------------------------

EFI_OK = """BootCurrent: 0000
BootOrder: 0000,0001
Boot0000* Linux Boot Manager\tHD(1,GPT,0000)/File(\\EFI\\systemd\\systemd-bootx64.efi)
Boot0001* Windows Boot Manager\tHD(1,GPT,0000)/File(\\EFI\\Microsoft\\Boot\\bootmgfw.efi)WINDOWS
"""


def fake_efibootmgr(root: Root, listing: str) -> Path:
    calls = root.path / "efibootmgr-calls"
    (root.path / "listing").write_text(listing, encoding="utf-8")
    write_exec(
        root.bin / "efibootmgr",
        f"""#!/bin/sh
echo "$*" >> {calls}
if [ "$1" = "-v" ]; then cat {root.path / "listing"}; fi
""",
    )
    return calls


def test_boot_windows_sets_bootnext_when_boot0001_is_windows(root: Root) -> None:
    calls = fake_efibootmgr(root, EFI_OK)
    done = root.run(BOOT_WINDOWS)
    assert done.returncode == 0, done.stderr
    assert calls.read_text(encoding="utf-8").splitlines() == ["-v", "--bootnext 0001"]


@pytest.mark.parametrize(
    "listing",
    [
        EFI_OK.replace("Boot0001* Windows Boot Manager", "Boot0001* Linux Boot Manager"),
        EFI_OK.replace("bootmgfw.efi", "grubx64.efi"),
        EFI_OK.replace("Boot0001*", "Boot0002*"),
        "",
    ],
)
def test_boot_windows_does_nothing_when_boot0001_is_not_windows(root: Root, listing: str) -> None:
    calls = fake_efibootmgr(root, listing)
    assert root.run(BOOT_WINDOWS).returncode != 0
    assert calls.read_text(encoding="utf-8").splitlines() == ["-v"]


def test_boot_windows_accepts_the_newer_efibootmgr_listing(root: Root) -> None:
    """efibootmgr 18 からは File(...) で囲まずにパスを出す。"""
    listing = EFI_OK.replace(
        "/File(\\EFI\\Microsoft\\Boot\\bootmgfw.efi)", "/\\EFI\\Microsoft\\Boot\\bootmgfw.efi"
    )
    calls = fake_efibootmgr(root, listing)
    assert root.run(BOOT_WINDOWS).returncode == 0
    assert calls.read_text(encoding="utf-8").splitlines()[-1] == "--bootnext 0001"

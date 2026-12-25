"""``frontend`` と ``dispatch`` の通信の形式（sbx.pi.protocol）と、表示する文章のテスト"""

from __future__ import annotations

import ast
import tomllib
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from sbx.common import text
from sbx.pi import access as ac
from sbx.pi import frontend as fe
from sbx.pi import protocol as pr

ROOT = Path(__file__).resolve().parents[2]
FRONTEND_EXAMPLE = ROOT / "config" / "frontend.example.toml"
OWNER = "111111111111111111"
TASK_ARGS = {"instruction": "fake-instruction-id", "spec": "fake-spec-id", "model": "fake-model"}


def roundtrip(request: pr.Request) -> pr.Request:
    return pr.parse_request(pr.decode(pr.encode(request.to_dict())))


# --- 1行1つのJSON ------------------------------------------------------------------


def test_requests_survive_a_roundtrip() -> None:
    for request in [
        pr.Command("discord", OWNER, "task", TASK_ARGS),
        pr.Command("discord", OWNER, "cancel", {"task_id": "t-20261202-0001"}),
        pr.Command("telegram", "123456789", "status"),
        pr.Press("discord", OWNER, "token-1"),
        pr.StatusQuery(),
        pr.Subscribe(after=None),
        pr.Subscribe(after=42),
    ]:
        assert roundtrip(request) == request


def test_operations_match_the_access_rules() -> None:
    assert set(pr.OPERATIONS) == set(ac.OPERATIONS)


def test_line_is_one_json_object_with_a_newline() -> None:
    line = pr.encode(pr.StatusQuery().to_dict())
    assert line == b'{"v":1,"type":"status"}\n'


def test_line_keeps_japanese_as_is() -> None:
    line = pr.encode({"type": "x", "text": "日本語"})
    assert "日本語".encode() in line


@pytest.mark.parametrize(
    "line",
    [
        b"not json\n",
        b"[1]\n",
        b'{"v":2,"type":"status"}\n',
        b'{"v":1,"type":"status","type":"status"}\n',
        b'{"v":1,"type":"status","x":NaN}\n',
        b"\xff\n",
    ],
)
def test_broken_lines_are_refused(line: bytes) -> None:
    with pytest.raises(pr.ProtocolError):
        pr.decode(line)


def test_too_long_line_is_refused() -> None:
    with pytest.raises(pr.ProtocolError):
        pr.encode({"type": "x", "text": "a" * pr.MAX_LINE_BYTES})
    with pytest.raises(pr.ProtocolError):
        pr.decode(b"a" * (pr.MAX_LINE_BYTES + 1))


def command(**changes: Any) -> dict[str, Any]:
    obj = {
        "v": 1,
        "type": "command",
        "service": "discord",
        "user_id": OWNER,
        "operation": "task",
        "args": dict(TASK_ARGS),
    }
    obj.update(changes)
    return obj


@pytest.mark.parametrize(
    "obj",
    [
        command(service="slack"),
        command(user_id="owner"),
        command(user_id=111111111111111111),
        command(operation="reboot"),
        command(args={"instruction": "x"}),  # 引数が足りない
        command(args={**TASK_ARGS, "extra": "x"}),
        command(args={**TASK_ARGS, "model": "has space"}),
        command(args={**TASK_ARGS, "model": "改行\n"}),
        command(args={**TASK_ARGS, "model": ""}),
        command(args={**TASK_ARGS, "model": "a" * (pr.MAX_ARG_CHARS + 1)}),
        command(operation="status"),  # status に引数はない
        command(extra=1),
        {"v": 1, "type": "press", "service": "discord", "user_id": OWNER, "token": "a b"},
        {"v": 1, "type": "subscribe", "after": -1},
        {"v": 1, "type": "subscribe", "after": "1"},
        {"v": 1, "type": "unknown"},
    ],
)
def test_wrong_requests_are_refused(obj: dict[str, Any]) -> None:
    with pytest.raises(pr.ProtocolError):
        pr.parse_request(obj)


def test_reply_and_stream_survive_a_roundtrip() -> None:
    line = pr.TaskLine("t-20261202-0001", "ai_task", "done", outcome="done")
    reply = pr.Reply("ok", status=pr.Status(active=(line,), recent=()))
    assert pr.parse_reply(pr.decode(pr.encode(reply.to_dict()))) == reply
    notice = pr.Notice(seq=7, task=line, summary="終わり", warnings=("w",), location_report="r")
    assert pr.parse_stream(pr.decode(pr.encode(notice.to_dict()))) == notice
    assert pr.parse_stream(pr.decode(pr.encode(pr.Changed().to_dict()))) == pr.Changed()


# --- frontend はデータベースに書き込めない ---


def test_frontend_does_not_import_the_state_store() -> None:
    """``frontend`` はデータベースを直接変更せず、ソケットだけを使う。"""
    source = (ROOT / "src" / "sbx" / "pi" / "frontend.py").read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imported |= {f"{module}.{alias.name}" for alias in node.names} | {module}
    forbidden = ("sqlite3", "sbx.pi.state", "sbx.pi.dispatch", "sbx.pi.server", "sbx.pi.access")
    forbidden += ("sbx.pi.people", "sbx.pi.config")
    assert not {name for name in imported if name.startswith(forbidden)}


# --- frontend の設定 -----------------------------------------------------------------------


def frontend_data() -> dict[str, Any]:
    raw = FRONTEND_EXAMPLE.read_text(encoding="utf-8")
    raw = raw.replace("<サーバーのID>", "888888888888888888")
    raw = raw.replace("<操作用チャンネルのID>", "333333333333333333")
    raw = raw.replace("<状態表示用チャンネルのID>", "444444444444444444")
    return tomllib.loads(raw)


def test_frontend_example_config_is_read() -> None:
    config = fe.parse_frontend_config(frontend_data())
    assert config.control_channel_id == 333333333333333333
    assert config.status_channel_id == 444444444444444444
    assert config.confirm_timeout == timedelta(minutes=2)
    assert config.socket_path == Path("/run/sbx/dispatch.sock")
    assert config.state_path == Path("/var/lib/sbx-frontend/state.json")
    assert config.guild_id == 888888888888888888
    assert config.models == ("opus", "sonnet")


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("discord", "control_channel_id", "<操作用チャンネルのID>"),
        ("socket", "path", "run/sbx/dispatch.sock"),
        ("status", "debounce_seconds", 0),
        ("notice", "body_chars", "1500"),
        ("discord", "guild_id", "<サーバーのID>"),
        ("task", "models", "fake-model"),
        ("task", "models", ["fake model"]),
        ("task", "models", ["fake-model", "fake-model"]),
        ("task", "models", [f"model-{n}" for n in range(26)]),
    ],
)
def test_wrong_frontend_config_is_refused(section: str, key: str, value: object) -> None:
    data = frontend_data()
    data[section][key] = value
    with pytest.raises(fe.FrontendError):
        fe.parse_frontend_config(data)


# --- 文面 ------------------------------------------------------------------------------


def test_notice_puts_ai_text_in_a_code_block() -> None:
    """通知での要約の表示（コードブロック）。中のバッククォートは別の文字に置き換える。"""
    notice = pr.Notice(
        seq=1,
        task=pr.TaskLine("t-20261202-0001", "ai_task", "done", outcome="done"),
        summary="```\n@everyone [x](https://example.invalid)",
        warnings=("外部URLがあります",),
        location_report="fake-report-id",
    )
    post = fe.render_notice(notice, body_chars=1500)
    head, body = post.content.split("\n", 1)
    assert head == "t-20261202-0001（AIの作業）：完了"
    assert body.startswith("```\n") and body.endswith("\n```")
    assert body.count("```") == 2
    assert text.CODE_BLOCK_BACKTICK in body and "fake-report-id" in body
    assert post.allowed_mentions == {"parse": []}


def test_cancel_notice_has_the_reason() -> None:
    notice = pr.Notice(
        seq=1,
        task=pr.TaskLine("t-20261202-0002", "ai_task", "cancelled", cancel_reason="queue_expired"),
    )
    post = fe.render_notice(notice, body_chars=1500)
    assert post.content == "t-20261202-0002（AIの作業）：取り消し（予約の期限切れ）"


def test_long_notice_fits_in_one_post() -> None:
    notice = pr.Notice(
        seq=1,
        task=pr.TaskLine("t-20261202-0001", "ai_task", "done", outcome="partial"),
        summary="あ" * 3000,
        warnings=tuple("い" * 200 for _ in range(20)),
    )
    post = fe.render_notice(notice, body_chars=1500)
    assert text.utf16_len(post.content) <= text.POST_LIMIT


def test_status_shows_active_and_recent_tasks() -> None:
    status = pr.Status(
        active=(pr.TaskLine("t-20261202-0003", "boot_windows", "awaiting_boot"),),
        recent=(pr.TaskLine("t-20261202-0001", "ai_task", "done", outcome="soft_timeout"),),
    )
    assert fe.render_status(status).content == "\n".join(
        [
            "**状態**",
            "終了していない作業：",
            "- t-20261202-0003（Windowsで起動）：Windowsの起動待ち",
            "最近終了した作業：",
            "- t-20261202-0001（AIの作業）：時間切れ",
        ]
    )


def test_long_status_is_cut_with_a_count() -> None:
    lines = tuple(pr.TaskLine(f"t-20261202-{n:04d}", "ai_task", "queued") for n in range(1, 200))
    post = fe.render_status(pr.Status(active=lines, recent=()))
    assert text.utf16_len(post.content) <= text.POST_LIMIT
    assert "（ほか " in post.content


def test_ignored_operation_gets_no_answer() -> None:
    assert fe.render_reply(pr.Reply("ignore"), confirm_timeout=timedelta(minutes=2)) is None


def test_refused_operation_gets_a_short_answer() -> None:
    answer = fe.render_reply(pr.Reply("refused", operation="task"), confirm_timeout=timedelta(2))
    assert answer == fe.Answer(text.Post(fe.REFUSED))


def test_confirmation_answer_has_a_button_hidden_after_the_frontend_timeout() -> None:
    reply = pr.Reply("needs_confirm", operation="shutdown", token="tok", expires="x")
    answer = fe.render_reply(reply, confirm_timeout=timedelta(minutes=2))
    assert answer is not None
    assert answer.confirm == fe.ConfirmButton(token="tok", hide_after=timedelta(minutes=2))
    assert answer.post.content.startswith("電源を切りますか？2分以内")

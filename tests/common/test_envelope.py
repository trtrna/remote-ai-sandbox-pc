"""メッセージの形式のテスト（sbx.common.envelope）"""

import json
from datetime import UTC, datetime, timedelta

import pytest

from sbx.common import envelope as env
from sbx.common import text

BOOT_ID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
EXPIRES = datetime(2026, 12, 2, 10, 5, tzinfo=UTC)


def ai_task_json(**override: object) -> dict[str, object]:
    data: dict[str, object] = {
        "v": 2,
        "type": "task",
        "to": "linux",
        "task_id": "t-20261202-0001",
        "action": "ai_task",
        "source": "gdrive",
        "instruction_id": "fake-instruction-id",
        "spec_id": "fake-spec-id",
        "model": "fake-model",
        "expires": "2026-12-02T10:05:00Z",
    }
    data.update(override)
    return {k: v for k, v in data.items() if v is not _DROP}


_DROP = object()


def post(data: dict[str, object]) -> str:
    return env.PREFIX + json.dumps(data, ensure_ascii=False, separators=(",", ":"))


# --- task_id の形 -----------------------------------------------------------


@pytest.mark.parametrize("task_id", ["t-20261202-0001", "t-00000000-9999"])
def test_valid_task_id(task_id: str) -> None:
    assert env.is_valid_task_id(task_id)


@pytest.mark.parametrize(
    "task_id",
    [
        "../x",
        "t-2026120-1",
        "t-2026120-0001",
        "",
        "t-abcdefgh-0001",
        "t-20261202-0001\n",
        "t-20261202-0001/..",
        "T-20261202-0001",
        "t-２０２６１２０２-０００１",  # 全角の数字
        "t-٢٠٢٦١٢٠٢-٠٠٠١",  # アラビア数字
    ],
)
def test_invalid_task_id(task_id: str) -> None:
    assert not env.is_valid_task_id(task_id)


# --- 読み取り：task -----------------------------------------------------------


def test_parse_ai_task_example_from_spec() -> None:
    msg = env.parse(post(ai_task_json()))
    assert msg == env.Task(
        task_id="t-20261202-0001",
        action="ai_task",
        expires=EXPIRES,
        source="gdrive",
        instruction_id="fake-instruction-id",
        spec_id="fake-spec-id",
        model="fake-model",
    )
    assert msg.to == "linux"


@pytest.mark.parametrize("action", ["boot_windows", "shutdown"])
def test_parse_task_without_ai_fields(action: str) -> None:
    data = {
        "v": 2,
        "type": "task",
        "to": "linux",
        "task_id": "t-20261202-0002",
        "action": action,
        "expires": "2026-12-02T10:05:00Z",
    }
    msg = env.parse(post(data))
    assert isinstance(msg, env.Task)
    assert msg.action == action
    assert msg.model is None


def test_parse_task_with_unknown_action_is_left_to_gate6() -> None:
    data = {
        "v": 2,
        "type": "task",
        "to": "linux",
        "task_id": "t-20261202-0003",
        "action": "format_disk",
        "expires": "2026-12-02T10:05:00Z",
    }
    msg = env.parse(post(data))
    assert isinstance(msg, env.Task)
    assert msg.action == "format_disk"


def test_parse_keeps_to_for_gate4() -> None:
    msg = env.parse(post(ai_task_json(to="pi")))
    assert msg.to == "pi"


# --- 読み取り：壊れたもの ---------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        "",
        "SBX2",
        "SBX2 ",
        "SBX1 {}",
        "sbx2 {}",
        "SBX2{}",
        "SBX2  {}",
        " SBX2 {}",
        "SBX2 {not json}",
        "SBX2 []",
        "SBX2 null",
        'SBX2 {"v":2,"type":"hello"',
        "こんにちは",
    ],
)
def test_broken_messages_are_rejected(content: str) -> None:
    with pytest.raises(env.EnvelopeError):
        env.parse(content)


def test_multi_line_message_is_rejected() -> None:
    with pytest.raises(env.EnvelopeError):
        env.parse(post(ai_task_json()) + "\n追記")


def test_duplicate_keys_are_rejected() -> None:
    content = post(ai_task_json())[:-1] + ',"to":"linux"}'
    with pytest.raises(env.EnvelopeError):
        env.parse(content)


@pytest.mark.parametrize(
    "override",
    [
        {"v": 1},
        {"v": "2"},
        {"v": True},
        {"v": 2.0},
        {"type": "hack"},
        {"type": _DROP},
        {"to": _DROP},
        {"to": 1},
        {"task_id": "../x"},
        {"task_id": "t-2026120-1"},
        {"task_id": ""},
        {"task_id": 1},
        {"task_id": _DROP},
        {"action": _DROP},
        {"action": ""},
        {"action": "AI TASK"},
        {"expires": _DROP},
        {"expires": "2026-12-02T10:05:00"},
        {"expires": "2026-12-02T10:05:00+09:00"},
        {"expires": "2026-12-02 10:05:00Z"},
        {"expires": "2026-12-02T10:05:00.5Z"},
        {"expires": "2026-13-02T10:05:00Z"},
        {"expires": 1764669900},
        {"model": _DROP},
        {"model": ""},
        {"model": None},
        {"instruction_id": ["a"]},
        {"unknown": "x"},
    ],
)
def test_task_with_wrong_shape_is_rejected(override: dict[str, object]) -> None:
    with pytest.raises(env.EnvelopeError):
        env.parse(post(ai_task_json(**override)))


def test_ai_fields_on_other_actions_are_rejected() -> None:
    data = ai_task_json(action="shutdown")
    with pytest.raises(env.EnvelopeError):
        env.parse(post(data))


def test_deeply_nested_json_is_rejected_without_crashing() -> None:
    with pytest.raises(env.EnvelopeError):
        env.parse('SBX2 {"v":' + "[" * 100_000 + "]" * 100_000 + "}")


@pytest.mark.parametrize("field", ["versions", "location"])
def test_nested_objects_do_not_accept_extra_keys(field: str) -> None:
    nested = (
        {"instruction": "a", "spec": "b", "to": "x"}
        if field == "versions"
        else {"report": "a", "artifacts": "b", "to": "x"}
    )
    data = {
        "v": 2,
        "type": "result",
        "to": "pi",
        "task_id": "t-20261202-0001",
        "outcome": "done",
        "summary": "",
        "warnings": [],
        field: nested,
    }
    with pytest.raises(env.EnvelopeError):
        env.parse(post(data))


def test_nan_is_rejected() -> None:
    with pytest.raises(env.EnvelopeError):
        env.parse('SBX2 {"v":NaN}')


# --- 読み取り：ほかの種類 -----------------------------------------------------


def test_parse_hello() -> None:
    data = {"v": 2, "type": "hello", "to": "pi", "boot_id": BOOT_ID, "last_task_id": None}
    assert env.parse(post(data)) == env.Hello(boot_id=BOOT_ID, last_task_id=None)
    data["last_task_id"] = "t-20261202-0001"
    assert env.parse(post(data)) == env.Hello(boot_id=BOOT_ID, last_task_id="t-20261202-0001")


@pytest.mark.parametrize(
    "override",
    [
        {"boot_id": "not-a-uuid"},
        {"boot_id": BOOT_ID.upper()},
        {"last_task_id": "../x"},
        {"last_task_id": _DROP},
    ],
)
def test_hello_with_wrong_shape_is_rejected(override: dict[str, object]) -> None:
    data: dict[str, object] = {
        "v": 2,
        "type": "hello",
        "to": "pi",
        "boot_id": BOOT_ID,
        "last_task_id": None,
    }
    data.update(override)
    data = {k: v for k, v in data.items() if v is not _DROP}
    with pytest.raises(env.EnvelopeError):
        env.parse(post(data))


def test_parse_idle() -> None:
    data = {"v": 2, "type": "idle", "to": "linux", "expires": "2026-12-02T10:05:00Z"}
    data["boot_id"] = BOOT_ID
    assert env.parse(post(data)) == env.Idle(expires=EXPIRES, boot_id=BOOT_ID)


def test_parse_acks() -> None:
    accepted = {
        "v": 2,
        "type": "ack",
        "to": "pi",
        "task_id": "t-20261202-0001",
        "status": "accepted",
        "versions": {"instruction": "md5-a", "spec": "md5-b"},
    }
    assert env.parse(post(accepted)) == env.Ack(
        task_id="t-20261202-0001",
        status="accepted",
        versions=env.Versions(instruction="md5-a", spec="md5-b"),
    )
    rejected = {
        "v": 2,
        "type": "ack",
        "to": "pi",
        "task_id": "t-20261202-0001",
        "status": "rejected",
        "kind": "transient",
        "reason": "busy",
    }
    assert env.parse(post(rejected)) == env.Ack(
        task_id="t-20261202-0001", status="rejected", kind="transient", reason="busy"
    )


@pytest.mark.parametrize(
    "data",
    [
        {"status": "accepted", "kind": "transient", "reason": "busy"},
        {"status": "rejected"},
        {"status": "rejected", "kind": "transient"},
        {"status": "rejected", "kind": "maybe", "reason": "busy"},
        {"status": "rejected", "kind": "permanent", "reason": "Bad Reason!"},
        {"status": "rejected", "kind": "permanent", "reason": "x", "versions": {}},
        {"status": "accepted", "versions": {"instruction": "a"}},
        {"status": "ok"},
    ],
)
def test_ack_with_wrong_shape_is_rejected(data: dict[str, object]) -> None:
    full = {"v": 2, "type": "ack", "to": "pi", "task_id": "t-20261202-0001", **data}
    with pytest.raises(env.EnvelopeError):
        env.parse(post(full))


def test_parse_result() -> None:
    data = {
        "v": 2,
        "type": "result",
        "to": "pi",
        "task_id": "t-20261202-0001",
        "outcome": "done",
        "versions": {"instruction": "md5-a", "spec": "md5-b"},
        "location": {
            "report": "sbx-reports/t-20261202-0001.md",
            "artifacts": "sbx-artifacts/t-20261202-0001/",
        },
        "summary": "[完了](https://e.example)",
        "warnings": ["外部URL"],
    }
    msg = env.parse(post(data))
    assert isinstance(msg, env.Result)
    assert msg.outcome == "done"
    assert msg.summary == "[完了](https://e.example)"
    assert msg.warnings == ("外部URL",)
    assert msg.location == env.Location(
        report="sbx-reports/t-20261202-0001.md", artifacts="sbx-artifacts/t-20261202-0001/"
    )


@pytest.mark.parametrize(
    "outcome",
    ["done", "partial", "soft_timeout", "hard_timeout", "stopped", "limit", "error"],
)
def test_all_seven_outcomes_are_accepted(outcome: str) -> None:
    data = {
        "v": 2,
        "type": "result",
        "to": "pi",
        "task_id": "t-20261202-0001",
        "outcome": outcome,
        "summary": "",
        "warnings": [],
    }
    assert env.parse(post(data)).outcome == outcome


@pytest.mark.parametrize(
    "override",
    [
        {"outcome": "finished"},
        {"summary": _DROP},
        {"warnings": _DROP},
        {"warnings": "x"},
        {"warnings": [1]},
        {"location": {"report": "x"}},
        {"reason": "空白 あり"},
    ],
)
def test_result_with_wrong_shape_is_rejected(override: dict[str, object]) -> None:
    data: dict[str, object] = {
        "v": 2,
        "type": "result",
        "to": "pi",
        "task_id": "t-20261202-0001",
        "outcome": "done",
        "summary": "",
        "warnings": [],
    }
    data.update(override)
    data = {k: v for k, v in data.items() if v is not _DROP}
    with pytest.raises(env.EnvelopeError):
        env.parse(post(data))


# --- 組み立て ---------------------------------------------------------------


def test_encode_task_matches_spec_example() -> None:
    task = env.Task(
        task_id="t-20261202-0001",
        action="ai_task",
        expires=EXPIRES,
        source="gdrive",
        instruction_id="<命令書のID>",
        spec_id="<仕様書のID>",
        model="<モデル名>",
    )
    content = env.encode(task).content
    # 項目の順番と値を固定する。< と > はUnicodeエスケープで表される
    expected = (
        'SBX2 {"v":2,"type":"task","to":"linux","task_id":"t-20261202-0001",'
        '"action":"ai_task","source":"gdrive","instruction_id":"<命令書のID>",'
        '"spec_id":"<仕様書のID>","model":"<モデル名>","expires":"2026-12-02T10:05:00Z"}'
    )
    assert json.loads(content[len(env.PREFIX) :]) == json.loads(expected[len(env.PREFIX) :])
    assert list(json.loads(content[len(env.PREFIX) :])) == list(
        json.loads(expected[len(env.PREFIX) :])
    )


@pytest.mark.parametrize(
    "msg",
    [
        env.Hello(boot_id=BOOT_ID, last_task_id=None),
        env.Hello(boot_id=BOOT_ID, last_task_id="t-20261202-0001"),
        env.Task(task_id="t-20261202-0002", action="shutdown", expires=EXPIRES),
        env.Idle(expires=EXPIRES, boot_id=BOOT_ID),
        env.Ack(task_id="t-20261202-0001", status="accepted"),
        env.Ack(
            task_id="t-20261202-0001",
            status="accepted",
            versions=env.Versions(instruction="a", spec="b"),
        ),
        env.Ack(
            task_id="t-20261202-0001", status="rejected", kind="permanent", reason="unknown_action"
        ),
    ],
)
def test_encode_then_parse_round_trips(msg: env.Message) -> None:
    post_ = env.encode(msg)
    assert post_.allowed_mentions == {"parse": []}
    assert env.parse(post_.content) == msg


def test_encode_refuses_invalid_values() -> None:
    with pytest.raises(env.EnvelopeError):
        env.encode(env.Task(task_id="../x", action="shutdown", expires=EXPIRES))
    with pytest.raises(env.EnvelopeError):
        env.encode(env.Ack(task_id="t-20261202-0001", status="rejected"))


def test_encode_result_must_go_through_text() -> None:
    result = env.Result(task_id="t-20261202-0001", outcome="done", summary="x")
    with pytest.raises(TypeError):
        env.encode(result)


def test_result_with_500_japanese_chars_fits_in_2000() -> None:
    result = env.Result(
        task_id="t-20261202-0001",
        outcome="done",
        summary="日" * 500,
        warnings=("外部URLがあります",),
        versions=env.Versions(instruction="0" * 32, spec="1" * 32),
        location=env.Location(
            report="sbx-reports/t-20261202-0001.md",
            artifacts="sbx-artifacts/t-20261202-0001/",
        ),
    )
    content = env.encode_result(result, summary_limit=500).content
    assert text.utf16_len(content) <= 2000
    # ensure_ascii=False が効いていて、要約は切られていない
    assert env.parse(content).summary == "日" * 500


def test_result_escapes_link_characters_and_round_trips() -> None:
    summary = "[ここ](https://evil.example) を見て <@111111111111111111> `x`"
    result = env.Result(task_id="t-20261202-0001", outcome="done", summary=summary)
    content = env.encode_result(result, summary_limit=500).content
    encoded_summary = content.split('"summary":"', 1)[1].split('","warnings"', 1)[0]
    for ch in "[]()<>`":
        assert ch not in encoded_summary
    assert env.parse(content).summary == summary


def test_result_escaped_summary_still_fits_in_2000() -> None:
    # \uXXXX で6倍に伸びる文字だけの要約
    result = env.Result(
        task_id="t-20261202-0001",
        outcome="done",
        summary="[" * 500,
        warnings=("w1", "w2"),
    )
    content = env.encode_result(result, summary_limit=500).content
    assert text.utf16_len(content) <= 2000
    parsed = env.parse(content)
    assert parsed.summary.startswith("[") and parsed.summary.endswith("…")
    assert parsed.warnings == ("w1", "w2")


def test_result_cuts_warnings_after_summary() -> None:
    result = env.Result(
        task_id="t-20261202-0001",
        outcome="done",
        summary="要約",
        warnings=tuple("<" * 100 + str(i) for i in range(10)),
    )
    content = env.encode_result(result, summary_limit=500).content
    assert text.utf16_len(content) <= 2000
    parsed = env.parse(content)
    assert parsed.summary == ""
    assert parsed.warnings[-1].startswith("（ほか")


def test_result_removes_control_characters_from_ai_text() -> None:
    result = env.Result(
        task_id="t-20261202-0001",
        outcome="done",
        summary="a\x00b‮c\n次の行",
        warnings=("f\x1bile",),
    )
    parsed = env.parse(env.encode_result(result, summary_limit=500).content)
    assert parsed.summary == "abc\n次の行"
    assert parsed.warnings == ("file",)


def test_result_summary_is_limited_to_summary_limit() -> None:
    result = env.Result(task_id="t-20261202-0001", outcome="done", summary="a" * 600)
    parsed = env.parse(env.encode_result(result, summary_limit=500).content)
    assert text.utf16_len(parsed.summary) == 500


# --- 期限 -------------------------------------------------------------------


def test_format_expires() -> None:
    dt = datetime(2026, 12, 2, 10, 5, 0, 999_999, tzinfo=UTC)
    assert env.format_expires(dt) == "2026-12-02T10:05:00Z"


def test_format_expires_refuses_naive_datetime() -> None:
    with pytest.raises(ValueError):
        env.format_expires(datetime(2026, 12, 2, 10, 5))


SKEW = timedelta(seconds=120)


def test_not_expired_before_expires() -> None:
    assert not env.is_expired(EXPIRES, EXPIRES - timedelta(minutes=1), SKEW)


def test_not_expired_within_two_minutes_after() -> None:
    assert not env.is_expired(EXPIRES, EXPIRES + timedelta(seconds=119), SKEW)
    assert not env.is_expired(EXPIRES, EXPIRES + timedelta(seconds=120), SKEW)


def test_expired_more_than_two_minutes_after() -> None:
    assert env.is_expired(EXPIRES, EXPIRES + timedelta(seconds=121), SKEW)


def test_is_expired_refuses_naive_now() -> None:
    with pytest.raises(ValueError):
        env.is_expired(EXPIRES, datetime(2026, 12, 2, 10, 5), SKEW)


def test_result_with_everyone_has_empty_allowed_mentions() -> None:
    result = env.Result(task_id="t-20261202-0001", outcome="done", summary="@everyone 完了")
    post_ = env.encode_result(result, summary_limit=500)
    assert post_.allowed_mentions == {"parse": []}

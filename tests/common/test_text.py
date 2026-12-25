"""AIが作成した文章の処理のテスト（sbx.common.text）"""

import json

import pytest

from sbx.common import text

# --- 制御文字 ---------------------------------------------------------------


def test_control_characters_are_removed() -> None:
    assert text.sanitize("a\x00b\x07c\x1bd\x7fe\x85f") == "abcdef"


def test_newline_and_tab_are_kept() -> None:
    assert text.sanitize("1行め\n\t2行め") == "1行め\n\t2行め"


def test_carriage_return_is_removed() -> None:
    assert text.sanitize("a\r\nb") == "a\nb"


def test_invisible_format_characters_are_removed() -> None:
    # 双方向の上書き、ゼロ幅スペース、BOM
    assert text.sanitize("ab‮cd​ef﻿g⁦h") == "abcdefgh"


def test_lone_surrogates_are_removed() -> None:
    assert text.sanitize("a\ud800b") == "ab"


def test_japanese_and_emoji_are_kept() -> None:
    assert text.sanitize("完了しました🎉") == "完了しました🎉"


# --- 字数（UTF-16の単位） -----------------------------------------------------


def test_length_is_counted_in_utf16_units() -> None:
    assert text.utf16_len("abc") == 3
    assert text.utf16_len("日本語") == 3
    assert text.utf16_len("🎉") == 2


def test_truncate_keeps_short_text() -> None:
    assert text.truncate("短い", 10) == "短い"


def test_truncate_adds_marker_within_limit() -> None:
    out = text.truncate("あ" * 20, 10)
    assert out == "あ" * 9 + "…"
    assert text.utf16_len(out) == 10


def test_truncate_does_not_split_surrogate_pairs() -> None:
    out = text.truncate("🎉" * 10, 6)
    assert out == "🎉🎉…"
    assert text.utf16_len(out) <= 6


def test_truncate_to_zero_is_empty() -> None:
    assert text.truncate("abc", 0) == ""


def test_clean_sanitizes_then_truncates() -> None:
    assert text.clean("a\x00" + "b" * 600, 500) == "a" + "b" * 498 + "…"


# --- 連絡用チャンネルに投稿するJSON ---


def test_board_json_escapes_link_characters_only() -> None:
    value = "[x](https://e.example) <@1> `code` 日本語"
    dumped = text.board_json({"summary": value})
    string_part = dumped[len('{"summary":') : -1]
    for ch in "[]()<>`":
        assert ch not in string_part
    assert "\\u005b" in dumped and "\\u005d" in dumped
    assert "\\u0028" in dumped and "\\u0029" in dumped
    assert "\\u003c" in dumped and "\\u003e" in dumped
    assert "\\u0060" in dumped
    # 日本語は \\uXXXX にならない（ensure_ascii=False が効いている）
    assert "日本語" in dumped


def test_board_json_round_trips_to_original_value() -> None:
    obj = {"summary": "[a](b) <c> `d` 改行\nも", "warnings": ["x[1]", "y"]}
    assert json.loads(text.board_json(obj)) == obj


def test_board_json_has_no_link_characters_left_in_strings() -> None:
    dumped = text.board_json({"s": "[]()<>`"})
    assert dumped == '{"s":"\\u005b\\u005d\\u0028\\u0029\\u003c\\u003e\\u0060"}'


def test_board_json_is_compact_and_single_line() -> None:
    dumped = text.board_json({"a": 1, "b": [True, None], "c": "x\ny"})
    assert dumped == '{"a":1,"b":[true,null],"c":"x\\ny"}'
    assert "\n" not in dumped


# --- 投稿の組み立て ----------------------------------------------------------


def test_post_has_empty_allowed_mentions() -> None:
    post = text.Post("@everyone 終わりました")
    assert post.allowed_mentions == {"parse": []}


def test_post_longer_than_2000_is_refused() -> None:
    with pytest.raises(ValueError):
        text.Post("a" * 2001)
    with pytest.raises(ValueError):
        text.Post("🎉" * 1001)


def test_fit_shortens_summary_before_warnings() -> None:
    def render(summary: str, warnings: list[str]) -> str:
        return text.board_json({"summary": summary, "warnings": warnings})

    out = text.fit(render, "あ" * 3000, ["w1", "w2"], limit=200)
    assert text.utf16_len(out) <= 200
    assert json.loads(out)["warnings"] == ["w1", "w2"]
    assert json.loads(out)["summary"].endswith("…")


def test_fit_drops_warnings_after_summary_is_empty() -> None:
    def render(summary: str, warnings: list[str]) -> str:
        return text.board_json({"summary": summary, "warnings": warnings})

    warnings = [f"warning-{i}-" + "x" * 30 for i in range(20)]
    out = text.fit(render, "要約", warnings, limit=300)
    data = json.loads(out)
    assert text.utf16_len(out) <= 300
    assert data["summary"] == ""
    assert 0 < len(data["warnings"]) < 20
    assert data["warnings"][-1].startswith("（ほか")


def test_fit_refuses_when_nothing_fits() -> None:
    with pytest.raises(ValueError):
        text.fit(lambda s, w: "x" * 100 + s, "a", [], limit=50)


# --- 利用者への通知 ---


def test_notification_puts_summary_in_code_block() -> None:
    post = text.notification("t-20261202-0001 が終わりました", "要約です", summary_limit=500)
    assert post.content == "t-20261202-0001 が終わりました\n```\n要約です\n```"
    assert post.allowed_mentions == {"parse": []}


def test_triple_backticks_in_summary_do_not_close_code_block() -> None:
    post = text.notification("見出し", "前```\n[x](https://e.example)\n後", summary_limit=500)
    body = post.content.split("\n", 1)[1]
    assert body.startswith("```\n") and body.endswith("\n```")
    assert body.count("`") == 6
    assert "｀｀｀" in body


def test_notification_fits_in_2000() -> None:
    post = text.notification("見出し", "長" * 5000, summary_limit=5000)
    assert text.utf16_len(post.content) <= 2000
    assert post.content.endswith("…\n```")


def test_notification_removes_control_characters() -> None:
    post = text.notification("見出し", "a\x00b‮c", summary_limit=500)
    assert "abc" in post.content

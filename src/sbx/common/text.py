"""AIが作成した文章の処理

要約や、警告に含まれるファイル名など、AIが作成した文章は、必ずこのモジュールで処理してから投稿する。

- 制御文字（改行とタブを除く）、表示されない書式文字、不正なサロゲートを取り除く
- 文字数はUTF-16の単位で数える（Discordの上限を超えないように、多めに見積もる）
- 連絡用チャンネルでは、``[ ] ( ) < >`` とバッククォートをUnicodeエスケープで表す
- 利用者への通知では、コードブロックに入れ、バッククォートを全角の ``｀`` に置き換える
- 投稿全体を2,000文字以内に収める。超える場合は、要約、警告の順に短くする
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

#: Discordの1件の投稿の文字数の上限
POST_LIMIT = 2000

#: 省略したことを示す記号
ELLIPSIS = "…"

_KEEP_CONTROLS = frozenset("\n\t")
_REMOVE_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})

#: Unicodeエスケープで表す文字（リンクとして表示されるのを防ぐため）
_BOARD_ESCAPES = {ch: f"\\u{ord(ch):04x}" for ch in "[]()<>`"}

#: コードブロックの中で、バッククォートの代わりに使う文字
CODE_BLOCK_BACKTICK = "｀"  # ｀


def sanitize(value: str) -> str:
    """制御文字と、表示されない書式文字を取り除く。改行とタブは残す。"""
    return "".join(
        ch
        for ch in value
        if ch in _KEEP_CONTROLS or unicodedata.category(ch) not in _REMOVE_CATEGORIES
    )


def utf16_len(value: str) -> int:
    """UTF-16の単位での文字数。U+10000以上の文字は2文字と数える。"""
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in value)


def truncate(value: str, limit: int) -> str:
    """``limit`` 文字以内に短くする。省略した場合は、末尾に「…」を付ける。"""
    if limit < 0:
        raise ValueError("limit must not be negative")
    if utf16_len(value) <= limit:
        return value
    if limit == 0:
        return ""
    budget = limit - utf16_len(ELLIPSIS)
    out: list[str] = []
    used = 0
    for ch in value:
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > budget:
            break
        out.append(ch)
        used += width
    return "".join(out) + ELLIPSIS


def clean(value: str, limit: int) -> str:
    """不要な文字を取り除いてから、上限の文字数に収める。"""
    return truncate(sanitize(value), limit)


def _dump(value: Any) -> str:
    if isinstance(value, str):
        encoded = json.dumps(value, ensure_ascii=False)
        # 1つの文字列のJSON表現では、これらの文字はすべて文字列の内容に含まれる
        return "".join(_BOARD_ESCAPES.get(ch, ch) for ch in encoded)
    if isinstance(value, dict):
        items = []
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be str")
            items.append(f"{_dump(key)}:{_dump(item)}")
        return "{" + ",".join(items) + "}"
    if isinstance(value, list | tuple):
        return "[" + ",".join(_dump(item) for item in value) + "]"
    if value is None or isinstance(value, bool | int):
        return json.dumps(value)
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")


def board_json(obj: dict[str, Any]) -> str:
    """連絡用チャンネルに投稿する1行のJSONを作成する。

    ``[ ] ( ) < >`` とバッククォートだけをUnicodeエスケープで表す。
    JSONとして読み込むと、元の値に戻る。
    """
    return _dump(obj)


@dataclass(frozen=True)
class Post:
    """投稿の内容。メンションの通知は常に無効にする。"""

    content: str
    allowed_mentions: dict[str, list[str]] = field(
        default_factory=lambda: {"parse": []}, init=False
    )

    def __post_init__(self) -> None:
        if utf16_len(self.content) > POST_LIMIT:
            raise ValueError(f"post is longer than {POST_LIMIT}")


def fit(
    render: Callable[[str, list[str]], str],
    summary: str,
    warnings: list[str],
    limit: int = POST_LIMIT,
) -> str:
    """``render(summary, warnings)`` の結果が ``limit`` 文字以内になるように短くする。

    先に要約を短くする。要約を空にしても収まらない場合は、警告を後ろから減らし、
    末尾に省略した件数を付ける。
    """
    out = render(summary, warnings)
    if utf16_len(out) <= limit:
        return out

    # 要約を短くする：収まる最大の長さを二分探索で求める
    low, high = 0, utf16_len(summary)
    best: str | None = None
    while low <= high:
        mid = (low + high) // 2
        candidate = render(truncate(summary, mid), warnings)
        if utf16_len(candidate) <= limit:
            best = candidate
            low = mid + 1
        else:
            high = mid - 1
    if best is not None:
        return best

    # 要約を空にしても収まらない場合：警告を後ろから減らす
    for keep in range(len(warnings) - 1, -1, -1):
        dropped = len(warnings) - keep
        candidate = render("", [*warnings[:keep], f"（ほか {dropped} 件）"])
        if utf16_len(candidate) <= limit:
            return candidate
    candidate = render("", [])
    if utf16_len(candidate) <= limit:
        return candidate
    raise ValueError("post does not fit even without summary and warnings")


def notification(header: str, summary: str, summary_limit: int) -> Post:
    """利用者への通知を作成する。見出しの後に、AIが作成した文章をコードブロックで表示する。"""
    body = clean(summary, summary_limit).replace("`", CODE_BLOCK_BACKTICK)

    def render(value: str, _warnings: list[str]) -> str:
        return f"{header}\n```\n{value}\n```"

    return Post(fit(render, body, []))

"""``dispatch`` が外部とやり取りするためのインターフェース

テストではモックに置き換え、実際のDiscordには接続しない。

- :class:`Board`：Discordの連絡用チャンネル
- :class:`Clock`：現在時刻と、時刻の同期の状態
- :class:`Notifier`：利用者への通知
- :class:`Waker`：PCの起動（Wake-on-LAN）
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from sbx.common import gates, text


class BoardError(RuntimeError):
    """投稿できなかった。"""


@dataclass(frozen=True)
class IncomingPost:
    """連絡用チャンネルに届いた投稿。``message_id`` はDiscordのメッセージID。"""

    message_id: int
    post: gates.BoardPost


class Board(Protocol):
    async def post(self, post: text.Post) -> int:
        """投稿し、メッセージIDを返す。投稿できなければ :class:`BoardError` とする。"""
        ...

    async def next_post(self) -> IncomingPost:
        """次の投稿を待つ（自分の投稿も含む）。"""
        ...


class Clock(Protocol):
    def now(self) -> datetime: ...

    async def sleep(self, seconds: float) -> None: ...

    def synced(self) -> bool:
        """時刻が同期しているかどうかを返す。"""
        ...

    async def wait_synced(self) -> None:
        """時刻が同期するまで待つ。"""
        ...


@dataclass(frozen=True)
class Notice:
    """利用者への通知。詳細は、作業IDを使ってデータベースから読み込む。"""

    task_id: str
    #: ``cancelled``：取り消した、``finished``：終了した
    kind: Literal["cancelled", "finished"]
    #: 取り消しの理由、または作業の結果
    reason: str | None = None


class Notifier(Protocol):
    async def notify(self, notice: Notice) -> None: ...


class Waker(Protocol):
    async def wake(self) -> None:
        """PCを起動する（Wake-on-LAN）。"""
        ...

"""Raspberry Piのテストで使うモック

実際のDiscordには接続しない。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sbx.common import envelope as env
from sbx.common import gates, text
from sbx.pi.ports import BoardError, IncomingPost, Notice

LINUX_BOT = 222222222222222222
BOARD_CHANNEL = 777777777777777777
PI_BOT = 111111111111111111
START = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
#: テスト用のMACアドレスとIPアドレス（文書用に予約された範囲）
WOL_MAC = "00:00:5e:00:53:01"
WINDOWS_IP = "192.0.2.10"
DISPATCH_EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "dispatch.example.toml"


def dispatch_example_text() -> str:
    """``dispatch.example.toml`` の ``<...>`` を、テスト用の値に置き換えたもの"""
    raw = DISPATCH_EXAMPLE.read_text(encoding="utf-8")
    raw = raw.replace("<supervisorのBotのユーザーID>", str(LINUX_BOT))
    raw = raw.replace("<連絡用チャンネルのID>", str(BOARD_CHANNEL))
    raw = raw.replace("<PCの有線LANのMACアドレス>", WOL_MAC)
    return raw.replace("<WindowsのIPアドレス>", WINDOWS_IP)


class FakeClock:
    """時刻を自由に進める。時刻が合ったかどうかも決められる。"""

    def __init__(self, now: datetime = START, *, synced: bool = True) -> None:
        self._now = now
        self._synced = asyncio.Event()
        if synced:
            self._synced.set()

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)

    async def sleep(self, seconds: float) -> None:
        for _ in range(5):
            await asyncio.sleep(0)
        self.advance(seconds)

    def synced(self) -> bool:
        return self._synced.is_set()

    def set_synced(self) -> None:
        self._synced.set()

    async def wait_synced(self) -> None:
        await self._synced.wait()


class FakeBoard:
    """連絡用チャンネルのモック。投稿を記録し、任意の送信元からの投稿を再現する。"""

    def __init__(self) -> None:
        self.posts: list[text.Post] = []
        self.fail: Callable[[str], bool] = lambda _content: False
        self._queue: asyncio.Queue[IncomingPost] = asyncio.Queue()
        self._next_id = 5000

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    def incoming(
        self, content: str, *, author: int = LINUX_BOT, webhook: int | None = None
    ) -> IncomingPost:
        post = gates.BoardPost(author_id=author, webhook_id=webhook, content=content)
        return IncomingPost(message_id=self._id(), post=post)

    def push(self, content: str, *, author: int = LINUX_BOT, webhook: int | None = None) -> None:
        self._queue.put_nowait(self.incoming(content, author=author, webhook=webhook))

    async def post(self, post: text.Post) -> int:
        assert isinstance(post, text.Post)
        assert post.allowed_mentions == {"parse": []}
        if self.fail(post.content):
            raise BoardError("fake post failure")
        self.posts.append(post)
        return self._id()

    async def next_post(self) -> IncomingPost:
        return await self._queue.get()

    def messages(self) -> list[env.Message]:
        return [env.parse(p.content) for p in self.posts]

    def tasks(self) -> list[env.Task]:
        return [m for m in self.messages() if isinstance(m, env.Task)]

    def idles(self) -> list[env.Idle]:
        return [m for m in self.messages() if isinstance(m, env.Idle)]


class FakeNotifier:
    """利用者への通知のモック"""

    def __init__(self) -> None:
        self.notices: list[Notice] = []

    async def notify(self, notice: Notice) -> None:
        self.notices.append(notice)


class FakeWaker:
    """PCの起動のモック"""

    def __init__(self) -> None:
        self.woken = 0
        self.fail = False

    async def wake(self) -> None:
        if self.fail:
            raise OSError("fake wake failure")
        self.woken += 1


class FakeChat:
    """操作用チャンネルと状態表示用チャンネルのモック"""

    def __init__(self) -> None:
        self.messages: dict[int, tuple[int, str]] = {}
        self.pinned: list[tuple[int, int]] = []
        self.edits: list[int] = []
        self._next_id = 7000

    def in_channel(self, channel_id: int) -> list[str]:
        return [content for channel, content in self.messages.values() if channel == channel_id]

    async def send(self, channel_id: int, post: text.Post) -> int:
        assert post.allowed_mentions == {"parse": []}
        self._next_id += 1
        self.messages[self._next_id] = (channel_id, post.content)
        return self._next_id

    async def edit(self, channel_id: int, message_id: int, post: text.Post) -> None:
        from sbx.pi.frontend import ChatError

        if message_id not in self.messages:
            raise ChatError("fake: message is gone")
        self.messages[message_id] = (channel_id, post.content)
        self.edits.append(message_id)

    async def pin(self, channel_id: int, message_id: int) -> None:
        self.pinned.append((channel_id, message_id))

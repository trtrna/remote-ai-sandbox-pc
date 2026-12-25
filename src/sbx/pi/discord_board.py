"""Discordの連絡用チャンネルへの接続（:class:`~sbx.pi.ports.Board` の実装）

``dispatch`` のBotとして接続する。``supervisor`` のBotの投稿を読むために、
Message Content Intentを有効にする。

停止していた間の投稿は、起動時と再接続時に、最後に受信した投稿の次から古い順に読み込む。
同じ投稿を重複して処理しないようにする。
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from typing import Any, Final

import discord

from sbx.common import gates, text
from sbx.pi.ports import BoardError, IncomingPost

log = logging.getLogger(__name__)

#: 重複を防ぐために記憶しておく、受信済みの投稿の件数
_REMEMBER: Final = 1000


def intents() -> discord.Intents:
    """必要なIntentだけを有効にする。"""
    wanted = discord.Intents.none()
    wanted.guilds = True
    wanted.guild_messages = True
    wanted.message_content = True
    return wanted


def incoming(message: Any) -> IncomingPost:
    post = gates.BoardPost(
        author_id=int(message.author.id),
        webhook_id=None if message.webhook_id is None else int(message.webhook_id),
        content=str(message.content),
    )
    return IncomingPost(message_id=int(message.id), post=post)


class DiscordBoard:
    """``client`` には ``get_channel`` と ``fetch_channel`` が必要（テストではモックを使う）。"""

    def __init__(
        self, client: Any, channel_id: int, *, last_message_id: int | None, catchup_limit: int
    ) -> None:
        self.client = client
        self.channel_id = channel_id
        self.catchup_limit = catchup_limit
        self.last_message_id = last_message_id
        self._queue: asyncio.Queue[IncomingPost] = asyncio.Queue()
        self._seen: deque[int] = deque(maxlen=_REMEMBER)
        self._seen_set: set[int] = set()

    async def _channel(self) -> Any:
        channel = self.client.get_channel(self.channel_id)
        if channel is None:
            channel = await self.client.fetch_channel(self.channel_id)
        return channel

    def _offer(self, message: Any) -> None:
        message_id = int(message.id)
        if message_id in self._seen_set:
            return
        if len(self._seen) == self._seen.maxlen:
            self._seen_set.discard(self._seen[0])
        self._seen.append(message_id)
        self._seen_set.add(message_id)
        if self.last_message_id is None or message_id > self.last_message_id:
            self.last_message_id = message_id
        self._queue.put_nowait(incoming(message))

    # --- discord.py のイベント ---

    async def on_ready(self) -> None:
        """接続時と再接続時に、停止していた間の投稿を古い順に読み込む。"""
        if self.last_message_id is None:
            log.info("no board post is known yet: reading only new posts")
            return
        channel = await self._channel()
        after = discord.Object(id=self.last_message_id)
        count = 0
        async for message in channel.history(
            limit=self.catchup_limit, after=after, oldest_first=True
        ):
            self._offer(message)
            count += 1
        if count >= self.catchup_limit:
            log.warning("read %d missed board posts: there may be more", count)
        elif count:
            log.info("read %d missed board posts", count)

    async def on_message(self, message: Any) -> None:
        if int(message.channel.id) != self.channel_id:
            return
        self._offer(message)

    # --- Board ---

    async def post(self, post: text.Post) -> int:
        try:
            channel = await self._channel()
            sent = await channel.send(post.content, allowed_mentions=discord.AllowedMentions.none())
        except discord.DiscordException as exc:
            raise BoardError(f"could not post to the board: {type(exc).__name__}") from exc
        return int(sent.id)

    async def next_post(self) -> IncomingPost:
        return await self._queue.get()

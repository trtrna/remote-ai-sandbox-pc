"""Discordの連絡用チャンネルへの接続（:class:`~sbx.linux.ports.Board` の実装）

``supervisor`` のBotとして接続する。``dispatch`` のBotの投稿を読むために、
Message Content Intentを有効にする。

接続した後に届いた投稿だけを扱い、過去の投稿は読み込まない。再接続した場合も同じ。
接続の制限時間は ``supervisor`` が管理する。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import discord

from sbx.common import gates, text
from sbx.linux.ports import BoardError, IncomingPost

log = logging.getLogger(__name__)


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

    def __init__(self, client: Any, channel_id: int) -> None:
        self.client = client
        self.channel_id = channel_id
        self._ready = asyncio.Event()
        self._queue: asyncio.Queue[IncomingPost] = asyncio.Queue()

    async def _channel(self) -> Any:
        channel = self.client.get_channel(self.channel_id)
        if channel is None:
            channel = await self.client.fetch_channel(self.channel_id)
        return channel

    # --- discord.py のイベント ---

    async def on_ready(self) -> None:
        """連絡用チャンネルを読めることを確認してから、接続済みとする。"""
        try:
            await self._channel()
        except discord.DiscordException:
            log.exception("cannot open the board channel")
            return
        if not self._ready.is_set():
            log.info("connected to the board")
        self._ready.set()

    async def on_message(self, message: Any) -> None:
        if not self._ready.is_set():
            return
        if int(message.channel.id) != self.channel_id:
            return
        self._queue.put_nowait(incoming(message))

    # --- Board ---

    async def connect(self) -> None:
        await self._ready.wait()

    async def post(self, post: text.Post) -> int:
        try:
            channel = await self._channel()
            sent = await channel.send(post.content, allowed_mentions=discord.AllowedMentions.none())
        except discord.DiscordException as exc:
            raise BoardError(f"could not post to the board: {type(exc).__name__}") from exc
        return int(sent.id)

    async def next_post(self) -> IncomingPost:
        return await self._queue.get()

"""利用者が操作するDiscordの画面（:class:`~sbx.pi.frontend.Chat` の実装と、コマンド、確認ボタン）

- コマンドは、非公開サーバーの管理者だけが実行できる。``frontend`` の起動時に登録する
- 応答は、実行した利用者にだけ表示する。登録されていない利用者には応答しない
- ``/task`` のモデルは設定から選択する。設定が空の場合は ``/task`` を登録しない
- 確認ボタンは、期限が過ぎると非表示にする（有効かどうかは ``dispatch`` が判断する）
- 指示した利用者がボタンを押すと、確認のメッセージを結果に置き換える。
  別の利用者が押した場合は、その利用者にだけ結果を表示し、ボタンは残す
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Final

import discord
from discord import app_commands

from sbx.common import text
from sbx.pi.frontend import Answer, ChatError, Frontend, FrontendConfig

log = logging.getLogger(__name__)

SERVICE: Final = "discord"
_NO_MENTIONS: Final = discord.AllowedMentions.none()


def intents() -> discord.Intents:
    """投稿の内容を読む必要がないため、最小限のIntentだけを有効にする。"""
    wanted = discord.Intents.none()
    wanted.guilds = True
    return wanted


class DiscordChat:
    """操作用チャンネルと状態表示用チャンネルへの投稿"""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def _channel(self, channel_id: int) -> Any:
        channel = self.client.get_channel(channel_id)
        if channel is None:
            channel = await self.client.fetch_channel(channel_id)
        return channel

    async def send(self, channel_id: int, post: text.Post) -> int:
        channel = await self._channel(channel_id)
        sent = await channel.send(post.content, allowed_mentions=_NO_MENTIONS)
        return int(sent.id)

    async def edit(self, channel_id: int, message_id: int, post: text.Post) -> None:
        channel = await self._channel(channel_id)
        try:
            await channel.get_partial_message(message_id).edit(
                content=post.content, allowed_mentions=_NO_MENTIONS
            )
        except discord.NotFound as exc:
            raise ChatError("the message is gone") from exc

    async def pin(self, channel_id: int, message_id: int) -> None:
        channel = await self._channel(channel_id)
        await channel.get_partial_message(message_id).pin()


# --- 応答 ---


async def respond(interaction: Any, frontend: Frontend, answer: Answer | None) -> None:
    """実行した利用者にだけ応答を表示する。``None`` の場合は応答しない。"""
    if answer is None:
        return
    if answer.confirm is None:
        await interaction.response.send_message(
            answer.post.content, ephemeral=True, allowed_mentions=_NO_MENTIONS
        )
        return
    view = ConfirmView(
        frontend,
        token=answer.confirm.token,
        owner_id=int(interaction.user.id),
        timeout=answer.confirm.hide_after.total_seconds(),
    )
    await interaction.response.send_message(
        answer.post.content, ephemeral=True, allowed_mentions=_NO_MENTIONS, view=view
    )
    view.interaction = interaction


class ConfirmView(discord.ui.View):
    def __init__(self, frontend: Frontend, *, token: str, owner_id: int, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.frontend = frontend
        self.token = token
        self.owner_id = owner_id
        #: 確認のメッセージを表示した操作（期限後にボタンを非表示にするために使う）
        self.interaction: Any = None

    @discord.ui.button(label="実行する", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: Any, _button: discord.ui.Button[Any]) -> None:
        await self.pressed(interaction)

    async def pressed(self, interaction: Any) -> None:
        answer = await self.frontend.press(SERVICE, str(interaction.user.id), self.token)
        if answer is None:
            return
        if int(interaction.user.id) != self.owner_id:
            await interaction.response.send_message(
                answer.post.content, ephemeral=True, allowed_mentions=_NO_MENTIONS
            )
            return
        self.stop()
        await interaction.response.edit_message(
            content=answer.post.content, view=None, allowed_mentions=_NO_MENTIONS
        )

    async def on_timeout(self) -> None:
        if self.interaction is None:
            return
        with contextlib.suppress(discord.DiscordException):
            await self.interaction.edit_original_response(view=None)


# --- コマンド ---


def build_commands(
    tree: app_commands.CommandTree[Any], frontend: Frontend, config: FrontendConfig
) -> list[str]:
    """コマンドを作成して登録し、その名前を返す。"""
    guild = discord.Object(id=config.guild_id)
    added: list[str] = []

    def add(command: app_commands.Command[Any, Any, Any]) -> None:
        command.default_permissions = discord.Permissions(administrator=True)
        command.guild_only = True
        tree.add_command(command, guild=guild)
        added.append(command.name)

    async def ask(interaction: Any, operation: str, args: dict[str, str] | None = None) -> None:
        answer = await frontend.command(SERVICE, str(interaction.user.id), operation, args)
        await respond(interaction, frontend, answer)

    @app_commands.command(name="status", description="現在の状態を表示する")
    async def status(interaction: discord.Interaction) -> None:
        await ask(interaction, "status")

    @app_commands.command(name="start", description="PCを起動する")
    async def start(interaction: discord.Interaction) -> None:
        await ask(interaction, "start")

    @app_commands.command(name="cancel", description="開始前の作業を取り消す")
    @app_commands.describe(task_id="作業ID（例：t-20260101-0001）")
    async def cancel(interaction: discord.Interaction, task_id: str) -> None:
        await ask(interaction, "cancel", {"task_id": task_id})

    @app_commands.command(name="windows", description="Windowsで起動する（確認ボタンあり）")
    async def windows(interaction: discord.Interaction) -> None:
        await ask(interaction, "windows")

    @app_commands.command(name="shutdown", description="電源を切る（確認ボタンあり）")
    async def shutdown(interaction: discord.Interaction) -> None:
        await ask(interaction, "shutdown")

    for command in (status, start, cancel, windows, shutdown):
        add(command)

    if config.models:
        choices = [app_commands.Choice(name=m, value=m) for m in config.models]

        @app_commands.command(name="task", description="AIの作業を予約する")
        @app_commands.describe(
            instruction="指示のGoogle DriveのファイルID",
            spec="仕様のGoogle DriveのファイルID",
            model="使用するモデル",
        )
        @app_commands.choices(model=choices)
        async def task(
            interaction: discord.Interaction,
            instruction: str,
            spec: str,
            model: app_commands.Choice[str],
        ) -> None:
            args = {"instruction": instruction, "spec": spec, "model": model.value}
            await ask(interaction, "task", args)

        add(task)
    else:
        log.warning("task.models is empty: /task is not registered")
    return added


class FrontendClient(discord.Client):
    """``frontend`` のBot。起動するたびにコマンドを登録する。"""

    def __init__(self, config: FrontendConfig) -> None:
        super().__init__(intents=intents(), allowed_mentions=_NO_MENTIONS)
        self.config = config
        self.tree: app_commands.CommandTree[Any] = app_commands.CommandTree(self)
        self.frontend: Frontend | None = None

    async def setup_hook(self) -> None:
        assert self.frontend is not None  # noqa: S101
        names = build_commands(self.tree, self.frontend, self.config)
        await self.tree.sync(guild=discord.Object(id=self.config.guild_id))
        log.info("registered commands: %s", ", ".join(names))

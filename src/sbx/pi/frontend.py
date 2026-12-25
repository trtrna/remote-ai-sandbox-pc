"""利用者とのやり取り

コマンドと確認ボタンを :mod:`sbx.pi.protocol` の形式に変換し、``dispatch`` に渡す。
作業の状態は直接変更せず、連絡用チャンネルにも投稿しない。

- 通知は ``dispatch`` との接続を維持して受け取る。接続していない間の通知は、再接続したときに受け取る
- 状態の表示は、ピン留めした1件のメッセージを更新する。短時間の変更はまとめて反映する
- Discordへの投稿は :class:`Chat` を通して行い、テストではモックに置き換える

応答は :class:`Answer` で返し、実行した利用者にだけ表示する。
登録されていない利用者には応答しない（``None``）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Final, Protocol

from sbx.common import text
from sbx.pi import protocol as pr

log = logging.getLogger(__name__)

ACTION_LABELS: Final = {
    "ai_task": "AIの作業",
    "boot_windows": "Windowsで起動",
    "shutdown": "電源オフ",
}
STATE_LABELS: Final = {
    "queued": "開始待ち",
    "posted": "指示を送信済み",
    "accepted": "作業中",
    "awaiting_boot": "Windowsの起動待ち",
    "done": "完了",
    "cancelled": "取り消し済み",
}
OUTCOME_LABELS: Final = {
    "done": "完了",
    "partial": "完了（報告なし）",
    "soft_timeout": "時間切れ",
    "hard_timeout": "時間切れ（強制終了）",
    "stopped": "電源オフにより中止",
    "limit": "AIの利用上限に到達",
    "error": "エラー",
}
CANCEL_LABELS: Final = {
    "user": "利用者の操作",
    "permanent": "PCが拒否",
    "too_many_rejections": "繰り返し拒否された",
    "queue_expired": "予約の期限切れ",
    "no_response": "応答なし",
    "boot_expired": "Windowsの起動を確認できない",
    "boot_windows": "Windowsでの起動を優先",
    "limit": "AIの利用上限に到達",
    "expired": "応答がないため期限切れ",
}
REFUSED: Final = "この操作を行う権限がありません。"
UNREACHABLE: Final = "現在は受け付けられません（dispatch に接続できません）。"
_CONFIRM_QUESTIONS: Final = {
    "windows": "Windowsで起動しますか？",
    "shutdown": "電源を切りますか？",
}
_INVALID: Final = {
    "other_person": "指示した利用者だけが押せます。",
    "expired": "確認の期限が過ぎました。もう一度コマンドを実行してください。",
    "unknown": "この確認ボタンは無効です。",
    "unknown_task": "指定した作業はありません。",
    "too_long": "引数が長すぎます。",
}


class FrontendError(ValueError):
    """設定の形式が正しくない。"""


class ChatError(RuntimeError):
    """投稿または更新できなかった（メッセージが削除されていた場合など）。"""


# --- 設定 ---


#: Discordのコマンドで指定できる選択肢の上限
MAX_CHOICES: Final = 25


@dataclass(frozen=True)
class FrontendConfig:
    guild_id: int
    control_channel_id: int
    status_channel_id: int
    #: 確認ボタンを表示する時間（有効かどうかは ``dispatch`` が判断する）
    confirm_timeout: timedelta
    socket_path: Path
    reconnect: timedelta
    #: 状態の表示を更新する間隔
    debounce: timedelta
    #: 通知に含める文字数
    notice_body_chars: int
    state_path: Path
    #: ``/task`` で選択できるモデル。空の場合は ``/task`` を登録しない
    models: tuple[str, ...] = ()


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name)
    if not isinstance(value, dict):
        raise FrontendError(f"[{name}] is missing")
    return value


def _positive(section: dict[str, Any], name: str, key: str) -> int:
    value = section.get(key)
    if type(value) is not int or value < 1:
        raise FrontendError(f"{name}.{key} must be a positive integer")
    return value


def _discord_id(section: dict[str, Any], name: str, key: str) -> int:
    value = section.get(key)
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        raise FrontendError(f"{name}.{key} must be a Discord ID written as a string of digits")
    return int(value)


def _path(section: dict[str, Any], name: str, key: str) -> Path:
    value = section.get(key)
    if not isinstance(value, str) or not value.startswith("/"):
        raise FrontendError(f"{name}.{key} must be an absolute path")
    return Path(value)


def parse_frontend_config(data: dict[str, Any]) -> FrontendConfig:
    discord = _section(data, "discord")
    confirm = _section(data, "confirm")
    socket = _section(data, "socket")
    status = _section(data, "status")
    notice = _section(data, "notice")
    paths = _section(data, "paths")
    task = _section(data, "task")
    models = task.get("models")
    if (
        not isinstance(models, list)
        or len(models) > MAX_CHOICES
        or len(set(models)) != len(models)
        or not all(isinstance(m, str) and pr.is_arg_value(m) for m in models)
    ):
        raise FrontendError(f"task.models must be up to {MAX_CHOICES} different model names")
    return FrontendConfig(
        guild_id=_discord_id(discord, "discord", "guild_id"),
        control_channel_id=_discord_id(discord, "discord", "control_channel_id"),
        status_channel_id=_discord_id(discord, "discord", "status_channel_id"),
        confirm_timeout=timedelta(seconds=_positive(confirm, "confirm", "timeout_seconds")),
        socket_path=_path(socket, "socket", "path"),
        reconnect=timedelta(seconds=_positive(socket, "socket", "reconnect_seconds")),
        debounce=timedelta(seconds=_positive(status, "status", "debounce_seconds")),
        notice_body_chars=_positive(notice, "notice", "body_chars"),
        state_path=_path(paths, "paths", "state"),
        models=tuple(models),
    )


def load_frontend_config(path: Path) -> FrontendConfig:
    with path.open("rb") as handle:
        return parse_frontend_config(tomllib.load(handle))


# --- インターフェース ---


class Chat(Protocol):
    """Discordの操作用チャンネルと状態表示用チャンネル"""

    async def send(self, channel_id: int, post: text.Post) -> int:
        """投稿し、メッセージIDを返す。"""
        ...

    async def edit(self, channel_id: int, message_id: int, post: text.Post) -> None:
        """メッセージを更新する。メッセージがなければ :class:`ChatError` とする。"""
        ...

    async def pin(self, channel_id: int, message_id: int) -> None: ...


class DispatchLink(Protocol):
    async def request(self, request: pr.Command | pr.Press | pr.StatusQuery) -> pr.Reply: ...

    def subscribe(self, after: int | None) -> AsyncIterator[pr.Notice | pr.Changed]: ...


class SocketLink:
    """``dispatch`` のソケットに接続する。1回の要求ごとに接続する。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    async def _open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.open_unix_connection(os.fspath(self.path), limit=pr.MAX_LINE_BYTES)

    async def request(self, request: pr.Command | pr.Press | pr.StatusQuery) -> pr.Reply:
        reader, writer = await self._open()
        try:
            writer.write(pr.encode(request.to_dict()))
            await writer.drain()
            message = await pr.read(reader)
            if message is None:
                raise pr.ProtocolError("dispatch closed without a reply")
            return pr.parse_reply(message)
        finally:
            await _close(writer)

    async def subscribe(self, after: int | None) -> AsyncIterator[pr.Notice | pr.Changed]:
        reader, writer = await self._open()
        try:
            writer.write(pr.encode(pr.Subscribe(after=after).to_dict()))
            await writer.drain()
            while (message := await pr.read(reader)) is not None:
                yield pr.parse_stream(message)
        finally:
            await _close(writer)


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(ConnectionError, OSError):
        await writer.wait_closed()


# --- 保存する情報 ---


@dataclass
class FrontendState:
    """状態表示に使う情報（``/var/lib/sbx-frontend/state.json``）"""

    pin_message_id: int | None = None
    last_notice: int | None = None

    @classmethod
    def load(cls, path: Path) -> FrontendState:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError):
            log.warning("could not read %s: starting fresh", path)
            return cls()
        if not isinstance(data, dict):
            return cls()
        pin, last = data.get("pin_message_id"), data.get("last_notice")
        return cls(
            pin_message_id=pin if type(pin) is int else None,
            last_notice=last if type(last) is int else None,
        )

    def save(self, path: Path) -> None:
        """一時ファイルに書き込んでから置き換える。"""
        body = json.dumps(
            {"pin_message_id": self.pin_message_id, "last_notice": self.last_notice},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        temp = path.with_name(path.name + ".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, body.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


# --- 表示する文章 ---


def _label(table: dict[str, str], code: str | None) -> str:
    if code is None:
        return ""
    return table.get(code, code)


def _line(task: pr.TaskLine) -> str:
    action = _label(ACTION_LABELS, task.action)
    if task.state == "cancelled":
        how = f"取り消し（{_label(CANCEL_LABELS, task.cancel_reason)}）"
    elif task.state == "done" and task.outcome is not None:
        how = _label(OUTCOME_LABELS, task.outcome)
    else:
        how = _label(STATE_LABELS, task.state)
    return f"{task.task_id}（{action}）：{how}"


def _fit_lines(head: list[str], items: list[str]) -> str:
    """後ろの項目から省略し、投稿の上限に収める。"""
    for keep in range(len(items), -1, -1):
        lines = [*head, *items[:keep]]
        if keep < len(items):
            lines.append(f"（ほか {len(items) - keep} 件）")
        body = "\n".join(lines)
        if text.utf16_len(body) <= text.POST_LIMIT:
            return body
    raise ValueError("status does not fit")


def render_status(status: pr.Status) -> text.Post:
    """状態の表示を作成する。AIが作成した文章は含まない。"""
    head = ["**状態**"]
    items = ["終了していない作業："]
    items += [f"- {_line(t)}" for t in status.active] or ["- なし"]
    items.append("最近終了した作業：")
    items += [f"- {_line(t)}" for t in status.recent] or ["- なし"]
    return text.Post(_fit_lines(head, items))


def render_notice(notice: pr.Notice, *, body_chars: int) -> text.Post:
    """結果の通知を作成する。要約、警告、保存先はコードブロックに入れる。"""
    header = _line(notice.task)
    if notice.result_reason is not None:
        header += f"（{notice.result_reason}）"
    parts: list[str] = []
    if notice.summary:
        parts.append(notice.summary)
    if notice.warnings:
        parts.append("警告：\n" + "\n".join(f"- {w}" for w in notice.warnings))
    if notice.location_report or notice.location_artifacts:
        parts.append(
            f"保存先：報告 {notice.location_report or 'なし'}、"
            f"成果物 {notice.location_artifacts or 'なし'}"
        )
    if not parts:
        return text.Post(header)
    return text.notification(header, "\n\n".join(parts), body_chars)


@dataclass(frozen=True)
class ConfirmButton:
    token: str
    #: この時間が過ぎたら、ボタンを非表示にする
    hide_after: timedelta


@dataclass(frozen=True)
class Answer:
    """実行した利用者にだけ表示する応答"""

    post: text.Post
    confirm: ConfirmButton | None = None


def render_reply(reply: pr.Reply, *, confirm_timeout: timedelta) -> Answer | None:
    match reply.outcome:
        case "ignore":
            return None
        case "refused":
            return Answer(text.Post(REFUSED))
        case "needs_confirm":
            assert reply.operation is not None and reply.token is not None  # noqa: S101
            question = _CONFIRM_QUESTIONS[reply.operation]
            minutes = int(confirm_timeout.total_seconds() // 60)
            return Answer(
                text.Post(f"{question}{minutes}分以内に確認ボタンを押してください。"),
                ConfirmButton(token=reply.token, hide_after=confirm_timeout),
            )
        case "invalid":
            if reply.reason == "not_queued":
                return Answer(
                    text.Post(f"{reply.task_id} は開始前の作業ではないため、取り消せません。")
                )
            return Answer(text.Post(_INVALID.get(reply.reason or "", "受け付けられませんでした。")))
        case "error":
            if reply.reason == "not_ready":
                return Answer(text.Post("現在は受け付けられません（時刻が同期していません）。"))
            if reply.reason == "wake_failed":
                return Answer(text.Post("PCに起動の信号を送れませんでした。"))
            return Answer(text.Post("現在は受け付けられません。"))
        case "ok":
            return Answer(_ok(reply))
    raise ValueError(f"unknown outcome: {reply.outcome}")


def _ok(reply: pr.Reply) -> text.Post:
    match reply.operation:
        case "status" | None if reply.status is not None:
            return render_status(reply.status)
        case "task":
            return text.Post(f"AIの作業を予約しました（{reply.task_id}）。")
        case "start":
            return text.Post("PCに起動の信号を送りました。")
        case "cancel":
            return text.Post(f"{reply.task_id} を取り消しました。")
        case "windows":
            if reply.reason == "wake_failed":
                return text.Post(
                    f"Windowsでの起動を予約しましたが、PCに起動の信号を送れませんでした（{reply.task_id}）。"
                )
            return text.Post(f"Windowsでの起動を予約しました（{reply.task_id}）。")
        case "shutdown":
            return text.Post(f"電源オフの指示を送りました（{reply.task_id}）。")
    raise ValueError("unexpected ok reply")


# --- 本体 ---


class Frontend:
    def __init__(
        self,
        *,
        config: FrontendConfig,
        link: DispatchLink,
        chat: Chat,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config
        self.link = link
        self.chat = chat
        self.sleep = sleep
        self.state = FrontendState.load(config.state_path)
        self._dirty = asyncio.Event()

    # --- 利用者の操作 ---

    async def command(
        self, service: str, user_id: str, operation: str, args: dict[str, str] | None = None
    ) -> Answer | None:
        """コマンドを変換して ``dispatch`` に渡す。"""
        request = pr.Command(service=service, user_id=user_id, operation=operation, args=args or {})
        return await self._ask(request)

    async def press(self, service: str, user_id: str, token: str) -> Answer | None:
        """押された確認ボタンの情報を ``dispatch`` に渡す。"""
        return await self._ask(pr.Press(service=service, user_id=user_id, token=token))

    async def _ask(self, request: pr.Command | pr.Press) -> Answer | None:
        try:
            # 送る前に形式を確認する（dispatch でも確認する）
            pr.parse_request(pr.decode(pr.encode(request.to_dict())))
        except pr.ProtocolError:
            log.warning("refused a broken %s", type(request).__name__)
            return Answer(text.Post("入力の形式が正しくありません。"))
        try:
            reply = await self.link.request(request)
        except (OSError, pr.ProtocolError):
            log.exception("could not reach dispatch")
            return Answer(text.Post(UNREACHABLE))
        return render_reply(reply, confirm_timeout=self.config.confirm_timeout)

    # --- 通知と状態の表示 ---

    async def run(self) -> None:
        """通知を受け取り続け、状態が変わったら表示を更新する。"""
        pin = asyncio.ensure_future(self._keep_pin())
        try:
            while True:
                await self.listen_once()
                await self.sleep(self.config.reconnect.total_seconds())
        finally:
            pin.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pin

    async def listen_once(self) -> None:
        """1回接続し、切断されるまで通知を受け取る。"""
        try:
            self._dirty.set()  # 接続していない間に変わった可能性がある
            async for item in self.link.subscribe(self.state.last_notice):
                if isinstance(item, pr.Notice):
                    await self._post_notice(item)
                self._dirty.set()
        except (OSError, pr.ProtocolError):
            log.warning("lost the notice stream from dispatch")

    async def _post_notice(self, notice: pr.Notice) -> None:
        post = render_notice(notice, body_chars=self.config.notice_body_chars)
        try:
            await self.chat.send(self.config.control_channel_id, post)
        except Exception:
            # 投稿に失敗しても次に進む（同じ通知を繰り返さないため）
            log.exception("could not post the notice for %s", notice.task.task_id)
        self.state.last_notice = notice.seq
        self.state.save(self.config.state_path)

    async def _keep_pin(self) -> None:
        while True:
            await self._dirty.wait()
            await self.sleep(self.config.debounce.total_seconds())
            self._dirty.clear()
            try:
                await self.refresh_pin()
            except Exception:
                log.exception("could not refresh the pinned status")

    async def refresh_pin(self) -> None:
        """状態を取得し、ピン留めしたメッセージを更新する。なければ新しく投稿してピン留めする。"""
        reply = await self.link.request(pr.StatusQuery())
        if reply.status is None:
            raise pr.ProtocolError("status reply without status")
        post = render_status(reply.status)
        channel = self.config.status_channel_id
        if self.state.pin_message_id is not None:
            try:
                await self.chat.edit(channel, self.state.pin_message_id, post)
                return
            except ChatError:
                log.warning("the pinned status is gone: posting a new one")
        message_id = await self.chat.send(channel, post)
        await self.chat.pin(channel, message_id)
        self.state.pin_message_id = message_id
        self.state.save(self.config.state_path)

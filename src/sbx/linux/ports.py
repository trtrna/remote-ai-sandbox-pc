"""``supervisor`` が外部とやり取りするためのインターフェース

テストではモックに置き換え、実際のネットワークやsystemdを使わずに検証する。

- :class:`Board`：Discordの連絡用チャンネル
- :class:`System`：サービスの状態と起動、空き容量、電源の操作
- :class:`Clock`：現在時刻と待機
- :class:`Drive`：Google Driveの読み書き
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from sbx.common import gates, text


class BoardError(RuntimeError):
    """投稿できなかった。"""


@dataclass(frozen=True)
class IncomingPost:
    """連絡用チャンネルに届いた投稿。``message_id`` は新しい投稿ほど大きい。"""

    message_id: int
    post: gates.BoardPost


class Board(Protocol):
    async def connect(self) -> None:
        """Discordに接続し、連絡用チャンネルを読めるようになるまで待つ。"""
        ...

    async def post(self, post: text.Post) -> int:
        """投稿し、メッセージIDを返す。投稿できなければ :class:`BoardError` とする。"""
        ...

    async def next_post(self) -> IncomingPost:
        """接続した後に届いた、次の投稿を待つ（過去の投稿は読み込まない）。"""
        ...


class ServiceStartError(RuntimeError):
    """サービスを起動できなかった。"""


class PowerError(RuntimeError):
    """電源の操作に失敗した。"""


class DriveError(RuntimeError):
    """Google Driveの操作に失敗した（通信エラー、権限の不足、ファイルがないなど）。"""


@dataclass(frozen=True)
class DriveFile:
    """Google Driveから読み込んだファイル。内容は解釈しない。"""

    content: bytes
    #: 版（``md5Checksum``。なければ ``headRevisionId``）
    version: str
    #: 親フォルダーのID（許可したフォルダーにあるかの確認に使う）。ゴミ箱にある場合は空
    parents: frozenset[str] = frozenset()


class Drive(Protocol):
    """Google Drive（サブのアカウント）。どの操作も、失敗したら :class:`DriveError` とする。

    書き込めるのは、自分で作成したフォルダーとファイルだけ。
    ``parent`` が ``None`` の場合は、マイドライブの直下を表す。
    """

    async def read(self, file_id: str) -> DriveFile:
        """ファイルの内容と版を読み込む。"""
        ...

    async def find(self, name: str, parent: str | None, *, folder: bool) -> str | None:
        """``parent`` の直下から、自分で作成した ``name`` のフォルダーまたはファイルを探す。

        ゴミ箱にあるものは除く。複数ある場合は最も古いもの、なければ ``None`` を返す。
        """
        ...

    async def create_folder(self, name: str, parent: str | None) -> str:
        """フォルダーを作成し、IDを返す。"""
        ...

    async def create_file(self, name: str, parent: str, path: Path, mime_type: str) -> str:
        """``path`` の内容でファイルを作成し、IDを返す。"""
        ...

    async def update_file(self, file_id: str, path: Path, mime_type: str) -> None:
        """ファイルの内容を、``path`` の内容で置き換える。"""
        ...

    async def used_bytes(self) -> int:
        """アカウントの使用量を返す。"""
        ...


class System(Protocol):
    def boot_id(self) -> str:
        """今回の起動を表すID（``/proc/sys/kernel/random/boot_id``）を返す。"""
        ...

    def is_ai_task_active(self) -> bool:
        """``ai-task.service`` が動作中かどうかを返す。"""
        ...

    async def start_ai_task(self) -> None:
        """``ai-task.service`` を起動する（polkitで許可した操作）。

        ``Type=exec`` なので、AIが起動した時点で戻る。失敗したら :class:`ServiceStartError` とする。
        """
        ...

    def ai_task_result(self) -> str:
        """``ai-task.service`` の ``Result``（``success``、``timeout`` など）を返す。"""
        ...

    def has_ai_processes(self) -> bool:
        """``ai`` のプロセスが残っているかどうかを返す。"""
        ...

    def has_seat0_session(self) -> bool:
        """画面にログインしている人がいるかどうかを返す（``seat0`` のセッション）。"""
        ...

    def free_disk_bytes(self) -> int:
        """実行前チェックに使う空き容量を返す。"""
        ...

    async def power_off(self) -> None:
        """電源を切る（polkitで許可した操作）。失敗したら :class:`PowerError` とする。"""
        ...

    async def start_boot_windows(self) -> None:
        """``sbx-boot-windows.service`` を起動する（polkitで許可した操作）。

        ``Type=oneshot`` なので、終了するまで待つ。起動先を確認できないなどの理由で失敗したら、
        :class:`ServiceStartError` とする。
        """
        ...

    async def reboot(self) -> None:
        """再起動する（polkitで許可した操作）。失敗したら :class:`PowerError` とする。"""
        ...


class Clock(Protocol):
    def now(self) -> datetime:
        """現在時刻を返す（UTC、タイムゾーン付き）。"""
        ...

    async def sleep(self, seconds: float) -> None: ...

"""``supervisor`` のテストで使うモック

実際のネットワーク、Google Drive、systemdは使わない。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sbx.common import envelope as env
from sbx.common import gates, text
from sbx.linux.config import CollectConfig
from sbx.linux.ports import (
    BoardError,
    DriveError,
    DriveFile,
    IncomingPost,
    PowerError,
    ServiceStartError,
)
from sbx.linux.records import TaskRecord

PI_BOT = 111111111111111111
BOOT_ID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
START = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
GB = 1_000_000_000

COLLECT_CONFIG = CollectConfig(
    max_total_bytes=10_000,
    max_files=20,
    max_filename_length=40,
    max_report_chars=2000,
    max_warning_chars=200,
    max_warnings=20,
    ai_exit_timeout=timedelta(seconds=30),
)


class FakeClock:
    """時刻を自由に進める。``sleep`` は待たずに時刻だけ進める。"""

    def __init__(self, now: datetime = START) -> None:
        self._now = now
        self.slept: list[float] = []

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)

    async def sleep(self, seconds: float) -> None:
        # 先に届いている投稿や終わった作業があれば、そちらが先に片づくように譲る
        for _ in range(5):
            await asyncio.sleep(0)
        self.slept.append(seconds)
        self.advance(seconds)


class FakeBoard:
    """Discordのモック。投稿を記録し、任意の送信元からの投稿を再現する。"""

    def __init__(self) -> None:
        self.posts: list[text.Post] = []
        self.connected = asyncio.Event()
        self.connected.set()
        self.fail: Callable[[str], bool] = lambda _content: False
        self.on_post: Callable[[str], None] = lambda _content: None
        self._queue: asyncio.Queue[IncomingPost] = asyncio.Queue()
        self._next_id = 1000

    @property
    def contents(self) -> list[str]:
        return [p.content for p in self.posts]

    def messages(self) -> list[env.Message]:
        return [env.parse(c) for c in self.contents if c.startswith(env.PREFIX)]

    def acks(self) -> list[env.Ack]:
        return [m for m in self.messages() if isinstance(m, env.Ack)]

    def results(self) -> list[env.Result]:
        return [m for m in self.messages() if isinstance(m, env.Result)]

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    def push(self, content: str, *, author: int = PI_BOT, webhook: int | None = None) -> int:
        message_id = self._id()
        post = gates.BoardPost(author_id=author, webhook_id=webhook, content=content)
        self._queue.put_nowait(IncomingPost(message_id=message_id, post=post))
        return message_id

    async def connect(self) -> None:
        await self.connected.wait()

    async def post(self, post: text.Post) -> int:
        assert isinstance(post, text.Post)
        assert post.allowed_mentions == {"parse": []}
        if self.fail(post.content):
            raise BoardError("fake post failure")
        message_id = self._id()
        self.posts.append(post)
        self.on_post(post.content)
        return message_id

    async def next_post(self) -> IncomingPost:
        return await self._queue.get()


class FakeSystem:
    """``systemctl``、``loginctl``、空き容量、電源。

    ``active`` は ``is_ai_task_active`` が順に返す値（使い切ったら偽）。
    ``start_ai_task`` は ``runs_for`` 回だけ「動いている」を返すようにする。
    """

    def __init__(self, *, seat0: bool = False, active: list[bool] | None = None) -> None:
        self.seat0 = seat0
        self.active = list(active or [])
        self.free_disk = 200 * GB
        self.powered_off = 0
        self.active_checks = 0
        self.started = 0
        self.runs_for = 2
        self.start_error = False
        self.on_start: Callable[[], None] = lambda: None
        #: ``has_ai_processes`` が順に返す値（使い切ったら偽）
        self.ai_processes: list[bool] = []
        #: ``ai_task_result`` が返す ``Result``
        self.service_result = "success"
        #: ``sbx-boot-windows.service`` を失敗にする（``Boot0001`` が違う）
        self.boot_entry_mismatch = False
        self.boot_windows_started = 0
        self.reboot_error = False
        self.rebooted = 0
        #: 電源・再起動・ブート設定の操作の順番
        self.power_log: list[str] = []

    def ai_task_result(self) -> str:
        return self.service_result

    def has_ai_processes(self) -> bool:
        return self.ai_processes.pop(0) if self.ai_processes else False

    def boot_id(self) -> str:
        return BOOT_ID

    def is_ai_task_active(self) -> bool:
        self.active_checks += 1
        return self.active.pop(0) if self.active else False

    async def start_ai_task(self) -> None:
        self.on_start()
        if self.start_error:
            raise ServiceStartError("fake start failure")
        self.started += 1
        self.active = [True] * self.runs_for

    def has_seat0_session(self) -> bool:
        return self.seat0

    def free_disk_bytes(self) -> int:
        return self.free_disk

    async def power_off(self) -> None:
        self.powered_off += 1
        self.power_log.append("power_off")

    async def start_boot_windows(self) -> None:
        self.power_log.append("start_boot_windows")
        if self.boot_entry_mismatch:
            raise ServiceStartError("fake boot entry mismatch")
        self.boot_windows_started += 1

    async def reboot(self) -> None:
        self.power_log.append("reboot")
        if self.reboot_error:
            raise PowerError("fake reboot failure")
        self.rebooted += 1


@dataclass
class DriveItem:
    id: str
    name: str
    parent: str | None
    folder: bool
    content: bytes = b""
    mime: str | None = None


class FakeDrive:
    """Drive。読むファイル（ファイルIDごとの中身と版）と、書いたフォルダー・ファイルの木。

    ``fail_steps`` に入れた操作（``find``、``create_folder``、``create_file``、``update_file``、
    ``used_bytes``）と、``fail_names`` に入れた名前のファイルを保存する操作は、通信エラーにする。
    """

    def __init__(self, files: dict[str, DriveFile] | None = None) -> None:
        self.files_to_read = dict(files or {})
        self.read_ids: list[str] = []
        self.fail_ids: set[str] = set()
        self.items: list[DriveItem] = []
        self.uploads: list[str] = []
        self.fail_steps: set[str] = set()
        self.fail_names: set[str] = set()
        self.used = 0
        self.used_reads = 0
        self.used_read_after = -1

    # --- 読み込み ---

    async def read(self, file_id: str) -> DriveFile:
        self.read_ids.append(file_id)
        if file_id in self.fail_ids or file_id not in self.files_to_read:
            raise DriveError("fake drive failure")
        return self.files_to_read[file_id]

    # --- 書き込み ---

    def _fail(self, step: str, name: str | None = None) -> None:
        if step in self.fail_steps or (name is not None and name in self.fail_names):
            raise DriveError(f"fake drive failure: {step}")

    def _add(self, item: DriveItem) -> str:
        self.items.append(item)
        return item.id

    def _item(self, item_id: str) -> DriveItem:
        return next(i for i in self.items if i.id == item_id)

    async def find(self, name: str, parent: str | None, *, folder: bool) -> str | None:
        self._fail("find")
        return next(
            (i.id for i in self.items if (i.name, i.parent, i.folder) == (name, parent, folder)),
            None,
        )

    async def create_folder(self, name: str, parent: str | None) -> str:
        self._fail("create_folder")
        return self.add_folder(name, parent)

    async def create_file(self, name: str, parent: str, path: Path, mime_type: str) -> str:
        self._fail("create_file", name)
        self.uploads.append(name)
        item = DriveItem(f"file-{len(self.items)}", name, parent, False, path.read_bytes())
        item.mime = mime_type
        return self._add(item)

    async def update_file(self, file_id: str, path: Path, mime_type: str) -> None:
        item = self._item(file_id)
        self._fail("update_file", item.name)
        self.uploads.append(item.name)
        item.content = path.read_bytes()
        item.mime = mime_type

    async def used_bytes(self) -> int:
        self._fail("used_bytes")
        self.used_reads += 1
        self.used_read_after = len(self.uploads)
        return self.used

    # --- テストから見る・用意する ---

    def add_folder(self, name: str, parent: str | None) -> str:
        return self._add(DriveItem(f"folder-{len(self.items)}", name, parent, True))

    def add_file(self, name: str, parent: str | None, content: bytes) -> str:
        return self._add(DriveItem(f"file-{len(self.items)}", name, parent, False, content))

    def folder_id(self, name: str, parent: str | None) -> str | None:
        return next(
            (i.id for i in self.items if i.folder and (i.name, i.parent) == (name, parent)), None
        )

    def child(self, parent: str | None, name: str) -> str | None:
        return next(
            (i.id for i in self.items if not i.folder and (i.name, i.parent) == (name, parent)),
            None,
        )

    def children(self, parent: str) -> list[str]:
        return [i.name for i in self.items if i.parent == parent]

    def content(self, file_id: str) -> bytes:
        return self._item(file_id).content

    def mime(self, file_id: str) -> str | None:
        return self._item(file_id).mime

    def folders(self) -> list[DriveItem]:
        return [i for i in self.items if i.folder]

    def files(self) -> list[DriveItem]:
        return [i for i in self.items if not i.folder]


class FakeCollector:
    """成果物の検査のモック。呼び出された回数を数える。"""

    def __init__(self) -> None:
        self.collected: list[str] = []

    async def __call__(self, record: TaskRecord) -> env.Result:
        self.collected.append(record.task_id)
        return env.Result(task_id=record.task_id, outcome="done", summary="回収しました")

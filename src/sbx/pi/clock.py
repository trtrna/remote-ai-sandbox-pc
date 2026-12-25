"""Raspberry Piの時計（:class:`~sbx.pi.ports.Clock` の実装）

Raspberry Piには電源オフの間も時刻を保持する部品（RTC）がないため、時刻が同期するまで
指示を送らない。systemdの起動順に加えて、``systemd-timesyncd`` が同期後に作成する
``/run/systemd/timesync/synchronized`` でも確認する。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

log = logging.getLogger(__name__)

SYNCHRONIZED: Final = Path("/run/systemd/timesync/synchronized")


class SystemClock:
    def __init__(self, *, marker: Path = SYNCHRONIZED, poll_seconds: float = 2.0) -> None:
        self.marker = marker
        self.poll_seconds = poll_seconds

    def now(self) -> datetime:
        return datetime.now(UTC)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    def synced(self) -> bool:
        return self.marker.exists()

    async def wait_synced(self) -> None:
        if not self.synced():
            log.info("waiting for the clock to be synced")
        while not self.synced():
            await asyncio.sleep(self.poll_seconds)

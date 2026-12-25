"""作業用Linuxの時計（:class:`~sbx.linux.ports.Clock` の実装）

ネットワークへの接続と時刻の同期は、systemdの起動順（``After=time-sync.target``）で待つ。
ここでは、現在時刻の取得と待機だけを行う。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

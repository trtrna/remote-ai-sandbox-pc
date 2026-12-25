"""PCの起動（Wake-on-LAN）

有線LANのMACアドレスを含むマジックパケットを、家庭内LANのブロードキャストアドレスに送る。
回数、間隔、宛先は設定から読み込む。

``/windows`` では、PCが起動しているかどうかに関係なく送る（起動中のPCには影響しない）。
"""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Awaitable, Callable

from sbx.pi.config import MachineConfig

log = logging.getLogger(__name__)

Sender = Callable[[bytes, str, int], None]


def magic_packet(mac: bytes) -> bytes:
    """マジックパケットを作成する（``FF`` を6バイト、続けてMACアドレスを16回）。"""
    if len(mac) != 6:
        raise ValueError("MAC must be 6 bytes")
    return b"\xff" * 6 + mac * 16


def send_udp_broadcast(packet: bytes, address: str, port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (address, port))


class WolWaker:
    """PCを起動する（:class:`~sbx.pi.ports.Waker` の実装）。

    Discordには3秒以内に応答する必要があるため、:meth:`wake` は1回目を送った時点で戻る。
    2回目以降は、設定した間隔でバックグラウンドで送る。
    """

    def __init__(
        self,
        config: MachineConfig,
        *,
        send: Sender = send_udp_broadcast,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config
        self.send = send
        self.sleep = sleep
        #: バックグラウンドの処理（完了するまで参照を保持する）
        self._rest: set[asyncio.Task[None]] = set()

    async def wake(self) -> None:
        """1回目を送って戻る。1回目に失敗したら :class:`OSError` とする（2回目以降は続ける）。"""
        packet = magic_packet(self.config.wol_mac)
        error: OSError | None = None
        try:
            self._send(packet)
        except OSError as exc:
            error = exc
        if self.config.wol_repeat > 1:
            task = asyncio.create_task(self._send_rest(packet, first_sent=error is None))
            self._rest.add(task)
            task.add_done_callback(self._rest.discard)
        else:
            log.info("sent WoL %d times", 0 if error else 1)
        if error is not None:
            raise error

    async def finished(self) -> None:
        """バックグラウンドの処理が完了するまで待つ。"""
        while self._rest:
            await asyncio.gather(*self._rest)

    def _send(self, packet: bytes) -> None:
        try:
            self.send(packet, self.config.wol_broadcast, self.config.wol_port)
        except OSError as exc:
            log.warning("could not send WoL: %s", exc)
            raise

    async def _send_rest(self, packet: bytes, *, first_sent: bool) -> None:
        sent = 1 if first_sent else 0
        for _ in range(self.config.wol_repeat - 1):
            await self.sleep(self.config.wol_interval.total_seconds())
            try:
                self._send(packet)
                sent += 1
            except OSError:
                pass
        log.info("sent WoL %d times", sent)

"""Windowsの起動報告の確認

``boot_windows`` を完了にできるのは、次の条件をすべて満たす報告だけとする。

1. 登録されたWindowsのIPアドレスから届いた
2. 作業の状態が ``awaiting_boot`` である
3. 起動時刻が、``awaiting_boot`` になった時刻より後である（時計のずれは許容しない）

本文は ``{"v":1,"boot_time":"2026-01-01T10:00:00Z"}`` の形式で、長さに上限を設ける。
"""

from __future__ import annotations

import ipaddress
import json
import logging
from datetime import datetime
from typing import Any, Final

from sbx.common import envelope as env
from sbx.pi.config import MachineConfig
from sbx.pi.ports import Clock
from sbx.pi.state import Actor, StateStore, TransitionError

log = logging.getLogger(__name__)

#: 本文の長さの上限（バイト）
MAX_BODY_BYTES: Final = 1024


class ReportError(ValueError):
    """報告の形式が正しくない。"""


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ReportError(f"duplicate key: {key}")
        out[key] = value
    return out


def _reject_constant(name: str) -> Any:
    raise ReportError(f"not allowed: {name}")


def parse_report(body: bytes) -> datetime:
    """本文から起動時刻を読み込む。形式が正しくなければ :class:`ReportError` とする。"""
    if len(body) > MAX_BODY_BYTES:
        raise ReportError("body is too long")
    try:
        data = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_reject_duplicates,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReportError("not JSON") from exc
    if not isinstance(data, dict) or set(data) != {"v", "boot_time"} or data["v"] != 1:
        raise ReportError("wrong keys or version")
    try:
        return env.parse_expires(data["boot_time"])
    except env.EnvelopeError as exc:
        raise ReportError("boot_time has wrong shape") from exc


def _same_ip(remote: str | None, expected: str) -> bool:
    if remote is None:
        return False
    try:
        address = ipaddress.ip_address(remote)
    except ValueError:
        return False
    # IPv4アドレスがIPv6の形式（::ffff:192.0.2.10）で表される場合も、同じアドレスとみなす
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return str(address) == expected


class BootReports:
    def __init__(self, *, config: MachineConfig, store: StateStore, clock: Clock) -> None:
        self.config = config
        self.store = store
        self.clock = clock

    def receive(self, remote: str | None, body: bytes) -> bool:
        """報告を確認し、条件を満たせば ``boot_windows`` を完了にする。条件を満たしたかを返す。"""
        if not _same_ip(remote, self.config.windows_ip):
            log.warning("ignored a boot report from another address")
            return False
        try:
            boot_time = parse_report(body)
        except ReportError as exc:
            log.warning("ignored a broken boot report: %s", exc)
            return False
        waiting = [r for r in self.store.tasks(("awaiting_boot",)) if r.action == env.BOOT_WINDOWS]
        if not waiting:
            log.info("ignored a boot report while nothing is awaiting boot")
            return False
        done = False
        for row in waiting:
            started = row.awaiting_boot_at
            if started is None or boot_time <= started:
                log.info("ignored a boot report older than %s", row.task_id)
                continue
            try:
                self.store.transition(row.task_id, "done", Actor.windows(), now=self.clock.now())
            except TransitionError:
                log.exception("could not finish %s", row.task_id)
                continue
            log.info("windows booted: %s is done", row.task_id)
            done = True
        return done

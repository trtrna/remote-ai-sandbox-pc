"""PCの起動と、Windowsの起動報告のテスト（sbx.pi.wake、sbx.pi.boot_report、sbx.pi.boot_http）"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import tomllib
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from pi_fakes import WINDOWS_IP, WOL_MAC, FakeClock, dispatch_example_text

from sbx.common import envelope as env
from sbx.pi import boot_report as br
from sbx.pi import config as cfg
from sbx.pi import state as st
from sbx.pi import wake as wk

CONFIG = cfg.parse_dispatch_config(tomllib.loads(dispatch_example_text()))
MACHINE = CONFIG.machine


def report(boot_time: datetime | str) -> bytes:
    value = boot_time if isinstance(boot_time, str) else env.format_expires(boot_time)
    return json.dumps({"v": 1, "boot_time": value}).encode()


# --- WoL -----------------------------------------------------------------------------


def test_magic_packet_is_six_ff_and_the_mac_sixteen_times() -> None:
    mac = bytes.fromhex(WOL_MAC.replace(":", ""))
    packet = wk.magic_packet(mac)
    assert len(packet) == 102
    assert packet[:6] == b"\xff" * 6 and packet[6:] == mac * 16


class Sent:
    def __init__(self, fail_first: int = 0) -> None:
        self.calls: list[tuple[bytes, str, int]] = []
        self.sleeps: list[float] = []
        self.fail_first = fail_first

    def send(self, packet: bytes, address: str, port: int) -> None:
        if len(self.calls) < self.fail_first:
            self.calls.append((b"", address, port))
            raise OSError("fake send failure")
        self.calls.append((packet, address, port))

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


@pytest.mark.asyncio
async def test_wol_is_sent_three_times_two_seconds_apart() -> None:
    sent = Sent()
    waker = wk.WolWaker(MACHINE, send=sent.send, sleep=sent.sleep)
    await waker.wake()
    await waker.finished()
    packet = wk.magic_packet(MACHINE.wol_mac)
    assert sent.calls == [(packet, "255.255.255.255", 9)] * 3
    assert sent.sleeps == [2.0, 2.0]


class Held(Sent):
    """間隔の待ちを、テストが放すまで止めておく。"""

    def __init__(self, fail_first: int = 0) -> None:
        super().__init__(fail_first)
        self.release = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        await self.release.wait()


@pytest.mark.asyncio
async def test_wake_returns_after_the_first_packet_and_sends_the_rest_later() -> None:
    # Discordには3秒以内に応答する必要があるため、2回目以降の送信は待たない
    held = Held()
    waker = wk.WolWaker(MACHINE, send=held.send, sleep=held.sleep)
    await asyncio.wait_for(waker.wake(), timeout=1)
    assert len(held.calls) == 1
    held.release.set()
    await waker.finished()
    assert len(held.calls) == 3


@pytest.mark.asyncio
async def test_wake_fails_at_once_if_the_first_packet_fails_but_still_tries_the_rest() -> None:
    held = Held(fail_first=1)
    waker = wk.WolWaker(MACHINE, send=held.send, sleep=held.sleep)
    with pytest.raises(OSError):
        await asyncio.wait_for(waker.wake(), timeout=1)
    held.release.set()
    await waker.finished()
    assert len(held.calls) == 3


@pytest.mark.asyncio
async def test_failures_after_the_first_packet_do_not_stop_the_rest() -> None:
    later = Sent(fail_first=0)
    original = later.send

    def fail_second(packet: bytes, address: str, port: int) -> None:
        if len(later.calls) == 1:
            later.calls.append((b"", address, port))
            raise OSError("fake send failure")
        original(packet, address, port)

    waker = wk.WolWaker(MACHINE, send=fail_second, sleep=later.sleep)
    await waker.wake()
    await waker.finished()
    assert len(later.calls) == 3 and later.calls[2][0] == wk.magic_packet(MACHINE.wol_mac)


@pytest.mark.asyncio
async def test_wol_once_has_nothing_left_to_send() -> None:
    sent = Sent()
    once = dataclasses.replace(MACHINE, wol_repeat=1)
    waker = wk.WolWaker(once, send=sent.send, sleep=sent.sleep)
    await waker.wake()
    await waker.finished()
    assert len(sent.calls) == 1 and sent.sleeps == []


# --- 起動報告 ---------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path: Path) -> Iterator[st.StateStore]:
    directory = tmp_path / "sbx"
    directory.mkdir(mode=0o700)
    opened = st.StateStore.open(directory / "state.sqlite3", limits=CONFIG.limits)
    yield opened
    opened.close()


class Boot:
    def __init__(self, store: st.StateStore) -> None:
        self.store = store
        self.clock = FakeClock()
        self.reports = br.BootReports(config=MACHINE, store=store, clock=self.clock)

    def boot_windows(self, *, awaiting: bool = True) -> st.TaskRow:
        now = self.clock.now()
        row = self.store.create_task(
            st.NewTask.confirmed(
                env.BOOT_WINDOWS, requested_by="owner", confirmed_by="owner", confirmed_at=now
            ),
            now=now,
        )
        row = self.store.transition(
            row.task_id, "posted", st.Actor.dispatch(), now=now, expires=now + timedelta(minutes=5)
        )
        if awaiting:
            row = self.store.transition(row.task_id, "awaiting_boot", st.Actor.linux(9001), now=now)
        return row

    def state(self, task_id: str) -> str:
        row = self.store.get(task_id)
        assert row is not None
        return row.state


@pytest.fixture
def boot(store: st.StateStore) -> Boot:
    return Boot(store)


def test_report_from_windows_after_awaiting_boot_finishes_the_task(boot: Boot) -> None:
    row = boot.boot_windows()
    boot.clock.advance(60)
    assert boot.reports.receive(WINDOWS_IP, report(boot.clock.now() - timedelta(seconds=30)))
    assert boot.state(row.task_id) == "done"
    assert boot.store.events(row.task_id)[-1].actor_kind == "windows"


def test_report_from_another_address_is_ignored(boot: Boot) -> None:
    row = boot.boot_windows()
    later = boot.clock.now() + timedelta(seconds=30)
    for remote in ("192.0.2.11", "127.0.0.1", None, "not-an-ip"):
        assert not boot.reports.receive(remote, report(later))
    assert boot.state(row.task_id) == "awaiting_boot"


def test_ipv4_seen_as_ipv6_counts_as_the_same_address(boot: Boot) -> None:
    row = boot.boot_windows()
    later = boot.clock.now() + timedelta(seconds=30)
    assert boot.reports.receive(f"::ffff:{WINDOWS_IP}", report(later))
    assert boot.state(row.task_id) == "done"


def test_report_while_not_awaiting_boot_is_ignored(boot: Boot) -> None:
    row = boot.boot_windows(awaiting=False)
    later = boot.clock.now() + timedelta(seconds=30)
    assert not boot.reports.receive(WINDOWS_IP, report(later))
    assert boot.state(row.task_id) == "posted"


def test_report_older_than_awaiting_boot_is_ignored_without_any_slack(boot: Boot) -> None:
    row = boot.boot_windows()
    started = row.awaiting_boot_at
    assert started is not None
    for boot_time in (started - timedelta(seconds=1), started):
        assert not boot.reports.receive(WINDOWS_IP, report(boot_time))
    assert boot.state(row.task_id) == "awaiting_boot"
    assert boot.reports.receive(WINDOWS_IP, report(started + timedelta(seconds=1)))


def test_second_report_does_nothing(boot: Boot) -> None:
    row = boot.boot_windows()
    later = boot.clock.now() + timedelta(seconds=30)
    assert boot.reports.receive(WINDOWS_IP, report(later))
    assert not boot.reports.receive(WINDOWS_IP, report(later + timedelta(seconds=1)))
    assert boot.state(row.task_id) == "done"


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[]",
        b'{"v":1}',
        b'{"v":2,"boot_time":"2026-12-02T10:01:00Z"}',
        b'{"v":1,"boot_time":"2026-12-02 10:01:00"}',
        b'{"v":1,"boot_time":"2026-12-02T10:01:00Z","extra":1}',
        b'{"v":1,"boot_time":"2026-12-02T10:01:00Z","boot_time":"2026-12-02T10:02:00Z"}',
        b'{"v":1,"boot_time":"2026-12-02T10:01:00Z","pad":"' + b"x" * 2000 + b'"}',
    ],
)
def test_broken_reports_are_ignored(boot: Boot, body: bytes) -> None:
    row = boot.boot_windows()
    assert not boot.reports.receive(WINDOWS_IP, body)
    assert boot.state(row.task_id) == "awaiting_boot"


# --- HTTP --------------------------------------------------------------------------------


aiohttp = pytest.importorskip("aiohttp")


async def post(reports: br.BootReports, body: bytes, path: str = "/boot") -> int:
    from aiohttp.test_utils import TestClient, TestServer

    from sbx.pi import boot_http

    async with TestClient(TestServer(boot_http.make_app(reports))) as client:
        response = await client.post(path, data=body)
        if response.status == 204:
            assert await response.read() == b""
        return response.status


@pytest.mark.asyncio
async def test_http_report_from_windows_finishes_the_task(store: st.StateStore) -> None:
    boot = Boot(store)
    # テストの相手は 127.0.0.1 から来るので、それを Windows の IP にする
    boot.reports.config = dataclasses.replace(MACHINE, windows_ip="127.0.0.1")
    row = boot.boot_windows()
    status = await post(boot.reports, report(boot.clock.now() + timedelta(seconds=30)))
    assert status == 204 and boot.state(row.task_id) == "done"


@pytest.mark.asyncio
async def test_http_answers_the_same_whether_or_not_the_report_is_taken(boot: Boot) -> None:
    row = boot.boot_windows()
    # Windows の IP ではない（127.0.0.1）ので受けない。それでも返事は同じ
    assert await post(boot.reports, report(boot.clock.now() + timedelta(seconds=30))) == 204
    assert await post(boot.reports, b"broken") == 204
    assert boot.state(row.task_id) == "awaiting_boot"


@pytest.mark.asyncio
async def test_http_takes_only_post_boot(boot: Boot) -> None:
    boot.reports.config = dataclasses.replace(MACHINE, windows_ip="127.0.0.1")
    row = boot.boot_windows()
    body = report(boot.clock.now() + timedelta(seconds=30))
    assert await post(boot.reports, body, path="/other") == 404
    # 長すぎる本文も、同じ返事で捨てる
    too_long = body[:-1] + b" " * br.MAX_BODY_BYTES + b"}"
    assert await post(boot.reports, too_long) == 204
    assert boot.state(row.task_id) == "awaiting_boot"

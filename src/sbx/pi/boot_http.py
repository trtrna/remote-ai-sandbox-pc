"""Windowsの起動報告を受け付けるHTTPサーバー

``POST /boot`` だけを受け付ける。報告の条件を推測されないように、結果に関係なく204を返す。
内容の確認は :class:`~sbx.pi.boot_report.BootReports` で行う。
通信は暗号化しないため、認証情報は扱わない。
"""

from __future__ import annotations

import logging

from aiohttp import web

from sbx.pi.boot_report import MAX_BODY_BYTES, BootReports

log = logging.getLogger(__name__)

PATH = "/boot"


def make_app(reports: BootReports) -> web.Application:
    async def boot(request: web.Request) -> web.Response:
        # 上限より1バイト多く読み込み、長すぎる本文は内容の確認で拒否する
        body = await request.content.read(MAX_BODY_BYTES + 1)
        reports.receive(request.remote, body)
        return web.Response(status=204)

    app = web.Application(client_max_size=MAX_BODY_BYTES)
    app.router.add_post(PATH, boot)
    return app


async def serve(reports: BootReports, host: str, port: int) -> web.AppRunner:
    """HTTPサーバーを開始する。停止するときは、返り値の ``cleanup()`` を呼び出す。"""
    runner = web.AppRunner(make_app(reports), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("waiting for boot reports on %s:%d", host, port)
    return runner

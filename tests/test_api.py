"""HyperHDR client, against a WebSocket server run by the test."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import web

from custom_components.ha_hyperhdr import api

pytestmark = pytest.mark.usefixtures("socket_enabled")


@pytest.mark.parametrize(("size", "kept"), [(500, True), (5000, False)])
async def test_too_large_message_closes_the_connection(size: int, kept: bool) -> None:
    async def handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_bytes(b"x" * size)
        async for _ in ws:
            pass
        return ws

    app = web.Application()
    app.router.add_get("/", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    images: list[bytes] = []
    dropped = asyncio.Event()
    try:
        async with aiohttp.ClientSession() as session:
            with patch.object(api, "MAX_MESSAGE_SIZE", 1000):
                client = api.HyperHDRClient("127.0.0.1", port, session=session)
                client.add_image_listener(images.append)
                client.add_disconnect_listener(dropped.set)
                await client.connect()
            if kept:
                for _ in range(100):
                    if images:
                        break
                    await asyncio.sleep(0.01)
                assert images == [b"x" * size]
                assert client.connected
            else:
                await asyncio.wait_for(dropped.wait(), 2)
                assert images == []
                assert not client.connected
            await client.close()
    finally:
        await runner.cleanup()

"""Answers that arrive in pieces must still be read whole (0.1.1: the first chunk alone was read)."""

import asyncio
import json
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from rail_mcp.access import _get_json
from rail_mcp.transitous import Transitous, TransitousError

BIG = {"keys": [{"kid": f"k{i}", "n": "x" * 2000} for i in range(40)]}  # ~80 KB of JSON


async def slow(request: web.Request) -> web.StreamResponse:
    resp = web.StreamResponse(headers={"Content-Type": "application/json"})
    await resp.prepare(request)
    body = json.dumps(BIG).encode()
    for i in range(0, len(body), 7000):
        await resp.write(body[i : i + 7000])
        await asyncio.sleep(0.01)
    await resp.write_eof()
    return resp


async def huge(request: web.Request) -> web.Response:
    return web.Response(body=b"[" + b"0," * 3_000_000 + b"0]", content_type="application/json")


class PiecesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = web.Application()
        app.router.add_get("/certs", slow)
        app.router.add_get("/api/v1/geocode", slow)
        app.router.add_get("/api/v6/stoptimes", huge)
        self.server = TestServer(app)
        await self.server.start_server()

    async def asyncTearDown(self):
        await self.server.close()

    async def test_access_keys_read_whole(self):
        status, body = await _get_json(str(self.server.make_url("/certs")))
        self.assertEqual((status, body), (200, BIG))

    async def test_transitous_reads_whole_and_caps(self):
        t = Transitous(str(self.server.make_url("")), "https://example.com", 10)
        try:
            self.assertEqual(await t.get("/api/v1/geocode", {}), BIG)
            with self.assertRaises(TransitousError) as e:
                await t.get("/api/v6/stoptimes", {})
            self.assertIn("too large", str(e.exception))
        finally:
            await t.close()


if __name__ == "__main__":
    unittest.main()

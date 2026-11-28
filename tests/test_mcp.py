import json
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from rail_mcp.access import AccessError
from rail_mcp.mcp import MODERN, Mcp
from rail_mcp.server import health
from rail_mcp.tools import Tool, ToolError


async def echo(args):
    if args.get("fail"):
        raise ToolError("Told to fail.")
    return {"echo": args.get("text")}


TOOLS = [Tool("echo", "Echo", "Says it back.", echo, {"text": {"type": "string"}, "fail": {"type": "boolean"}}, ("text",))]


class FakeAccess:
    async def verify(self, tok):
        if tok != "good":
            raise AccessError("not a JWT")
        return {"email": "owner@example.com"}


def msg(method, params=None, rid=1):
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}


def modern(method, params=None):
    p = dict(params or {})
    p["_meta"] = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}
    return msg(method, p)


class DispatchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.mcp = Mcp(TOOLS, instructions="Be nice.", access=None)

    async def test_legacy_handshake_and_call(self):
        status, body = await self.mcp.dispatch(msg("initialize", {"protocolVersion": "2025-06-18"}), {})
        self.assertEqual(body["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(body["result"]["instructions"], "Be nice.")
        status, body = await self.mcp.dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"}, {})
        self.assertEqual((status, body), (202, None))
        _, body = await self.mcp.dispatch(msg("tools/list"), {})
        listed = body["result"]["tools"][0]
        self.assertEqual(listed["name"], "echo")
        self.assertTrue(listed["annotations"]["readOnlyHint"])
        self.assertEqual(listed["inputSchema"]["required"], ["text"])
        _, body = await self.mcp.dispatch(msg("tools/call", {"name": "echo", "arguments": {"text": "hi"}}), {})
        self.assertEqual(body["result"]["structuredContent"], {"echo": "hi"})
        self.assertFalse(body["result"]["isError"])

    async def test_tool_errors_are_results(self):
        _, body = await self.mcp.dispatch(msg("tools/call", {"name": "echo", "arguments": {"fail": True}}), {})
        self.assertTrue(body["result"]["isError"])
        self.assertIn("Told to fail", body["result"]["content"][0]["text"])
        _, body = await self.mcp.dispatch(msg("tools/call", {"name": "echo", "arguments": {"bogus": 1}}), {})
        self.assertTrue(body["result"]["isError"])
        self.assertIn("doesn't take bogus", body["result"]["content"][0]["text"])
        _, body = await self.mcp.dispatch(msg("tools/call", {"name": "nope"}), {})
        self.assertEqual(body["error"]["code"], -32602)

    async def test_modern_era_headers(self):
        headers = {"MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/call", "Mcp-Name": "echo"}
        req = modern("tools/call", {"name": "echo", "arguments": {"text": "x"}})
        status, body = await self.mcp.dispatch(req, headers)
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["resultType"], "complete")
        status, body = await self.mcp.dispatch(req, {**headers, "Mcp-Name": "other"})
        self.assertEqual((status, body["error"]["code"]), (400, -32020))
        status, body = await self.mcp.dispatch(req, {"Mcp-Method": "tools/call", "Mcp-Name": "echo"})
        self.assertIn("Missing required header: MCP-Protocol-Version", body["error"]["message"])
        # over stdio there are no headers to check
        status, body = await self.mcp.dispatch(req, None)
        self.assertEqual(status, 200)
        status, body = await self.mcp.dispatch(modern("tools/list"), {"MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/list"})
        self.assertEqual(body["result"]["ttlMs"], 300_000)

    async def test_bad_messages(self):
        status, body = await self.mcp.dispatch([msg("ping")], {})
        self.assertEqual(status, 400)
        status, body = await self.mcp.dispatch({"id": 1}, {})
        self.assertEqual(status, 400)
        status, body = await self.mcp.dispatch(msg("nope/nope"), {})
        self.assertEqual(body["error"]["code"], -32601)
        status, body = await self.mcp.dispatch(msg("ping"), {"MCP-Protocol-Version": "1999-01-01"})
        self.assertEqual(body["error"]["code"], -32022)


class HttpTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        mcp = Mcp(TOOLS, instructions="", access=FakeAccess(), host="rail.example.com")
        app = web.Application()
        app.router.add_route("*", "/mcp", mcp.http)
        app.router.add_get("/health", health)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def post(self, body, **headers):
        h = {"Host": "rail.example.com", "Cf-Access-Jwt-Assertion": "good", "Content-Type": "application/json", **headers}
        return await self.client.post("/mcp", data=json.dumps(body), headers=h)

    async def test_good_request(self):
        r = await self.post(msg("ping"))
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers["Cache-Control"], "no-store")

    async def test_refusals(self):
        self.assertEqual((await self.post(msg("ping"), **{"Cf-Access-Jwt-Assertion": ""})).status, 401)
        self.assertEqual((await self.post(msg("ping"), **{"Cf-Access-Jwt-Assertion": "bad"})).status, 401)
        self.assertEqual((await self.post(msg("ping"), Origin="https://evil.example")).status, 403)
        self.assertEqual((await self.post(msg("ping"), Host="other.example.com")).status, 404)
        r = await self.client.get("/mcp", headers={"Host": "rail.example.com"})
        self.assertEqual((r.status, r.headers.get("Allow")), (405, "POST"))
        r = await self.client.post("/mcp", data="{", headers={"Host": "rail.example.com", "Cf-Access-Jwt-Assertion": "good"})
        self.assertEqual(r.status, 400)

    async def test_notification_and_health(self):
        r = await self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(r.status, 202)
        r = await self.client.get("/health")
        self.assertEqual(r.status, 200)


if __name__ == "__main__":
    unittest.main()

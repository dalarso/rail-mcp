"""The MCP endpoint.

Streamable HTTP with plain JSON answers: no server-sent events and no
sessions, so each request stands alone and GET and DELETE are 405, as the
transport asks of a server without them. It serves both eras of the
protocol:
  - 2026-07-28: no handshake. Each request carries its version in
    params._meta, and the MCP-Protocol-Version, Mcp-Method and (for
    tools/call) Mcp-Name headers must agree with the body.
  - 2025-11-25 and earlier: initialize, then notifications/initialized, then
    requests. No Mcp-Session-Id is minted, which those versions allow.

Over HTTP, who calls is Cloudflare Access's to say (access.py) when it's
configured: the connector's host answers /mcp alone, only with Access's
signed word, and never to a page in a browser (any Origin is refused). The
same messages also work over stdio, one JSON-RPC message per line, for a
local client such as Claude Code. Adapted from the author's Uconnect
connector.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import sys
import time
from collections import deque
from collections.abc import Callable, Mapping
from typing import Any

from aiohttp import web

from . import PROJECT_URL, __version__
from .access import Access, AccessError
from .tools import Tool, ToolError
from .transitous import TransitousError

log = logging.getLogger(__name__)

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26")
HOUR = 3600.0
# Per hour. Only the allowed user gets through Access, so these bound a runaway client, not an attacker
REQUESTS_PER_HOUR = 1000
CALLS_PER_HOUR = 300
REFUSED_PER_HOUR = 300  # requests whose Access token doesn't check out: past this, refused unread
LIST_TTL_MS = 300_000  # clients may keep lists 5 minutes, so a new tool shows up soon after a deploy


def rpc_error(rid: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": rid, "error": error}


def answer(status: int, body: dict[str, Any], **headers: str) -> web.Response:
    return web.json_response(body, status=status, headers={"Cache-Control": "no-store", **headers})


def decode_header(v: str) -> str:
    """'=?base64?…?=' header values (2026-07-28, header encoding)."""

    if v.startswith("=?base64?") and v.endswith("?="):
        try:
            return base64.b64decode(v[9:-2], validate=True).decode("utf-8")
        except (binascii.Error, ValueError):
            return v
    return v.strip()


def said(text: str, *, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": error}


class Mcp:
    def __init__(
        self,
        tools: list[Tool],
        *,
        instructions: str,
        access: Access | None,
        host: str = "",
        clock: Callable[[], float] = time.monotonic,
    ):
        self.tools = {t.name: t for t in tools}
        self.instructions = instructions
        self.access = access
        self.host = host.strip().lower()
        self._clock = clock
        self._seen: dict[str, deque[float]] = {}

    def _allow(self, what: str, most: int) -> bool:
        now, seen = self._clock(), self._seen.setdefault(what, deque())
        while seen and now - seen[0] >= HOUR:
            seen.popleft()
        if len(seen) >= most:
            return False
        seen.append(now)
        return True

    @staticmethod
    def info() -> dict[str, Any]:
        return {
            "name": "rail-mcp",
            "title": "Trains",
            "version": __version__,
            "description": "European train journeys, departure boards and live train status, from Transitous.",
            "websiteUrl": PROJECT_URL,
        }

    # --- transports

    async def http(self, request: web.Request) -> web.Response:
        if self.host and (request.url.host or "").lower() != self.host:
            raise web.HTTPNotFound()
        if request.method != "POST":
            words = (
                "Method not allowed: there are no sessions to end."
                if request.method == "DELETE"
                else "Method not allowed: this MCP server takes POST only (no SSE stream, no sessions)."
            )
            return answer(405, rpc_error(None, -32000, words), Allow="POST")
        if request.headers.get("Origin"):
            return answer(403, rpc_error(None, -32600, "Origin not allowed."))
        if self.access is not None:  # Access's signed word, before anything is read
            token = request.headers.get("Cf-Access-Jwt-Assertion", "")
            claims = None
            if token:
                try:
                    claims = await self.access.verify(token)
                except AccessError as e:
                    log.warning("Refused a request whose Access token is %s", e)
                    if not self._allow("refused", REFUSED_PER_HOUR):
                        return answer(429, rpc_error(None, -32000, "Too many refused requests. Try again later."))
            if claims is None:
                return answer(401, rpc_error(None, -32001, "Sign in through Cloudflare Access to use this."))
        if not self._allow("request", REQUESTS_PER_HOUR):
            return answer(429, rpc_error(None, -32000, "Too many requests in the last hour. Try again later."))
        try:
            msg = json.loads(await request.read())
        except web.HTTPRequestEntityTooLarge:
            return answer(413, rpc_error(None, -32600, "Request too large."))
        except (ValueError, UnicodeDecodeError):
            return answer(400, rpc_error(None, -32700, "Parse error: the body must be one JSON-RPC message."))
        status, body = await self.dispatch(msg, request.headers)
        if body is None:
            return web.Response(status=202, headers={"Cache-Control": "no-store"})
        return answer(status, body)

    async def stdio(self) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=4 * 1024 * 1024)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        out = sys.stdout.buffer

        def send(body: dict[str, Any]) -> None:
            out.write(json.dumps(body, ensure_ascii=False).encode("utf-8") + b"\n")
            out.flush()

        while line := await reader.readline():
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                send(rpc_error(None, -32700, "Parse error: one JSON-RPC message per line."))
                continue
            _, body = await self.dispatch(msg, None)
            if body is not None:
                send(body)

    # --- the protocol

    async def dispatch(self, msg: Any, headers: Mapping[str, str] | None) -> tuple[int, dict[str, Any] | None]:
        """One JSON-RPC message in, (HTTP status, answer) out; None for no answer.
        `headers` is None over stdio, where the 2026-07-28 header checks don't apply."""

        if isinstance(msg, list):
            return 400, rpc_error(None, -32600, "Batches are not supported: send one message per request.")
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return 400, rpc_error(None, -32600, "Invalid request: expected a JSON-RPC 2.0 message.")
        # A response from the client (nothing is ever asked of it), or a notification: nothing to do
        if not isinstance(msg.get("method"), str) or msg.get("id") is None:
            return 202, None
        rid, method = msg["id"], msg["method"]
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}

        def hdr(name: str) -> str:
            return decode_header(headers.get(name, "")) if headers is not None else ""

        meta_ver = meta.get("io.modelcontextprotocol/protocolVersion")
        hdr_ver = hdr("MCP-Protocol-Version")
        modern = False
        if method != "initialize" and meta_ver is not None:
            modern = True
            if meta_ver != MODERN:
                return 400, rpc_error(
                    rid, -32022, "Unsupported protocol version", {"supported": [MODERN, *LEGACY], "requested": str(meta_ver)}
                )
            if headers is not None:
                checks = [("MCP-Protocol-Version", hdr_ver, str(meta_ver)), ("Mcp-Method", hdr("Mcp-Method"), method)]
                if method == "tools/call":
                    checks.append(("Mcp-Name", hdr("Mcp-Name"), str(params.get("name") or "")))
                for name, got, want in checks:
                    if got != want:
                        words = (
                            f"Header mismatch: {name} header value '{got}' does not match body value '{want}'"
                            if got
                            else f"Missing required header: {name}"
                        )
                        return 400, rpc_error(rid, -32020, words)
            if not isinstance(meta.get("io.modelcontextprotocol/clientCapabilities"), dict):
                return 400, rpc_error(rid, -32602, "Invalid params: _meta must include io.modelcontextprotocol/clientCapabilities.")
        elif hdr_ver and hdr_ver not in LEGACY:
            if hdr_ver == MODERN:
                words = f"Invalid params: a {MODERN} request must carry io.modelcontextprotocol/protocolVersion in params._meta."
                return 400, rpc_error(rid, -32602, words)
            return 400, rpc_error(rid, -32022, "Unsupported protocol version", {"supported": [MODERN, *LEGACY], "requested": hdr_ver})

        def result(r: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            body = {"resultType": "complete", **r, "_meta": {"io.modelcontextprotocol/serverInfo": self.info()}} if modern else r
            return 200, {"jsonrpc": "2.0", "id": rid, "result": body}

        def cached(r: dict[str, Any], scope: str) -> dict[str, Any]:
            return {**r, "ttlMs": LIST_TTL_MS, "cacheScope": scope} if modern else r

        if method == "initialize":
            asked = str(params.get("protocolVersion") or "")
            return result(
                {
                    "protocolVersion": asked if asked in LEGACY else LEGACY[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": self.info(),
                    "instructions": self.instructions,
                }
            )
        if method == "server/discover":
            return result(
                cached(
                    {
                        "supportedVersions": [MODERN, *LEGACY],
                        "capabilities": {"tools": {"listChanged": False}},
                        "instructions": self.instructions,
                    },
                    "public",
                )
            )
        if method == "ping":
            return result({})
        if method == "tools/list":
            return result(cached({"tools": [t.listing() for t in self.tools.values()]}, "public"))
        if method == "resources/list":
            return result(cached({"resources": []}, "public"))
        if method == "resources/templates/list":
            return result(cached({"resourceTemplates": []}, "public"))
        if method == "prompts/list":
            return result(cached({"prompts": []}, "public"))
        if method == "tools/call":
            tool = self.tools.get(str(params.get("name") or ""))
            if tool is None:
                return 200, rpc_error(rid, -32602, f"Unknown tool: {params.get('name')}")
            return result(await self._call(tool, params))
        return (404 if modern else 200), rpc_error(rid, -32601, f"Method not found: {method}")

    async def _call(self, tool: Tool, params: dict[str, Any]) -> dict[str, Any]:
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return said("The arguments must be an object.", error=True)
        unknown = sorted(set(args) - set(tool.properties))
        if unknown:
            return said(f"{tool.name} doesn't take {', '.join(unknown)}. It takes: {', '.join(tool.properties)}.", error=True)
        if not self._allow("call", CALLS_PER_HOUR):
            return said("Too many train look-ups in the last hour. Wait a while and try again.", error=True)
        log.info("Tool %s", tool.name)
        try:
            out = await tool.run(args)
        except (ToolError, TransitousError) as e:
            return said(str(e), error=True)
        except Exception:  # a bug: said without its trace
            log.exception("Tool %s failed", tool.name)
            return said(f"Something went wrong running {tool.name}. Try again; if it keeps happening, it's a bug.", error=True)
        return {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}], "structuredContent": out, "isError": False}

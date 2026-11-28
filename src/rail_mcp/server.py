"""The web app: POST /mcp (mcp.py) and GET /health. Nothing else is served."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from aiohttp import web

from . import __version__
from .access import Access
from .config import Config
from .mcp import Mcp
from .ns import NS
from .ns_tools import NSTools
from .tools import Rail, instructions
from .transitous import Transitous

MAX_REQUEST = 256 * 1024


async def health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "version": __version__}, headers={"Cache-Control": "no-store"})


def make_mcp(cfg: Config, access: Access | None) -> tuple[Mcp, Callable[[], Awaitable[None]]]:
    """The MCP server with every tool this configuration allows, and what closes its connections."""

    transitous = Transitous(cfg.transitous_url, cfg.contact, cfg.plans_per_day)
    rail = Rail(transitous, cfg.language)
    tools = rail.tools()
    ns = NS(cfg.ns_api_key) if cfg.ns_api_key else None
    if ns is not None:
        tools += NSTools(ns, rail).tools()

    async def close() -> None:
        await transitous.close()
        if ns is not None:
            await ns.close()

    mcp = Mcp(tools, instructions=instructions(ns=ns is not None), access=access, host=cfg.host)
    return mcp, close


def build(cfg: Config) -> web.Application:
    access = Access(cfg.access_team_domain, cfg.access_aud, cfg.access_email) if cfg.access_on else None
    mcp, close = make_mcp(cfg, access)
    app = web.Application(client_max_size=MAX_REQUEST)
    app.router.add_route("*", "/mcp", mcp.http)
    app.router.add_get("/health", health)

    async def cleanup(_: web.Application) -> None:
        await close()

    app.on_cleanup.append(cleanup)
    return app

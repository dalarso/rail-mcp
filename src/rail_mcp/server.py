"""The web app: POST /mcp (mcp.py) and GET /health. Nothing else is served."""

from __future__ import annotations

from aiohttp import web

from . import __version__
from .access import Access
from .config import Config
from .mcp import Mcp
from .tools import INSTRUCTIONS, Rail
from .transitous import Transitous

MAX_REQUEST = 256 * 1024


async def health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "version": __version__}, headers={"Cache-Control": "no-store"})


def build(cfg: Config) -> web.Application:
    transitous = Transitous(cfg.transitous_url, cfg.contact, cfg.plans_per_day)
    access = Access(cfg.access_team_domain, cfg.access_aud, cfg.access_email) if cfg.access_on else None
    mcp = Mcp(Rail(transitous, cfg.language).tools(), instructions=INSTRUCTIONS, access=access, host=cfg.host)
    app = web.Application(client_max_size=MAX_REQUEST)
    app.router.add_route("*", "/mcp", mcp.http)
    app.router.add_get("/health", health)

    async def close(_: web.Application) -> None:
        await transitous.close()

    app.on_cleanup.append(close)
    return app

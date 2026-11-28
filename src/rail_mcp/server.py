"""The web app: POST /mcp (mcp.py) and GET /health. Nothing else is served."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from . import __version__
from .access import Access
from .ch import OTD
from .ch_tools import SwissFares
from .config import Config
from .db import DB
from .db_tools import DBTools
from .extras import disruptions_tool, fares_tool
from .fr import SNCF
from .fr_tools import FrenchFares
from .it import ViaggiaTreno
from .it_tools import ItalyLive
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
    closers: list[Any] = [transitous]
    disruptions: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {}
    fares: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {}
    knows: dict[str, Callable[[Any, Any], Awaitable[bool]]] = {}
    if cfg.ns_api_key:
        ns = NS(cfg.ns_api_key)
        closers.append(ns)
        ns_tools = NSTools(ns, rail)
        fares["NL"] = ns_tools.fares
        disruptions["NL"] = ns_tools.disruptions
    if cfg.otd_ojp_token and cfg.otd_ojpfare_token:
        otd = OTD(cfg.otd_ojp_token, cfg.otd_ojpfare_token)
        closers.append(otd)
        fares["CH"] = SwissFares(otd, rail).fares
    if cfg.sncf_fares:
        sncf = SNCF()
        closers.append(sncf)
        french = FrenchFares(sncf, rail)
        fares["FR"] = french.fares
        knows["FR"] = french.knows
    if cfg.db_client_id and cfg.db_api_key:
        db = DB(cfg.db_client_id, cfg.db_api_key)
        closers.append(db)
        db_tools = DBTools(db, rail)
        rail.board_extras.append(db_tools.enrich_board)
        disruptions["DE"] = db_tools.disruptions
    if cfg.viaggiatreno:
        vt = ViaggiaTreno()
        closers.append(vt)
        italy = ItalyLive(vt, rail)
        rail.board_extras.append(italy.enrich_board)
        rail.trip_extras.append(italy.enrich_trip)
        disruptions["IT"] = italy.disruptions
    if fares:
        tools.append(fares_tool(fares, rail, knows=knows))
    if disruptions:
        tools.append(disruptions_tool(disruptions))

    async def close() -> None:
        for c in closers:
            await c.close()

    said = instructions(ns="NL" in fares, db="DE" in disruptions, ch="CH" in fares, it="IT" in disruptions, fr="FR" in fares)
    mcp = Mcp(tools, instructions=said, access=access, host=cfg.host)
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

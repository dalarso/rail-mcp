"""rail-mcp [--stdio]: serve the connector over HTTP (default) or stdio."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from aiohttp import web

from . import __version__, config, server

log = logging.getLogger("rail_mcp")


async def _stdio(cfg: config.Config) -> None:
    mcp, close = server.make_mcp(cfg, None)
    try:
        await mcp.stdio()
    finally:
        await close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rail-mcp", description="European trains for MCP clients, from Transitous.")
    ap.add_argument("--stdio", action="store_true", help="serve one local client over stdin/stdout (no Access check)")
    ap.add_argument("--version", action="version", version=f"rail-mcp {__version__}")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = config.load()
    except config.ConfigError as e:
        print(f"rail-mcp: {e}", file=sys.stderr)
        return 2
    if args.stdio:
        asyncio.run(_stdio(cfg))
        return 0
    if not cfg.access_on:
        if not config.is_loopback(cfg.listen):
            print(
                "rail-mcp: without Cloudflare Access (ACCESS_TEAM_DOMAIN, ACCESS_AUD, ACCESS_EMAIL) "
                "it listens on loopback only. Set RAIL_MCP_LISTEN=127.0.0.1, or configure Access.",
                file=sys.stderr,
            )
            return 2
        log.warning("No Cloudflare Access check: anything on this machine can use it")
    extras = [
        name
        for name, on in (
            ("NS", cfg.ns_api_key),
            ("DB", cfg.db_client_id),
            ("SBB", cfg.otd_ojp_token),
            ("SNCF", cfg.sncf_fares),
            ("ViaggiaTreno", cfg.viaggiatreno),
        )
        if on
    ]
    log.info("rail-mcp %s on %s:%s (host %s; extras: %s)", __version__, cfg.listen, cfg.port, cfg.host or "any", ", ".join(extras) or "none")
    web.run_app(server.build(cfg), host=cfg.listen, port=cfg.port, access_log=None, print=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())

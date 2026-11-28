"""NS (Nederlandse Spoorwegen): Dutch fares and disruptions, from NS's own API with a free key from
https://apiportal.ns.nl (the Ns-App product). Off unless NS_API_KEY is set.

Requests go to NS's API gateway with the key in Ocp-Apim-Subscription-Key, carrying an ordinary desktop
browser's headers (identity.py), as from the portal's own console. Station look-ups are kept for a day.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

import aiohttp

from .identity import desktop_headers
from .net import ServiceError, TooLarge, read_body
from .transitous import Window

log = logging.getLogger(__name__)

BASE = "https://gateway.apiportal.ns.nl"
PORTAL = "https://apiportal.ns.nl"
MAX_BODY = 2 * 1024 * 1024
CALLS_PER_HOUR = 300  # NS asks clients to respect its capacity; a guard against a client that runs away
STATIONS_KEEP_S = 24 * 3600
STATIONS_KEPT = 512


class NSError(ServiceError):
    """Said to Claude as the tool's answer, in plain words."""


class NS:
    def __init__(self, key: str, *, base: str = BASE, clock: Callable[[], float] = time.monotonic):
        if not key.strip():
            raise ValueError("NS needs an API key")
        self._key = key.strip()
        self.base = base.rstrip("/")
        self._clock = clock
        self._calls = Window(3600, CALLS_PER_HOUR, clock)
        self._stations: OrderedDict[tuple[str, int], tuple[float, list[dict[str, Any]]]] = OrderedDict()
        self._session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=25, connect=10),
                headers=desktop_headers(origin=PORTAL, site="same-site"),
            )
        return self._session

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if not self._calls.allow():
            raise NSError("Too many requests to NS in the last hour. Wait a while and try again.")
        query = {k: ("true" if v is True else "false" if v is False else str(v)) for k, v in (params or {}).items() if v is not None}
        started = time.monotonic()
        try:
            async with self._sess().get(
                self.base + path, params=query, headers={"Ocp-Apim-Subscription-Key": self._key}, allow_redirects=False
            ) as r:
                status = r.status
                body = await read_body(r, MAX_BODY)
        except TooLarge:
            raise NSError("NS's answer was too large.") from None
        except asyncio.TimeoutError:
            raise NSError("NS didn't answer in time. Try again in a moment.") from None
        except aiohttp.ClientError as e:
            log.warning("NS %s: %s", path, e)
            raise NSError(f"Couldn't reach NS ({type(e).__name__}). Try again in a moment.") from None
        log.info("NS %s -> %s in %.1f s", path, status, time.monotonic() - started)
        try:
            data = json.loads(body) if body else None
        except ValueError:
            data = None
        if status == 200:
            return data
        if status in (401, 403):
            raise NSError(
                f"NS refused the API key (HTTP {status}): the subscription may not include this part of NS's API, "
                "or the key was renewed. Check the Ns-App subscription at apiportal.ns.nl."
            )
        if status == 429:
            raise NSError("NS asked us to slow down. Try again in a minute.")
        if status in (400, 404):
            said = _message(data) or f"HTTP {status}"
            raise NSError(f"NS couldn't answer that: {said}")
        raise NSError(f"NS had trouble (HTTP {status}). Try again in a moment.")

    async def stations(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        key = (" ".join(query.lower().split()), limit)
        now = self._clock()
        kept = self._stations.get(key)
        if kept and kept[0] > now:
            self._stations.move_to_end(key)
            return kept[1]
        data = await self.get("/nsapp-stations/v3", {"q": query, "limit": limit, "includeNonPlannableStations": False})
        payload = data.get("payload") if isinstance(data, dict) else data
        found = [s for s in (payload if isinstance(payload, list) else []) if isinstance(s, dict)]
        self._stations[key] = (now + STATIONS_KEEP_S, found)
        while len(self._stations) > STATIONS_KEPT:
            self._stations.popitem(last=False)
        return found

    async def trips(self, params: dict[str, Any]) -> Any:
        """NS's journey planner. Each trip carries its whole fare table (class, discount, single or
        return), which is where fares come from: /api/v3/price fails on NS's side (HTTP 500, 2026-11)."""

        return await self.get("/reisinformatie-api/api/v3/trips", params)

    async def price(self, params: dict[str, Any]) -> Any:
        """The v2 price list, used for the children's Railrunner fare. It fails for some routes."""

        return await self.get("/reisinformatie-api/api/v2/price", params)

    async def disruptions(self, params: dict[str, Any]) -> Any:
        return await self.get("/disruptions/v3", params)

    async def station_disruptions(self, code: str) -> Any:
        return await self.get(f"/disruptions/v3/station/{code}")


def _message(data: Any) -> str | None:
    """NS's own words for a refusal, from the shapes its APIs use."""

    if not isinstance(data, dict):
        return None
    for k in ("message", "errorMessage", "detail", "title"):
        if isinstance(data.get(k), str) and data[k].strip():
            return " ".join(data[k].split())[:200]
    errors = data.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        return _message(errors[0])
    return None

"""Transitous's MOTIS 2 API (https://transitous.org/api/), used the way its
usage policy asks:

- Every request says who is asking: `rail-mcp/<version> (+<contact>)`, where
  the contact is this project's page unless RAIL_MCP_CONTACT says otherwise.
- Journey searches (/plan) stay well under the 720 a day past which Transitous
  wants to be asked first: RAIL_MCP_PLANS_PER_DAY, 300 by default.
- Station look-ups are kept for six hours, so asking about the same station
  again costs Transitous nothing.

Only GETs, only to the configured https:// base, and redirects are not
followed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Any

import aiohttp

from . import __version__
from .net import ServiceError, TooLarge, read_body

log = logging.getLogger(__name__)

MAX_BODY = 4 * 1024 * 1024
CALLS_PER_HOUR = 600  # every endpoint together: a guard against a client that runs away
GEOCODE_KEEP_S = 6 * 3600
GEOCODE_KEPT = 512


class TransitousError(ServiceError):
    """Said to Claude as the tool's answer, in plain words."""


class Window:
    """At most `most` events in any `span_s` seconds."""

    def __init__(self, span_s: float, most: int, clock: Callable[[], float]):
        self.span_s, self.most, self._clock = span_s, most, clock
        self._seen: deque[float] = deque()

    def _trim(self) -> None:
        now = self._clock()
        while self._seen and now - self._seen[0] >= self.span_s:
            self._seen.popleft()

    def allow(self) -> bool:
        self._trim()
        if len(self._seen) >= self.most:
            return False
        self._seen.append(self._clock())
        return True

    def left(self) -> int:
        self._trim()
        return self.most - len(self._seen)


def _param(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (list, tuple)):
        return ",".join(str(x) for x in v)  # the API's arrays are comma-separated (explode: false)
    return str(v)


class Transitous:
    def __init__(
        self,
        base_url: str,
        contact: str,
        plans_per_day: int,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.base = base_url.rstrip("/")
        self.user_agent = f"rail-mcp/{__version__} (+{contact})"
        self._clock = clock
        self.plans = Window(86400, plans_per_day, clock)
        self._calls = Window(3600, CALLS_PER_HOUR, clock)
        self._geocoded: OrderedDict[tuple[Any, ...], tuple[float, list[dict[str, Any]]]] = OrderedDict()
        self._session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=35, connect=10),
                headers={"User-Agent": self.user_agent, "Accept": "application/json"},
            )
        return self._session

    async def get(self, path: str, params: dict[str, Any]) -> Any:
        if not self._calls.allow():
            raise TransitousError("Too many requests to Transitous in the last hour. Wait a while and try again.")
        query = {k: _param(v) for k, v in params.items() if v is not None}
        started = time.monotonic()
        try:
            async with self._sess().get(self.base + path, params=query, allow_redirects=False) as r:
                status = r.status
                body = await read_body(r, MAX_BODY)
        except TooLarge:
            raise TransitousError("Transitous's answer was too large. Ask for fewer results.") from None
        except asyncio.TimeoutError:
            raise TransitousError("Transitous didn't answer in time. Try again in a moment.") from None
        except aiohttp.ClientError as e:
            log.warning("Transitous %s: %s", path, e)
            raise TransitousError(f"Couldn't reach Transitous ({type(e).__name__}). Try again in a moment.") from None
        log.info("Transitous %s -> %s in %.1f s", path, status, time.monotonic() - started)
        try:
            data = json.loads(body) if body else None
        except ValueError:
            data = None
        if status == 200 and data is not None:
            return data
        if status == 429:
            raise TransitousError("Transitous asked us to slow down. Try again in a minute.")
        if 400 <= status < 500:
            said = data.get("error") if isinstance(data, dict) else None
            said = " ".join(str(said).split())[:200] if said else f"HTTP {status}"
            raise TransitousError(f"Transitous couldn't answer that: {said}")
        raise TransitousError(f"Transitous had trouble (HTTP {status}). Try again in a moment.")

    async def geocode(
        self,
        text: str,
        *,
        modes: list[str] | None,
        n: int,
        language: str,
        near: str | None = None,
    ) -> list[dict[str, Any]]:
        key = (" ".join(text.lower().split()), tuple(modes or ()), n, language, near)
        now = self._clock()
        kept = self._geocoded.get(key)
        if kept and kept[0] > now:
            self._geocoded.move_to_end(key)
            return kept[1]
        params: dict[str, Any] = {"text": text, "type": "STOP", "numResults": n, "language": language}
        if modes:
            params["mode"] = modes
        if near:
            params["place"] = near
        found = await self.get("/api/v1/geocode", params)
        matches = [m for m in found if isinstance(m, dict)] if isinstance(found, list) else []
        self._geocoded[key] = (now + GEOCODE_KEEP_S, matches)
        while len(self._geocoded) > GEOCODE_KEPT:
            self._geocoded.popitem(last=False)
        return matches

    async def plan(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.plans.allow():
            raise TransitousError(
                f"This connector's {self.plans.most} journey searches for the last 24 hours are used up "
                "(Transitous asks clients to stay well under 720 a day). They free up one by one over the "
                "next day; departure boards and train details still work."
            )
        data = await self.get("/api/v6/plan", params)
        if not isinstance(data, dict):
            raise TransitousError("Transitous's answer wasn't a journey list.")
        return data

    async def stoptimes(self, params: dict[str, Any]) -> dict[str, Any]:
        data = await self.get("/api/v6/stoptimes", params)
        if not isinstance(data, dict):
            raise TransitousError("Transitous's answer wasn't a departure board.")
        return data

    async def trip(self, trip_id: str, language: str) -> dict[str, Any]:
        data = await self.get("/api/v6/trip", {"tripId": trip_id, "detailedLegs": False, "language": language})
        if not isinstance(data, dict):
            raise TransitousError("Transitous's answer wasn't a train's run.")
        return data

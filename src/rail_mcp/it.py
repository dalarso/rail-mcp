"""ViaggiaTreno, Trenitalia's live train-status site: its own pages read public JSON endpoints, which this
client reads the same way. Trenord's trains are on it too, which Transitous has no live data for.

Off unless RAIL_MCP_VIAGGIATRENO is set. ViaggiaTreno's terms (Note legali) allow downloading its
content only for personal, informational use; copying or redistributing it needs Trenitalia's written
consent. Switch it on only for yourself.

The site serves plain HTTP (its https:// address redirects to http://), so answers aren't
tamper-proof in transit. Requests carry an ordinary desktop browser's headers, as from the site's own
page, at a human pace: a few per question.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp

from .identity import desktop_headers
from .net import ServiceError, TooLarge, read_body
from .transitous import Window

log = logging.getLogger(__name__)

BASE = "http://www.viaggiatreno.it/infomobilita/resteasy/viaggiatreno"
SITE = "http://www.viaggiatreno.it"
ROME = ZoneInfo("Europe/Rome")
MAX_BODY = 2 * 1024 * 1024
CALLS_PER_HOUR = 300
STATIONS_KEEP_S = 24 * 3600
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class ITError(ServiceError):
    """Said to Claude as the tool's answer, in plain words."""


def js_date(dt: datetime) -> str:
    """The board endpoints want a JavaScript Date string in Italian time: 'Sat Nov 28 2026 08:54:46 GMT+0100'."""

    d = dt.astimezone(ROME)
    return f"{DAYS[d.weekday()]} {MONTHS[d.month - 1]} {d.day:02d} {d.year} {d:%H:%M:%S} GMT{d:%z}"


class ViaggiaTreno:
    def __init__(self, *, base: str = BASE, clock: Callable[[], float] = time.monotonic):
        self.base = base.rstrip("/")
        self._clock = clock
        self._calls = Window(3600, CALLS_PER_HOUR, clock)
        self._stations: OrderedDict[str, tuple[float, list[tuple[str, str]]]] = OrderedDict()
        self._session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            headers = desktop_headers(origin=SITE, site="same-origin")
            headers.pop("Origin", None)  # the page's own GETs carry no Origin
            headers["Referer"] = f"{SITE}/infomobilita/index.jsp"
            headers["Accept-Language"] = "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7"
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20, connect=8), headers=headers)
        return self._session

    async def _get(self, path: str) -> tuple[str, str]:
        if not self._calls.allow():
            raise ITError("Too many requests to ViaggiaTreno in the last hour. Wait a while and try again.")
        started = time.monotonic()
        try:
            async with self._sess().get(f"{self.base}/{path}", allow_redirects=False) as r:
                status, ctype = r.status, r.headers.get("Content-Type", "")
                raw = await read_body(r, MAX_BODY)
        except TooLarge:
            raise ITError("ViaggiaTreno's answer was too large.") from None
        except asyncio.TimeoutError:
            raise ITError("ViaggiaTreno didn't answer in time. Try again in a moment.") from None
        except aiohttp.ClientError as e:
            log.warning("ViaggiaTreno %s: %s", path.split("/")[0], e)
            raise ITError(f"Couldn't reach ViaggiaTreno ({type(e).__name__}). Try again in a moment.") from None
        log.info("ViaggiaTreno %s -> %s in %.1f s", path.split("/")[0], status, time.monotonic() - started)
        if status == 204:
            return "", ctype
        if status != 200:
            raise ITError(f"ViaggiaTreno had trouble (HTTP {status}). Its endpoints aren't official and can change.")
        return raw.decode("utf-8", "replace"), ctype

    async def _json(self, path: str) -> Any:
        body, _ = await self._get(path)
        if not body.strip():
            return None
        try:
            return json.loads(body)
        except ValueError:
            raise ITError("ViaggiaTreno's answer wasn't the JSON its own page reads. Its endpoints may have changed.") from None

    async def stations(self, name: str) -> list[tuple[str, str]]:
        """[(NAME, code)], e.g. [('MILANO CENTRALE', 'S01700')]."""

        key = " ".join(name.upper().split())
        now = self._clock()
        kept = self._stations.get(key)
        if kept and kept[0] > now:
            return kept[1]
        body, _ = await self._get(f"autocompletaStazione/{quote(key)}")
        found = []
        for line in body.splitlines():
            label, _, code = line.partition("|")
            if label.strip() and code.strip().startswith("S"):
                found.append((label.strip(), code.strip()))
        self._stations[key] = (now + STATIONS_KEEP_S, found)
        while len(self._stations) > 512:
            self._stations.popitem(last=False)
        return found

    async def board(self, code: str, arrivals: bool, when: datetime) -> list[dict[str, Any]]:
        data = await self._json(f"{'arrivi' if arrivals else 'partenze'}/{quote(code)}/{quote(js_date(when))}")
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []

    async def train_runs(self, number: int) -> list[tuple[str, str, int]]:
        """[(label, origin code, day in ms)] for a train number: '9613 - MILANO CENTRALE - 28/11/26'."""

        body, _ = await self._get(f"cercaNumeroTrenoTrenoAutocomplete/{int(number)}")
        out = []
        for line in body.splitlines():
            label, _, key = line.partition("|")
            parts = key.strip().split("-")
            if len(parts) == 3 and parts[1].startswith("S") and parts[2].isdigit():
                out.append((label.strip(), parts[1], int(parts[2])))
        return out

    async def run(self, origin: str, number: int, day_ms: int) -> dict[str, Any] | None:
        data = await self._json(f"andamentoTreno/{quote(origin)}/{int(number)}/{int(day_ms)}")
        return data if isinstance(data, dict) else None

    async def notices(self) -> str:
        body, _ = await self._get("infomobilitaRSSBox/false")
        return body

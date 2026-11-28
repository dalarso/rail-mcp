"""DB InfraGO's OpenBoards, from the DB API Marketplace: departure and arrival boards for stations in
Germany, with DB's own delay reasons, quality notices, customer texts, disruptions and replacement
services. Off unless DB_CLIENT_ID and DB_API_KEY are set (an application subscribed to OpenBoards' free
plan at https://developers.deutschebahn.com/db-api-marketplace/apis/).

Requests carry an ordinary desktop browser's headers (identity.py), as from the marketplace's console.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any

import aiohttp

from .identity import desktop_headers
from .net import ServiceError, TooLarge, read_body
from .transitous import Window

log = logging.getLogger(__name__)

BASE = "https://apis.deutschebahn.com/db-api-marketplace/apis/open-boards/v1"
CONSOLE = "https://developers.deutschebahn.com"
MAX_BODY = 4 * 1024 * 1024
CALLS_PER_HOUR = 600  # the free plan allows 10 a second; this only stops a client that runs away
DHID = re.compile(r"(?:^|_)(de:\d{5}:\d+)(?::|$)")  # DELFI's global stop id, at station level
EVA = re.compile(r"(?:^|_)0*(80\d{5})$")  # a DB station number padded into a feed's stop id


class DBError(ServiceError):
    """Said to Claude as the tool's answer, in plain words."""


def db_stop(stop_id: str | None) -> dict[str, list[str]] | None:
    """OpenBoards' stopPlaceOrStation for a Transitous stop id, when the id carries DELFI's station id
    (de-DELFI_de:05315:11201, …_de:11000:900003200:2:52) or a DB station number."""

    if not stop_id:
        return None
    m = DHID.search(stop_id)
    if m:
        return {"dhids": [m.group(1)]}
    m = EVA.search(stop_id)
    if m:
        return {"evaNumbers": [m.group(1)]}
    return None


class DB:
    def __init__(self, client_id: str, api_key: str, *, base: str = BASE, clock: Callable[[], float] = time.monotonic):
        if not client_id.strip() or not api_key.strip():
            raise ValueError("DB needs a client id and an API key")
        self._keys = {"DB-Client-Id": client_id.strip(), "DB-Api-Key": api_key.strip()}
        self.base = base.rstrip("/")
        self._calls = Window(3600, CALLS_PER_HOUR, clock)
        self._session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=25, connect=10),
                headers=desktop_headers(origin=CONSOLE, site="same-site"),
            )
        return self._session

    async def post(self, path: str, body: dict[str, Any]) -> Any:
        if not self._calls.allow():
            raise DBError("Too many requests to DB in the last hour. Wait a while and try again.")
        started = time.monotonic()
        try:
            async with self._sess().post(
                self.base + path, json=body, headers={**self._keys, "Content-Type": "application/json"}, allow_redirects=False
            ) as r:
                status = r.status
                raw = await read_body(r, MAX_BODY)
        except TooLarge:
            raise DBError("DB's answer was too large.") from None
        except asyncio.TimeoutError:
            raise DBError("DB didn't answer in time. Try again in a moment.") from None
        except aiohttp.ClientError as e:
            log.warning("DB %s: %s", path, e)
            raise DBError(f"Couldn't reach DB ({type(e).__name__}). Try again in a moment.") from None
        log.info("DB %s -> %s in %.1f s", path, status, time.monotonic() - started)
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = None
        if status == 200:
            return data
        if status in (401, 403):
            raise DBError(
                f"DB refused the keys (HTTP {status}): the application may not be subscribed to OpenBoards, or its "
                "secret was renewed. Check it at developers.deutschebahn.com."
            )
        if status == 429:
            raise DBError("DB asked us to slow down. Try again in a moment.")
        if 400 <= status < 500:
            raise DBError(f"DB couldn't answer that: {_message(data) or f'HTTP {status}'}")
        raise DBError(f"DB had trouble (HTTP {status}). Try again in a moment.")

    async def board(self, kind: str, stop: dict[str, list[str]], body: dict[str, Any]) -> Any:
        if kind not in ("departures", "arrivals"):
            raise ValueError(kind)
        return await self.post(f"/{kind}", {"stopPlaceOrStation": stop, **body})


def _message(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    for k in ("message", "detail", "title", "errorMessage", "moreInformation", "httpMessage"):
        if isinstance(data.get(k), str) and data[k].strip():
            return " ".join(data[k].split())[:200]
    for k in ("errors", "violations"):
        v = data.get(k)
        if isinstance(v, list) and v and isinstance(v[0], dict):
            return _message(v[0])
    return None

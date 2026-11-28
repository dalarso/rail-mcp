"""SNCF Voyageurs' open-data portal (ressources.data.sncf.com): its fare tables, read as CSV exports.

No key. The tables are ODbL, so answers say where they come from. Requests carry an ordinary desktop
browser's headers, as from the portal's own pages (identity.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

import aiohttp

from .identity import desktop_headers
from .net import ServiceError, TooLarge, read_body

log = logging.getLogger(__name__)

PORTAL = "https://ressources.data.sncf.com"
TGV = "tarifs-tgv-inoui-ouigo"  # TGV INOUI and OUIGO, about 3.3 MB
INTERCITES = "tarifs-intercites"  # Intercités, day and night, about 0.3 MB
MAX_TABLE = 32 * 1024 * 1024
MAX_META = 512 * 1024


class FRError(ServiceError):
    """Said to Claude as the tool's answer, in plain words."""


class SNCF:
    def __init__(self, *, base: str = PORTAL):
        self.base = base.rstrip("/")
        self._session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            headers = desktop_headers(origin=PORTAL, site="same-origin")
            headers.pop("Origin", None)  # the portal's own GETs carry no Origin
            headers["Accept-Language"] = "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7"
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90, connect=15), headers=headers)
        return self._session

    async def _get(self, dataset: str, path: str, *, accept: str, cap: int) -> bytes:
        url = f"{self.base}/api/explore/v2.1/catalog/datasets/{dataset}{path}"
        headers = {"Accept": accept, "Referer": f"{PORTAL}/explore/dataset/{dataset}/export/"}
        started = time.monotonic()
        try:
            async with self._sess().get(url, headers=headers, allow_redirects=False) as r:
                if r.status != 200:
                    raise FRError(f"SNCF's open-data portal had trouble (HTTP {r.status}).")
                body = await read_body(r, cap)
        except TooLarge:
            raise FRError("SNCF's fare table was larger than expected.") from None
        except asyncio.TimeoutError:
            raise FRError("SNCF's open-data portal didn't answer in time.") from None
        except aiohttp.ClientError as e:
            raise FRError(f"Couldn't reach SNCF's open-data portal ({type(e).__name__}).") from None
        log.info("SNCF %s%s: %d bytes in %.1f s", dataset, path.split("?")[0], len(body), time.monotonic() - started)
        return body

    async def table(self, dataset: str) -> str:
        """The whole table as CSV text: semicolons, a header row, SNCF's own field names."""

        raw = await self._get(dataset, "/exports/csv?use_labels=false", accept="text/csv, */*", cap=MAX_TABLE)
        return raw.decode("utf-8-sig", "replace")

    async def updated(self, dataset: str) -> str | None:
        """The day SNCF last changed the table ('2026-03-17'), or None if the portal doesn't say."""

        try:
            meta = json.loads(await self._get(dataset, "", accept="application/json, text/plain, */*", cap=MAX_META))
        except (FRError, ValueError):
            return None
        metas = meta.get("metas") if isinstance(meta, dict) else None
        d = metas.get("default") if isinstance(metas, dict) else None
        when = (d.get("data_processed") or d.get("modified")) if isinstance(d, dict) else None
        return when[:10] if isinstance(when, str) and len(when) >= 10 else None

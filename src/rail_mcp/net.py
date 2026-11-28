"""Reading an HTTP answer whole, with a size cap."""

from __future__ import annotations

import aiohttp


class ServiceError(Exception):
    """A service's trouble, said to Claude as the tool's answer in plain words (Transitous, NS, DB, Swiss, Italian)."""


class TooLarge(Exception):
    """The answer was bigger than the cap."""


async def read_body(resp: aiohttp.ClientResponse, cap: int) -> bytes:
    """The whole body, however it arrives. `resp.content.read(n)` returns as soon as any bytes
    are in, often just the first chunk, so it can't be used to read a body whole."""

    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > cap:
            raise TooLarge(f"more than {cap} bytes")
        chunks.append(chunk)
    return b"".join(chunks)

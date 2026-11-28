"""Cloudflare Access's word on who calls the connector.

Deployed behind a Cloudflare Access app (Managed OAuth for claude.ai), every
request Access lets through carries a JWT in Cf-Access-Jwt-Assertion. The
tunnel checks it, and so does this, so /mcp never answers a request that
didn't come through Access. It checks the signature against Access's own
keys, the app's AUD, the team as issuer, the time, and the allowed email.

Access's keys are read once and kept. A key ID they don't list (Access
rotates its keys) has them read again, at most once a minute, so a rotation
needs no restart and a flood of made-up key IDs can't make this hammer
Access. Adapted from the author's Uconnect connector.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from . import __version__
from .net import read_body

log = logging.getLogger(__name__)

LEEWAY_S = 60  # clock difference allowed on exp and nbf
REFETCH_S = 60  # an unknown key ID has the keys read again at most this often
KEYS_KEPT_S = 6 * 3600  # and they are read again after this long anyway


class AccessError(Exception):
    """Not a request Access let through for the allowed user."""


def _b64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


async def _get_json(url: str) -> tuple[int, Any]:
    timeout = aiohttp.ClientTimeout(total=10)
    headers = {"User-Agent": f"rail-mcp/{__version__}", "Accept": "application/json"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as s:
        async with s.get(url, allow_redirects=False) as r:
            if r.status != 200:
                return r.status, None
            return r.status, json.loads(await read_body(r, 256 * 1024))


class Access:
    def __init__(
        self,
        team_domain: str,
        aud: str,
        email: str,
        *,
        fetch: Callable[[str], Awaitable[tuple[int, Any]]] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        team = team_domain.strip().lower().removeprefix("https://").rstrip("/")
        if not team or not aud.strip() or not email.strip():
            raise ValueError("Access needs the team domain, the app's AUD and the allowed email")
        self.issuer = f"https://{team}"
        self.certs_url = f"https://{team}/cdn-cgi/access/certs"
        self.aud = aud.strip()
        self.email = email.strip().lower()
        self._fetch = fetch or _get_json
        self._clock = clock
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._read_at: float | None = None
        self._reading = asyncio.Lock()

    async def verify(self, token: str) -> dict[str, Any]:
        """The token's claims, when Access signed it for this app and the allowed
        user; else AccessError, saying why in a few words (for the log)."""

        parts = token.split(".") if isinstance(token, str) and token.isascii() else []
        if len(parts) != 3:
            raise AccessError("not a JWT")
        try:
            header, claims = json.loads(_b64(parts[0])), json.loads(_b64(parts[1]))
            signature = _b64(parts[2])
        except (ValueError, binascii.Error):
            raise AccessError("not a JWT") from None
        if not isinstance(header, dict) or header.get("alg") != "RS256":
            raise AccessError("not signed with RS256")  # never "none", never a shared secret
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AccessError("no key ID")
        key = await self._key(kid)
        try:
            key.verify(signature, f"{parts[0]}.{parts[1]}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature:
            raise AccessError("a signature that doesn't match") from None
        if not isinstance(claims, dict):
            raise AccessError("no claims")
        aud = claims.get("aud")
        if self.aud not in (aud if isinstance(aud, list) else [aud]):
            raise AccessError("for another Access app")
        if claims.get("iss") != self.issuer:
            raise AccessError("from another Access team")
        now = self._clock()
        exp, nbf = claims.get("exp"), claims.get("nbf")
        if not isinstance(exp, (int, float)) or isinstance(exp, bool) or exp + LEEWAY_S < now:
            raise AccessError("expired")
        if isinstance(nbf, (int, float)) and not isinstance(nbf, bool) and nbf - LEEWAY_S > now:
            raise AccessError("not valid yet")
        email = claims.get("email")
        if not isinstance(email, str) or not email.strip():
            raise AccessError("no email claim")
        if email.strip().lower() != self.email:
            raise AccessError("someone else's")
        return claims

    async def _key(self, kid: str) -> rsa.RSAPublicKey:
        if kid not in self._keys or self._old():
            async with self._reading:  # one read at a time; the others take its answer
                if (kid not in self._keys and self._may_read()) or self._old():
                    await self._read()
        key = self._keys.get(kid)
        if key is None:
            raise AccessError("signed with a key Access doesn't list")
        return key

    def _old(self) -> bool:
        return self._read_at is not None and self._clock() - self._read_at > KEYS_KEPT_S

    def _may_read(self) -> bool:
        return self._read_at is None or self._clock() - self._read_at >= REFETCH_S

    async def _read(self) -> None:
        self._read_at = self._clock()  # a failed read counts too: it isn't tried again at once
        try:
            status, body = await self._fetch(self.certs_url)
        except Exception as e:  # noqa: BLE001 - network trouble or anything else: no keys this time
            log.warning("Couldn't read Cloudflare Access's keys: %s", e)
            return
        keys: dict[str, rsa.RSAPublicKey] = {}
        listed = body.get("keys") if status == 200 and isinstance(body, dict) else None
        for k in listed if isinstance(listed, list) else []:
            if not isinstance(k, dict) or k.get("kty") != "RSA" or k.get("use", "sig") != "sig":
                continue
            try:
                n = int.from_bytes(_b64(k["n"]), "big")
                e = int.from_bytes(_b64(k["e"]), "big")
                keys[str(k["kid"])] = rsa.RSAPublicNumbers(e, n).public_key()
            except (KeyError, TypeError, ValueError, binascii.Error):
                continue
        if keys:
            self._keys = keys
        else:
            log.warning("Cloudflare Access listed no keys we can use (HTTP %s)", status)

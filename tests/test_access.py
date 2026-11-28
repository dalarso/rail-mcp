import base64
import json
import unittest

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from rail_mcp.access import Access, AccessError

TEAM = "team.cloudflareaccess.com"
AUD = "aud-123"
EMAIL = "owner@example.com"
NOW = 1_800_000_000


def b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def jwk(key: rsa.RSAPrivateKey, kid: str) -> dict:
    n = key.public_key().public_numbers()
    return {"kty": "RSA", "kid": kid, "use": "sig", "n": b64(n.n.to_bytes(256, "big")), "e": b64(n.e.to_bytes(3, "big"))}


def token(key: rsa.RSAPrivateKey, kid: str = "k1", alg: str = "RS256", **claims) -> str:
    body = {"aud": [AUD], "iss": f"https://{TEAM}", "exp": NOW + 600, "nbf": NOW - 5, "email": EMAIL, **claims}
    head = b64(json.dumps({"alg": alg, "kid": kid}).encode())
    payload = b64(json.dumps({k: v for k, v in body.items() if v is not None}).encode())
    sig = key.sign(f"{head}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{payload}.{b64(sig)}"


class AccessTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.fetches = 0
        self.now = NOW

        async def fetch(url):
            self.fetches += 1
            self.assertEqual(url, f"https://{TEAM}/cdn-cgi/access/certs")
            return 200, {"keys": [jwk(self.key, "k1")]}

        self.access = Access(TEAM, AUD, EMAIL, fetch=fetch, clock=lambda: self.now)

    async def test_good_token(self):
        claims = await self.access.verify(token(self.key))
        self.assertEqual(claims["email"], EMAIL)

    async def refused(self, tok: str, why: str):
        with self.assertRaises(AccessError) as e:
            await self.access.verify(tok)
        self.assertIn(why, str(e.exception))

    async def test_refusals(self):
        await self.refused("nope", "not a JWT")
        await self.refused(token(self.key, alg="none"), "RS256")
        await self.refused(token(self.key, aud=["other"]), "another Access app")
        await self.refused(token(self.key, iss="https://evil.cloudflareaccess.com"), "another Access team")
        await self.refused(token(self.key, exp=NOW - 120), "expired")
        await self.refused(token(self.key, nbf=NOW + 600), "not valid yet")
        await self.refused(token(self.key, email=None), "no email")
        await self.refused(token(self.key, email="someone@example.com"), "someone else's")
        await self.refused(token(self.other), "signature")

    async def test_unknown_key_is_read_again_at_most_once_a_minute(self):
        await self.access.verify(token(self.key))
        self.assertEqual(self.fetches, 1)
        await self.refused(token(self.other, kid="k2"), "doesn't list")
        self.assertEqual(self.fetches, 1)  # read less than a minute ago
        self.now += 61
        await self.refused(token(self.other, kid="k2"), "doesn't list")
        self.assertEqual(self.fetches, 2)

    async def test_no_keys_means_no_entry(self):
        async def broken(url):
            raise OSError("down")

        access = Access(TEAM, AUD, EMAIL, fetch=broken, clock=lambda: NOW)
        with self.assertRaises(AccessError):
            await access.verify(token(self.key))


if __name__ == "__main__":
    unittest.main()

"""The headers requests to operators' own APIs carry: an ordinary desktop browser's.

The maintainer's rule: traffic that looks like a script or a headless browser is what gets flagged, so
every request presents as a normal desktop Chrome, with a user agent, client hints and fetch metadata
that agree with each other. Nothing beyond headers: no fingerprint tricks, no challenge solving.

Transitous is the exception (transitous.py): its usage policy asks each client to name itself and a
contact, and this server does exactly that there.

These are Chrome 158 on macOS. When Chrome moves on a major version, update all of them together:
the order of the sec-ch-ua brands changes with the version.
"""

from __future__ import annotations

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)
SEC_CH_UA = '"Google Chrome";v="158", "Not.A/Brand";v="24", "Chromium";v="158"'


def desktop_headers(*, origin: str, site: str = "same-site") -> dict[str, str]:
    """What desktop Chrome sends with a page's fetch() of a JSON API: `origin` is the page's origin,
    `site` the Sec-Fetch-Site the browser would work out (same-origin, same-site or cross-site)."""

    return {
        "User-Agent": USER_AGENT,
        "Sec-Ch-Ua": SEC_CH_UA,
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"macOS"',
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9,nl;q=0.8,de;q=0.7",
        "Origin": origin,
        "Referer": origin.rstrip("/") + "/",
        "Sec-Fetch-Site": site,
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Priority": "u=1, i",
    }

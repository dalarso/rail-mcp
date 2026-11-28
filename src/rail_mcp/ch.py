"""Swiss fares from SBB's NOVA fare system, through opentransportdata.swiss: OJP 2.0 finds stations and
trips, OJP Fare prices a trip. Off unless OTD_OJP_TOKEN and OTD_OJPFARE_TOKEN are set (tokens from
https://api-manager.opentransportdata.swiss, one per API).

OJP Fare is a beta that asks NOVA's integration system, not production. Three fares were checked against
sbb.ch on 2026-11-28 (a point-to-point ticket with and without Half-fare, and a saver ticket) and all
matched; the answer still says prices aren't binding.

XML in, XML out. Answers are parsed only when they carry no DOCTYPE, so no entity can be declared.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import aiohttp

from .identity import desktop_headers
from .net import ServiceError, TooLarge, read_body
from .transitous import Window

log = logging.getLogger(__name__)

OJP_URL = "https://api.opentransportdata.swiss/ojp20"
FARE_URL = "https://api.opentransportdata.swiss/ojpfare"
EXPLORER = "https://opentdatach.github.io"  # the platform's own API explorer, which sends these requests from a browser
OJP = "http://www.vdv.de/ojp"
SIRI = "http://www.siri.org.uk/siri"
MAX_BODY = 4 * 1024 * 1024
CALLS_PER_HOUR = 600  # the plans allow 50 a minute and 20,000 a day per API
STATIONS_KEEP_S = 24 * 3600
STATIONS_KEPT = 512
DAY_PASS = "2361"  # NOVA sometimes swaps in a discounted day pass (no first-class ticket, say): left out, as the cookbook says

ET.register_namespace("", OJP)
ET.register_namespace("siri", SIRI)


class CHError(ServiceError):
    """Said to Claude as the tool's answer, in plain words."""


def q(tag: str) -> str:
    """'Trip' or 'siri:StopPointRef' as ElementTree's {namespace}name."""

    prefix, _, name = tag.partition(":")
    return f"{{{SIRI if prefix == 'siri' else OJP}}}{name}" if name else f"{{{OJP}}}{prefix}"


def text(el: ET.Element | None, path: str) -> str | None:
    found = el.find(path) if el is not None else None
    return (found.text or "").strip() or None if found is not None else None


def _stamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def envelope(inner: str) -> str:
    stamp = _stamp()
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>\n<OJP xmlns="{OJP}" xmlns:siri="{SIRI}" version="2.0">'
        f"<OJPRequest><siri:ServiceRequest><siri:RequestTimestamp>{stamp}</siri:RequestTimestamp>"
        f"<siri:RequestorRef>rail-mcp</siri:RequestorRef>{inner.replace('{stamp}', stamp)}"
        "</siri:ServiceRequest></OJPRequest></OJP>"
    )


def location_request(name: str, n: int = 6) -> str:
    return envelope(
        "<OJPLocationInformationRequest><siri:RequestTimestamp>{stamp}</siri:RequestTimestamp>"
        f"<InitialInput><Name>{_escape(name)}</Name></InitialInput>"
        f"<Restrictions><Type>stop</Type><NumberOfResults>{n}</NumberOfResults><IncludePtModes>true</IncludePtModes></Restrictions>"
        "</OJPLocationInformationRequest>"
    )


def trip_request(origin: str, destination: str, depart_utc: str, n: int) -> str:
    # Timetabled trips only: the fare service wants trips that real-time data hasn't reshaped
    return envelope(
        "<OJPTripRequest><siri:RequestTimestamp>{stamp}</siri:RequestTimestamp>"
        f"<Origin><PlaceRef><StopPlaceRef>{_escape(origin)}</StopPlaceRef><Name><Text>Origin</Text></Name></PlaceRef>"
        f"<DepArrTime>{depart_utc}</DepArrTime></Origin>"
        f"<Destination><PlaceRef><StopPlaceRef>{_escape(destination)}</StopPlaceRef><Name><Text>Destination</Text></Name></PlaceRef></Destination>"
        f"<Params><NumberOfResults>{n}</NumberOfResults><IncludeIntermediateStops>true</IncludeIntermediateStops>"
        "<UseRealtimeData>none</UseRealtimeData></Params></OJPTripRequest>"
    )


def fare_request(delivery: ET.Element, trip: ET.Element, half_fare: bool) -> str:
    """The trip, its stops turned into their commercial (parent) stops as NOVA needs, in an OJPFareRequest.
    Mirrors the reference client (openTdataCH/ojp-nova, map_ojp2_to_ojp2.py)."""

    parent = {}
    for sp in delivery.iter(q("StopPoint")):
        ref, up = text(sp, q("siri:StopPointRef")), text(sp, q("ParentRef"))
        if ref and up:
            parent[ref] = up
    trip = copy.deepcopy(trip)
    for timed in trip.iter(q("TimedLeg")):
        for tag in ("LegBoard", "LegIntermediate", "LegAlight"):
            for el in timed.iter(q(tag)):
                ref = el.find(q("siri:StopPointRef"))
                if ref is not None and (ref.text or "").strip() in parent:
                    ref.text = parent[(ref.text or "").strip()]
    # The service reads EntitlementProducts without checking it's there: an empty list means full fare
    entitlements = (
        "<EntitlementProducts><EntitlementProduct><FareAuthorityRef>NOVA</FareAuthorityRef>"
        "<EntitlementProductRef>HTA</EntitlementProductRef><EntitlementProductName>HTA</EntitlementProductName>"
        "</EntitlementProduct></EntitlementProducts>"
        if half_fare
        else "<EntitlementProducts/>"
    )
    return envelope(
        "<OJPFareRequest><siri:RequestTimestamp>{stamp}</siri:RequestTimestamp>"
        "<Params><FareAuthorityFilter>ch:1:NOVA</FareAuthorityFilter><PassengerCategory>Adult</PassengerCategory>"
        f"<FareClass>secondClass</FareClass><Traveller><Age>30</Age>{entitlements}</Traveller></Params>"
        f"<TripFareRequest>{ET.tostring(trip, encoding='unicode')}</TripFareRequest></OJPFareRequest>"
    )


def parse(raw: bytes) -> ET.Element:
    if b"<!DOCTYPE" in raw[:2048] or b"<!ENTITY" in raw:
        raise CHError("The Swiss service sent something that isn't plain OJP. Try again later.")
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        raise CHError("The Swiss service's answer wasn't readable XML. Try again later.") from None


def ojp_error(root: ET.Element) -> str | None:
    for el in root.iter():
        name = el.tag.split("}")[-1]
        if name in ("ErrorCondition", "OtherError", "Description") and (el.text or "").strip():
            return " ".join(el.text.split())[:200]
    return None


class OTD:
    """opentransportdata.swiss: OJP 2.0 for stations and trips, OJP Fare for prices."""

    def __init__(self, ojp_token: str, fare_token: str, *, ojp_url: str = OJP_URL, fare_url: str = FARE_URL,
                 clock: Callable[[], float] = time.monotonic):
        if not ojp_token.strip() or not fare_token.strip():
            raise ValueError("Swiss fares need both tokens")
        self._tokens = {"ojp": ojp_token.strip(), "fare": fare_token.strip()}
        self._urls = {"ojp": ojp_url, "fare": fare_url}
        self._clock = clock
        self._calls = Window(3600, CALLS_PER_HOUR, clock)
        self._stations: OrderedDict[str, tuple[float, list[dict[str, Any]]]] = OrderedDict()
        self._session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=40, connect=10),
                headers={**desktop_headers(origin=EXPLORER, site="cross-site"), "Accept": "application/xml, text/xml, */*"},
            )
        return self._session

    async def post(self, api: str, body: str) -> ET.Element:
        if not self._calls.allow():
            raise CHError("Too many requests to the Swiss services in the last hour. Wait a while and try again.")
        started = time.monotonic()
        try:
            async with self._sess().post(
                self._urls[api], data=body.encode("utf-8"),
                headers={"Authorization": f"Bearer {self._tokens[api]}", "Content-Type": "application/xml; charset=utf-8"},
                allow_redirects=False,
            ) as r:
                status = r.status
                raw = await read_body(r, MAX_BODY)
        except TooLarge:
            raise CHError("The Swiss service's answer was too large.") from None
        except asyncio.TimeoutError:
            raise CHError("The Swiss service didn't answer in time. Try again in a moment.") from None
        except aiohttp.ClientError as e:
            log.warning("OTD %s: %s", api, e)
            raise CHError(f"Couldn't reach opentransportdata.swiss ({type(e).__name__}). Try again in a moment.") from None
        log.info("OTD %s -> %s in %.1f s", api, status, time.monotonic() - started)
        if status in (401, 403):
            raise CHError(f"opentransportdata.swiss refused the {'OJP Fare' if api == 'fare' else 'OJP 2.0'} token (HTTP {status}).")
        if status == 429:
            raise CHError("opentransportdata.swiss asked us to slow down. Try again in a minute.")
        if status != 200:
            what = "SBB's fare service (a beta)" if api == "fare" else "the Swiss journey planner"
            raise CHError(f"{what} had trouble (HTTP {status}). Try again later.")
        root = parse(raw)
        said = ojp_error(root)
        if said:
            raise CHError(f"The Swiss service couldn't answer that: {said}")
        return root

    async def stations(self, name: str) -> list[dict[str, Any]]:
        key = " ".join(name.lower().split())
        now = self._clock()
        kept = self._stations.get(key)
        if kept and kept[0] > now:
            self._stations.move_to_end(key)
            return kept[1]
        root = await self.post("ojp", location_request(name))
        found = []
        for pr in root.iter(q("PlaceResult")):
            place = pr.find(q("Place"))
            sp = place.find(q("StopPlace")) if place is not None else None
            ref = text(sp, q("StopPlaceRef"))
            if not ref:
                continue
            found.append(
                {
                    "ref": ref,
                    "name": text(sp, f"{q('StopPlaceName')}/{q('Text')}") or text(place, f"{q('Name')}/{q('Text')}"),
                    "rail": any((m.text or "").strip() == "rail" for m in place.iter(q("PtMode"))),
                }
            )
        self._stations[key] = (now + STATIONS_KEEP_S, found)
        while len(self._stations) > STATIONS_KEPT:
            self._stations.popitem(last=False)
        return found

    async def trips(self, origin: str, destination: str, depart_utc: str, n: int = 3) -> ET.Element:
        return await self.post("ojp", trip_request(origin, destination, depart_utc, n))

    async def fare(self, delivery: ET.Element, trip: ET.Element, half_fare: bool) -> ET.Element:
        return await self.post("fare", fare_request(delivery, trip, half_fare))

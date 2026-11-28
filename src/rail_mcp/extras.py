"""The `disruptions` tool: one name, each country answered by its operator's own API (NS for NL, DB for
DE), offered only for the countries whose keys are set."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .tools import Tool, ToolError

COUNTRIES = {
    "NL": "the Netherlands (NS): network-wide, or one station",
    "DE": "Germany (DB): one station, with the trains there that are late, cancelled or flagged in the next hours",
    "IT": "Italy (Trenitalia's ViaggiaTreno): the national notices, in Italian",
}


def disruptions_tool(handlers: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]]) -> Tool:
    countries = sorted(handlers)

    async def run(a: dict[str, Any]) -> dict[str, Any]:
        country = str(a.get("country") or (countries[0] if len(countries) == 1 else "")).strip().upper()
        if country not in handlers:
            raise ToolError(
                f"Say the country: {', '.join(countries)}. Elsewhere, departures and plan_journey carry the operators' alerts."
            )
        if country != "NL" and a.get("include_planned"):
            raise ToolError("include_planned is for NL only.")
        if country != "DE" and a.get("hours") is not None:
            raise ToolError("hours is for DE only.")
        return await handlers[country]({k: v for k, v in a.items() if k != "country"})

    props: dict[str, Any] = {
        "country": {
            "type": "string",
            "enum": countries,
            "description": "; ".join(f"{c}: {COUNTRIES[c]}" for c in countries) + ".",
        },
        "station": {
            "type": "string",
            "description": "A station name. Optional for NL (only what affects that station); required for DE; IT's notices are national.",
        },
    }
    if "NL" in handlers:
        props["include_planned"] = {"type": "boolean", "description": "NL: also engineering works that haven't started yet."}
    if "DE" in handlers:
        props["hours"] = {"type": "integer", "minimum": 1, "maximum": 4, "description": "DE: how far ahead to look, default 2."}
    return Tool(
        "disruptions",
        "Rail disruptions",
        "Disruptions, major incidents and engineering works from the operators' own systems, so far for "
        + " and ".join(COUNTRIES[c].split(":")[0] for c in countries)
        + ". Elsewhere the alerts on departures and plan_journey cover it.",
        run,
        props,
        ("country",) if len(countries) > 1 else (),
    )


FARE_COUNTRIES = {
    "NL": "the Netherlands (NS): per adult, single and return, both classes, subscription discounts, children's Railrunner",
    "CH": "Switzerland (SBB's fare system, a beta): the next trains' fares, both classes, full or with the Half-fare travelcard",
    "FR": "France (SNCF's open data): each route's published price ranges for TGV INOUI, OUIGO and Intercités, by class and fare type",
}


def fares_tool(
    handlers: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]],
    rail: Any,
    *,
    knows: dict[str, Callable[[Any, Any], Awaitable[bool]]] | None = None,
) -> Tool:
    """One `fares` tool: the country comes from the stations (Transitous knows each one's), or is given.
    `knows` holds a country's own list of station names (SNCF's for FR): it settles the country when
    Transitous's best matches disagree, since those can be abroad ('Orange' is a US station to Transitous)."""

    countries = sorted(handlers)

    async def pick(a: dict[str, Any]) -> str:
        o: dict[str, Any] = {}
        d: dict[str, Any] = {}
        unknown: ToolError | None = None
        try:
            o = await rail._station(a.get("origin"), trains_only=True, role="origin")
            d = await rail._station(a.get("destination"), trains_only=True, role="destination")
        except ToolError as e:
            unknown = e
        co, cd = str(o.get("country") or "").upper(), str(d.get("country") or "").upper()
        if co and co == cd:
            return co
        for country, has_both in (knows or {}).items():
            if country in handlers and await has_both(a.get("origin"), a.get("destination")):
                return country
        if unknown:
            raise unknown
        if co and cd:
            raise ToolError(
                f"Fares here are for trips within one country so far ({', '.join(countries)}): {o.get('name')} is in "
                f"{co} and {d.get('name')} in {cd}. For cross-border tickets, see the operators' own sites."
            )
        if not (co or cd):
            raise ToolError(f"Couldn't tell which country this trip is in: give country ({', '.join(countries)}).")
        return co or cd

    async def run(a: dict[str, Any]) -> dict[str, Any]:
        country = str(a.get("country") or "").strip().upper()
        if not country and len(countries) == 1:
            country = countries[0]
        if not country:
            country = await pick(a)
        if country not in handlers:
            raise ToolError(f"Fares cover {', '.join(countries)} so far; {country} isn't one of them yet.")
        if country != "CH" and (a.get("half_fare") is not None or a.get("trains") is not None):
            raise ToolError("half_fare and trains are for Switzerland only.")
        return await handlers[country]({k: v for k, v in a.items() if k != "country"})

    props: dict[str, Any] = {
        "origin": {"type": "string", "description": "From: a station name, e.g. 'Amsterdam Centraal', 'Zürich HB' or 'Paris Gare de Lyon' (for France a city, e.g. 'Paris', works too)."},
        "destination": {"type": "string", "description": "To: a station name in the same country."},
        "when": {"type": "string", "description": "Optional travel time, e.g. '2026-12-03T09:30' (local time). Default now."},
        "country": {
            "type": "string",
            "enum": countries,
            "description": "Optional; worked out from the stations. " + "; ".join(f"{c}: {FARE_COUNTRIES[c]}" for c in countries) + ".",
        },
    }
    if "NL" in handlers:
        props["children"] = {"type": "integer", "minimum": 0, "maximum": 9, "description": "NL: children aged 4 to 11 along (adds the Railrunner fare)."}
    if "CH" in handlers:
        props["half_fare"] = {"type": "boolean", "description": "CH: true for prices with the Half-fare travelcard (Halbtax)."}
        props["trains"] = {"type": "integer", "minimum": 1, "maximum": 4, "description": "CH: how many trains from that time to price, default 3."}
    return Tool(
        "fares",
        "Train fares",
        "Ticket prices for a train trip from the operators' own fare systems or published fare tables, so far within "
        + " and within ".join(FARE_COUNTRIES[c].split(":")[0] for c in countries)
        + ". No cross-border fares, no bookings.",
        run,
        props,
        ("origin", "destination"),
    )

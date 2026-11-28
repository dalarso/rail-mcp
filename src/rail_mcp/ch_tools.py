"""Swiss fares (ch.py): the `fares` tool's answer for trips within Switzerland.

The next trains from the chosen time are each priced by NOVA, SBB's fare system: second and first class,
full fare or with the Half-fare travelcard (Halbtax). NOVA gives the best fare for each train, which is a
saver ticket (Sparbillett) where one is left: that one is only valid on that train.
"""

from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

from .ch import DAY_PASS, OTD, CHError, q, text
from .tools import STOP_ID, Rail, ToolError, _count, _flag, clean, local, span, when_param

CH_TZ = "Europe/Zurich"
CH_ATTRIBUTION = "Swiss fares from NOVA (SBB's fare system) via opentransportdata.swiss (OJP Fare, beta)."
PRODUCTS = {"125": "point-to-point ticket (Streckenbillett)", "84004": "saver ticket (Sparbillett), valid only on this train"}
SAVER = "84004"


def _decimal(s: Any) -> float | None:
    try:
        return round(float(str(s)), 2)
    except (TypeError, ValueError):
        return None


def trip_summary(trip: ET.Element) -> dict[str, Any]:
    legs = []
    for timed in trip.iter(q("TimedLeg")):
        service = timed.find(q("Service"))
        # The line, as sbb.ch shows it: OJP's TrainNumber is often an internal number (IC8 "10810")
        name = text(service, f"{q('PublishedServiceName')}/{q('Text')}")
        board, alight = timed.find(q("LegBoard")), timed.find(q("LegAlight"))
        legs.append(
            clean(
                {
                    "train": name,
                    "from": text(board, f"{q('StopPointName')}/{q('Text')}"),
                    "departs": local(text(board, f"{q('ServiceDeparture')}/{q('TimetabledTime')}"), CH_TZ),
                    "to": text(alight, f"{q('StopPointName')}/{q('Text')}"),
                    "arrives": local(text(alight, f"{q('ServiceArrival')}/{q('TimetabledTime')}"), CH_TZ),
                }
            )
        )
    start, end = text(trip, q("StartTime")), text(trip, q("EndTime"))
    secs = None
    if start and end:
        try:
            secs = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
        except ValueError:
            secs = None
    changes = text(trip, q("Transfers"))
    return clean(
        {
            "departs": local(start, CH_TZ),
            "arrives": local(end, CH_TZ),
            "duration": span(secs),
            "changes": int(changes) if changes and changes.isdigit() else None,
            "legs": legs,
        }
    )


def prices(root: ET.Element) -> list[dict[str, Any]]:
    """NOVA's answer as one price per class: tickets for different parts of the trip add up."""

    by_class: dict[str, dict[str, Any]] = {}
    for result in root.iter(q("TripFareResult")):
        part = (text(result, q("FromLegIdRef")), text(result, q("ToLegIdRef")))
        for fp in result.iter(q("FareProduct")):
            pid = text(fp, q("FareProductId"))
            price = _decimal(text(fp, q("Price")))
            if pid == DAY_PASS or price is None:
                continue
            cls = "first" if (text(fp, q("FareClass")) or "").startswith("first") else "second"
            row = by_class.setdefault(cls, {"class": cls, "chf": 0.0, "tickets": [], "_parts": set()})
            if part in row["_parts"]:  # one ticket per part of the trip and class
                continue
            row["_parts"].add(part)
            row["chf"] = round(row["chf"] + price, 2)
            name = text(fp, q("FareProductName"))
            row["tickets"].append(
                clean(
                    {
                        "ticket": PRODUCTS.get(pid or "", name),
                        "chf": price,
                        "issuer": text(fp, q("FareAuthorityText")),
                        "needs": "Half-fare travelcard" if text(fp, q("RequiredCard")) == "HTA" else None,
                    }
                )
            )
            if pid == SAVER:
                row["saver"] = True
    out = []
    for cls in ("second", "first"):
        if cls in by_class:
            row = by_class[cls]
            row.pop("_parts")
            if len(row["tickets"]) == 1:  # one ticket: said once, at the class's level
                row.update({k: v for k, v in row.pop("tickets")[0].items() if k != "chf"})
            out.append(row)
    return out


class SwissFares:
    def __init__(self, otd: OTD, rail: Rail):
        self.otd, self.rail = otd, rail

    async def _station(self, value: Any, role: str) -> dict[str, Any]:
        s = " ".join(str(value or "").split())
        if not s:
            raise ToolError(f"Say the {role}: a Swiss station name.")
        if len(s) > 120:
            raise ToolError(f"The {role} is too long for a station name.")
        if STOP_ID.fullmatch(s):  # an id from find_stations: the Swiss planner knows stations by name
            named = self.rail._known.get(s, {}).get("name")
            if not named:
                raise ToolError(f"Give the {role} by name (for example 'Zürich HB').")
            s = named
        found = await self.otd.stations(s)
        rail = [x for x in found if x.get("rail")] or found
        if not rail:
            raise ToolError(f"The Swiss planner knows no station called {s!r}. Try its local name, e.g. 'Genève' or 'Luzern'.")
        best = rail[0]
        others = [x["name"] for x in rail[1:4] if x.get("name") and x["name"] != best.get("name")]
        return {**best, "other_matches": others}

    async def fares(self, a: dict[str, Any]) -> dict[str, Any]:
        origin = await self._station(a.get("origin"), "origin")
        dest = await self._station(a.get("destination"), "destination")
        half = _flag(a.get("half_fare"), False)
        trains = _count(a.get("trains"), 1, 4, 3)
        when = when_param(a.get("when"), CH_TZ)
        start = datetime.now(timezone.utc) + timedelta(minutes=2) if not when else datetime.fromisoformat(when)
        if start < datetime.now(timezone.utc):
            raise ToolError("Swiss fares can only be given for trains still to come.")
        depart = start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        delivery = await self.otd.trips(origin["ref"], dest["ref"], depart, trains)
        trips = [t for t in delivery.iter(q("Trip"))][:trains]
        if not trips:
            raise ToolError("The Swiss planner found no trains between those stations at that time.")

        async def price(trip: ET.Element) -> dict[str, Any]:
            row = trip_summary(trip)
            try:
                row["prices"] = prices(await self.otd.fare(delivery, trip, half))
            except CHError as e:
                row["note"] = str(e)
            if not row.get("prices") and "note" not in row:
                row["note"] = "NOVA had no price for this one (stations abroad, or a tariff it can't price)."
            return row

        rows = await asyncio.gather(*(price(t) for t in trips))
        notes = [
            "Prices are one way, per adult, from NOVA (SBB's fare system) through a public beta that uses SBB's test "
            "system. They matched sbb.ch when checked, but aren't binding: the price is fixed when you buy.",
            "A saver ticket (Sparbillett) is the cheapest fare left for that train and is valid only on it; the "
            "flexible point-to-point ticket costs more.",
        ]
        if not half:
            notes.append("With a Half-fare travelcard (Halbtax), most fares are half: ask with half_fare true.")
        if a.get("children"):
            notes.append("Children's fares aren't priced here: Swiss children under 6 travel free, and older children usually pay less. See sbb.ch.")
        return clean(
            {
                "from": clean({"station": origin.get("name"), "other_matches": origin.get("other_matches")}),
                "to": clean({"station": dest.get("name"), "other_matches": dest.get("other_matches")}),
                "half_fare": half,
                "currency": "CHF",
                "trains": rows,
                "notes": notes,
                "buy_at": "sbb.ch or the SBB Mobile app",
                "attribution": CH_ATTRIBUTION,
            }
        )

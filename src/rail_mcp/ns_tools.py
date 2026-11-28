"""Tools on NS's own API (ns.py): `fares` and `disruptions`, the Netherlands only so far.

They're named for what they do, not for NS, so other countries' operators can join them later without
renaming a tool clients already know.

Fares come from NS's journey planner (/api/v3/trips): every trip carries its whole fare table, first and
second class, single and return, with the 20% and 40% subscription discounts. NS's own price list
(/api/v3/price) answers HTTP 500 whatever it's asked (checked 2026-11-28), and v2's fails for some
routes (anything to Maastricht), so v2 is only asked for the children's Railrunner fare.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .ns import NS, NSError
from .tools import STOP_ID, Rail, Tool, ToolError, _count, clean, local, plain, when_param

NL_TZ = "Europe/Amsterdam"
NS_ATTRIBUTION = "Fares and disruptions from NS (Nederlandse Spoorwegen), https://www.ns.nl."
KINDS = {"CALAMITY": "major disruption", "DISRUPTION": "disruption", "MAINTENANCE": "engineering works"}
ORDER = {"CALAMITY": 0, "DISRUPTION": 1, "MAINTENANCE": 2}
EFFECTS = {"NO_TRAINS": "no trains", "LESS_TRAINS": "fewer trains", "FEWER_TRAINS": "fewer trains", "NORMAL": "normal"}
DISCOUNTS = {"NO_DISCOUNT": None, "NONE": None, "DISCOUNT_20_PERCENT": "20%", "DISCOUNT_40_PERCENT": "40%"}
# Any NS station prices the Railrunner (a flat child fare): asked on a short domestic route when the
# trip's own route has no v2 price
RAILRUNNER_REFERENCE = ("ASD", "UT")
MOST = 25


def euros(cents: Any) -> float | None:
    if isinstance(cents, bool) or not isinstance(cents, (int, float)):
        return None
    return round(cents / 100, 2)


def ns_station(s: dict[str, Any]) -> dict[str, Any]:
    """One station from NS's station search (v3 nests ids and names)."""

    sid = s.get("id") if isinstance(s.get("id"), dict) else {}
    names = s.get("names") if isinstance(s.get("names"), dict) else {}
    return clean(
        {
            "name": names.get("long") or s.get("name"),
            "code": sid.get("code") or s.get("stationCode") or s.get("code"),
            "uic": str(sid.get("uicCode") or s.get("uicCode") or "") or None,
            "country": s.get("country") or s.get("countryCode"),
        }
    )


def ticket(product: Any) -> str:
    p = str(product or "").upper()
    if "RETOUR" in p or "RETURN" in p:
        return "return"
    if "ENKEL" in p or "SINGLE" in p:
        return "single"
    return p.lower().replace("_", " ") or "other"


def fare_table(fares: Any) -> dict[str, list[dict[str, Any]]]:
    """NS's fare list as {ticket: [{class, discount, eur}, ...]}: no discount first, second class first."""

    table: dict[str, list[dict[str, Any]]] = {}
    for f in fares if isinstance(fares, list) else []:
        if not isinstance(f, dict) or euros(f.get("priceInCents")) is None:
            continue
        cls = str(f.get("travelClass") or "")
        discount = str(f.get("discountType") or "NO_DISCOUNT")
        row = clean(
            {
                "class": "first" if cls.startswith("FIRST") else "second" if cls.startswith("SECOND") else cls.lower() or None,
                "discount": DISCOUNTS.get(discount, discount.replace("_", " ").lower()),
                "eur": euros(f.get("priceInCents")),
            }
        )
        table.setdefault(ticket(f.get("product")), []).append(row)
    for rows in table.values():
        rows.sort(key=lambda r: ("discount" in r, r.get("discount") or "", r.get("class") != "second"))
    return table


def disruption_out(d: dict[str, Any]) -> dict[str, Any]:
    typ = str(d.get("type") or "").upper()
    spans = [s for s in d.get("timespans") or [] if isinstance(s, dict)]
    span = spans[0] if spans else {}
    expected = d.get("expectedDuration") if isinstance(d.get("expectedDuration"), dict) else {}
    extra = d.get("summaryAdditionalTravelTime") if isinstance(d.get("summaryAdditionalTravelTime"), dict) else {}
    stations: list[str] = []
    routes: list[str] = []
    effects: list[str] = []
    for ps in d.get("publicationSections") or []:
        if not isinstance(ps, dict):
            continue
        section = ps.get("section") if isinstance(ps.get("section"), dict) else {}
        names = [x.get("name") for x in section.get("stations") or [] if isinstance(x, dict) and x.get("name")]
        stations += names
        if len(names) >= 2:
            routes.append(f"{names[0]} – {names[-1]}")
        consequence = ps.get("consequence") if isinstance(ps.get("consequence"), dict) else {}
        level = str(consequence.get("level") or "")
        said = plain(consequence.get("description"))
        effect = EFFECTS.get(level, level.replace("_", " ").lower())
        if effect or said:
            effects.append(f"{effect}: {said}" if effect and said else effect or said)
    alternative = [
        plain((s.get("alternativeTransport") or {}).get("label")) for s in spans if isinstance(s.get("alternativeTransport"), dict)
    ]
    advice = [plain(a) for s in spans for a in s.get("advices") or [] if isinstance(a, str) and a.strip()]
    details = None
    if typ == "CALAMITY":
        body = [plain((b.get("content") or {}).get("text")) for b in d.get("bodyItems") or [] if isinstance(b, dict)]
        details = " ".join(x for x in [plain(d.get("description")), *body] if x)[:900] or None
    return clean(
        {
            "kind": KINDS.get(typ, typ.lower() or None),
            "title": plain(d.get("title")) or None,
            "active": d.get("isActive") if isinstance(d.get("isActive"), bool) else None,
            "routes": list(dict.fromkeys(routes))[:6],
            "effect": list(dict.fromkeys(effects))[:4],
            "situation": plain((span.get("situation") or {}).get("label")) or None,
            "cause": plain((span.get("cause") or {}).get("label")) or None,
            "period": plain(span.get("period") or d.get("period")) or None,
            "from": local(span.get("start") or d.get("start"), NL_TZ),
            "until": local(span.get("end") or d.get("end"), NL_TZ),
            "expected": plain(expected.get("description")) or None,
            "expected_end": local(expected.get("endTime"), NL_TZ),
            "extra_travel_time": plain(extra.get("label")) or None,
            "alternative_transport": list(dict.fromkeys(a for a in alternative if a))[:3],
            "advice": list(dict.fromkeys(advice))[:4],
            "details": details,
            "stations": list(dict.fromkeys(stations))[:15],
            "url": d.get("url") if isinstance(d.get("url"), str) and d["url"].startswith("https://") else None,
            "updated": local(d.get("lastUpdated"), NL_TZ),
            "impact": (d.get("impact") or {}).get("value") if isinstance(d.get("impact"), dict) else None,
        }
    )


class NSTools:
    def __init__(self, ns: NS, rail: Rail):
        self.ns, self.rail = ns, rail

    async def _station(self, text: Any, role: str) -> dict[str, Any]:
        s = " ".join(str(text or "").split())
        if not s:
            raise ToolError(f"Say the {role}: a station name.")
        if len(s) > 120:
            raise ToolError(f"The {role} is too long for a station name.")
        if STOP_ID.fullmatch(s):  # an id from find_stations: NS knows stations by name and code
            named = self.rail._known.get(s, {}).get("name")
            if not named:
                raise ToolError(f"Give the {role} by name (for example 'Utrecht Centraal').")
            s = named
        found = [ns_station(x) for x in await self.ns.stations(s, 5)]
        found = [x for x in found if x.get("code") or x.get("uic")]
        if not found:
            raise ToolError(f"NS knows no station called {s!r}. Try its Dutch name, e.g. 'Den Haag Centraal'.")
        best = found[0]
        others = [x["name"] for x in found[1:4] if x.get("name") and x.get("name") != best.get("name")]
        return {**best, "other_matches": list(dict.fromkeys(others))}

    async def _railrunner(self, origin: str, dest: str) -> float | None:
        for pair in ((origin, dest), RAILRUNNER_REFERENCE):
            try:
                data = await self.ns.price({"fromStation": pair[0], "toStation": pair[1], "adults": 0, "children": 1})
            except NSError:
                continue
            payload = data.get("payload") if isinstance(data, dict) else None
            if isinstance(payload, dict) and euros(payload.get("totalPriceInCents")) is not None:
                return euros(payload.get("totalPriceInCents"))
        return None

    async def fares(self, a: dict[str, Any]) -> dict[str, Any]:
        origin = await self._station(a.get("origin"), "origin")
        dest = await self._station(a.get("destination"), "destination")
        for st in (origin, dest):
            if st.get("country") and str(st["country"]).upper() != "NL":
                raise ToolError(
                    f"{st.get('name')} isn't in the Netherlands: fares cover NS trips within the Netherlands so far. "
                    "For international tickets, see NS International or the operator's site."
                )
        children = _count(a.get("children"), 0, 9, 0)
        params: dict[str, Any] = {"fromStation": origin.get("code") or origin.get("uic"), "toStation": dest.get("code") or dest.get("uic")}
        when = when_param(a.get("when"), NL_TZ)
        if when:
            params["dateTime"] = datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).isoformat()
        data = await self.ns.trips(params)
        trips = [t for t in (data.get("trips") if isinstance(data, dict) else None) or [] if isinstance(t, dict)]
        priced = [t for t in trips if isinstance(t.get("fares"), list) and t["fares"]]
        if not priced:
            raise ToolError("NS found no priced trip between those stations at that time. Try another time or nearby stations.")
        trip = next((t for t in priced if t.get("optimal")), priced[0])
        table = fare_table(trip.get("fares"))
        single, back = table.pop("single", None), table.pop("return", None)
        main = trip.get("productFare") if isinstance(trip.get("productFare"), dict) else {}
        options = trip.get("fareOptions") if isinstance(trip.get("fareOptions"), dict) else {}
        route = trip.get("fareRoute") if isinstance(trip.get("fareRoute"), dict) else {}
        supplement = None
        if euros(main.get("priceInCents")) is not None and euros(main.get("priceInCentsExcludingSupplement")) is not None:
            supplement = round(euros(main["priceInCents"]) - euros(main["priceInCentsExcludingSupplement"]), 2) or None
        defaults = {euros((t.get("productFare") or {}).get("priceInCents")) for t in priced if isinstance(t.get("productFare"), dict)}
        defaults.discard(None)
        notes = [
            "Prices are per adult. The 20% and 40% rows need an NS discount subscription; which one applies depends "
            "on the subscription and the time of day."
        ]
        if len(defaults) > 1:
            notes.append(
                f"NS prices each route: the trips at this time cost €{min(defaults):.2f} to €{max(defaults):.2f} for a "
                "second-class single. The table is for NS's recommended trip."
            )
        if table:  # season tickets (Traject Vrij...): NS's figures don't say per what period, so they're left out
            notes.append("NS also sells season tickets for this route (such as Traject Vrij): see ns.nl for those.")
        if options.get("isTotalPriceUnknown"):
            notes.append("NS says the total price isn't fully known for this trip (part of it may be another operator's).")
        out: dict[str, Any] = {
            "from": clean({"station": origin.get("name"), "code": origin.get("code"), "other_matches": origin.get("other_matches")}),
            "to": clean({"station": dest.get("name"), "code": dest.get("code"), "other_matches": dest.get("other_matches")}),
            "fare_route": " – ".join(x for x in ((route.get("origin") or {}).get("name"), (route.get("destination") or {}).get("name")) if x)
            or None,
            "currency": "EUR",
            "single": single,
            "return": back,
            "supplement_eur": supplement,
            "children": None,
            "pay_with": clean(
                {
                    "e_ticket": options.get("isEticketBuyable"),
                    "ov_chipkaart_or_bank_card": options.get("isPossibleWithOvChipkaart"),
                }
            ),
            "buy_at": "ns.nl or the NS app, or check in and out with an OV-chipkaart or a contactless bank card (OVpay)",
            "notes": notes,
            "attribution": NS_ATTRIBUTION,
        }
        if children:
            railrunner = await self._railrunner(str(params["fromStation"]), str(params["toStation"]))
            out["children"] = clean(
                {
                    "count": children,
                    "railrunner_eur_each_per_trip": railrunner,
                    "note": "Children aged 4 to 11 travelling with an adult can use a Railrunner ticket"
                    + ("." if railrunner is not None else "; NS didn't price it just now, see ns.nl."),
                }
            )
        return clean(out)

    async def disruptions(self, a: dict[str, Any]) -> dict[str, Any]:
        country = str(a.get("country") or "NL").strip().upper()
        if country not in ("NL", "NETHERLANDS"):
            raise ToolError(
                "Disruptions cover the Netherlands (NS) so far. Elsewhere, departures and plan_journey carry the "
                "operators' own alerts."
            )
        planned = a.get("include_planned") is True
        station = None
        if a.get("station"):
            station = await self._station(a.get("station"), "station")
            data = await self.ns.station_disruptions(str(station.get("code") or station.get("uic")))
        else:
            data = await self.ns.disruptions({} if planned else {"isActive": True})
        payload = data.get("payload") if isinstance(data, dict) and isinstance(data.get("payload"), list) else data
        items = [d for d in payload if isinstance(d, dict)] if isinstance(payload, list) else []
        if not planned:
            items = [d for d in items if d.get("isActive") is not False]
        items.sort(
            key=lambda d: (
                ORDER.get(str(d.get("type") or "").upper(), 3),
                not d.get("isActive"),
                -((d.get("impact") or {}).get("value") or 0) if isinstance(d.get("impact"), dict) else 0,
            )
        )
        found = [disruption_out(d) for d in items]
        out: dict[str, Any] = {
            "country": "NL",
            "operator": "NS",
            "station": clean({"station": station.get("name"), "code": station.get("code")}) if station else None,
            "disruptions": found[:MOST],
            "more": len(found) - MOST if len(found) > MOST else None,
            "attribution": NS_ATTRIBUTION,
        }
        if not found:
            out["note"] = "NS reports no disruptions" + (" at that station." if station else " right now.")
        return clean(out)

    def tools(self) -> list[Tool]:
        return [
            Tool(
                "fares",
                "Train fares",
                "Ticket prices for a train trip, from the operator: NS within the Netherlands so far. Per adult, single "
                "and return, first and second class, with NS's 20% and 40% subscription discounts, and the children's "
                "Railrunner fare when asked.",
                self.fares,
                {
                    "origin": {"type": "string", "description": "From: a Dutch station name, e.g. 'Amsterdam Centraal'."},
                    "destination": {"type": "string", "description": "To: a Dutch station name, e.g. 'Maastricht'."},
                    "when": {"type": "string", "description": "Optional travel time, e.g. '2026-12-03T09:30' (Dutch time). Default now."},
                    "children": {"type": "integer", "minimum": 0, "maximum": 9, "description": "Children aged 4 to 11 travelling along (adds the Railrunner fare)."},
                },
                ("origin", "destination"),
            ),
            Tool(
                "disruptions",
                "Rail disruptions",
                "Current disruptions, major incidents and engineering works on the railway, from the operator: "
                "NS in the Netherlands so far. For the whole network or one station.",
                self.disruptions,
                {
                    "country": {"type": "string", "enum": ["NL"], "description": "NL (the only one so far)."},
                    "station": {"type": "string", "description": "Optional: only what affects this station."},
                    "include_planned": {"type": "boolean", "description": "true: also engineering works that haven't started yet."},
                },
            ),
        ]

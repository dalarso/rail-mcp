"""French fares (fr.py): the `fares` tool's answer for trips within France, from SNCF Voyageurs' open data.

SNCF publishes, for each route, class and fare type, the range a fare runs over: TGV INOUI and OUIGO
("Tarifs TGV INOUI et OUIGO") and Intercités by day and night ("Tarifs Intercités"). A range runs from
the cheapest price SNCF sells on that route to the dearest. It isn't the price of a given train: TGV
INOUI and OUIGO prices move with demand and with how early one books. Regional TER fares aren't in the
tables.

SNCF lists each TGV INOUI and Intercités route under one direction only (OUIGO's under both), so a route
is looked up both ways. The tables are read when first needed and again after a day; SNCF changes them
about once a year.
"""

from __future__ import annotations

import asyncio
import csv
import difflib
import io
import logging
import math
import time
import unicodedata
from collections.abc import Callable
from typing import Any, NamedTuple

from .fr import INTERCITES, SNCF, TGV, FRError
from .net import ServiceError
from .tools import STOP_ID, Rail, ToolError, clean

log = logging.getLogger(__name__)

KEEP_S = 24 * 3600
RETRY_S = 15 * 60  # after a failed read the old tables stay, and the next try waits this long
MAX_ROUTES = 3
MAX_STATIONS = 12  # a name that fits more stations than this is too vague to price
FR_ATTRIBUTION = "French fares from SNCF Voyageurs' open data (Tarifs TGV INOUI et OUIGO, Tarifs Intercités), ODbL."
BUY_AT = "sncf-connect.com or the SNCF Connect app (TGV INOUI, Intercités); ouigo.com (OUIGO)"

CLASSES = {"2": "second", "1": "first"}
FARES = {  # SNCF's fare types, in the order shown
    "Tarif Normal": "standard",
    "Tarif Avantage": "with an Avantage railcard",
    "Tarif Elève - Etudiant - Apprenti": "pupils, students and apprentices",
    "Tarif Réglementé": "regulated fare",
}
OPERATORS = {
    "TGV INOUI": "TGV INOUI",
    "OUIGO": "OUIGO (SNCF's low-cost TGV)",
    "OUIGO TRAIN CLASSIQUE": "OUIGO Train Classique (low-cost, on classic lines)",
    "Intercités de jour sans réservation obligatoire": "Intercités (day train, no reservation needed)",
    "Intercités de jour à réservation obligatoire": "Intercités (day train, reservation required)",
    "Intercités de nuit à réservation obligatoire": "Intercités de Nuit (night train, reservation required)",
}
PLACES = {"assise": "seat", "couchette": "couchette"}
SMALL_WORDS = {"a", "au", "aux", "d", "de", "des", "du", "en", "et", "l", "la", "le", "les", "sous", "sur"}
ALIASES = {"disneyland": "marne la vallee chessy", "disneyland paris": "marne la vallee chessy"}  # what travellers call it
NOT_A_CITY = SMALL_WORDS | {"st", "ste", "gare", "aeroport"}


def norm(s: Any) -> str:
    """'Saint-Pierre-des-Corps' and 'ST PIERRE DES CORPS' alike: no accents or punctuation, lower case,
    Saint as St and Charles de Gaulle as CDG, as SNCF's tables write them."""

    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    words = "".join(c if c.isalnum() else " " for c in s).split()
    return " ".join({"saint": "st", "sainte": "ste"}.get(w, w) for w in words).replace("charles de gaulle", "cdg")


def _words(s: Any) -> str:
    return " ".join(str(s or "").split())


def _code(s: Any) -> str:
    c = str(s or "").strip()
    return c if c.isdigit() else ""


def _price(s: Any) -> float | None:
    try:
        v = float(str(s).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None
    return round(v, 2) if math.isfinite(v) and v >= 0 else None


class Fare(NamedTuple):
    operator: str  # SNCF's name: 'TGV INOUI', 'OUIGO', 'Intercités de nuit à réservation obligatoire', ...
    cls: str  # '1' or '2'
    fare: str  # SNCF's fare type: 'Tarif Normal', ...
    place: str  # Intercités: 'assise' (a seat) or 'couchette'; '' for TGV INOUI and OUIGO
    low: float
    high: float


def _order(f: Fare) -> tuple[Any, ...]:
    ops = list(OPERATORS)
    return (
        ops.index(f.operator) if f.operator in ops else len(ops),
        f.operator,
        f.cls != "2",
        list(FARES).index(f.fare) if f.fare in FARES else len(FARES),
        f.fare,
        f.place != "assise",
        f.low,
    )


class FareTables:
    """SNCF's two tables, parsed: each station's name by UIC code, and each listed route's fares."""

    def __init__(self, tgv_csv: str, intercites_csv: str):
        shared: dict[Any, Any] = {}

        def one(x: Any) -> Any:  # one copy of each repeated string and price
            return shared.setdefault(x, x)

        self.names: dict[str, str] = {}
        self._fares: dict[tuple[str, str], list[Fare]] = {}
        layouts = (
            (tgv_csv, ("gare_origine_code_uic", "gare_origine", "gare_destination_code_uic", "gare_destination", "prix_minimum", "prix_maximum", "")),
            (intercites_csv, ("origine_uic8", "origine", "destination_uic8", "destination", "prix_min", "prix_max", "type_place")),
        )
        for text, (oc, on, dc, dn, lo, hi, place) in layouts:
            for row in csv.DictReader(io.StringIO(text), delimiter=";"):
                o, d = _code(row.get(oc)), _code(row.get(dc))
                o_name, d_name = _words(row.get(on)), _words(row.get(dn))
                low, high = _price(row.get(lo)), _price(row.get(hi))
                if not (o and d and o_name and d_name) or o == d or low is None or high is None:
                    continue
                self.names.setdefault(o, o_name)
                self.names.setdefault(d, d_name)
                fare = Fare(
                    one(_words(row.get("transporteur"))),
                    one(_words(row.get("classe"))),
                    one(_words(row.get("profil_tarifaire"))),
                    one(_words(row.get(place)) if place else ""),
                    one(min(low, high)),
                    one(max(low, high)),
                )
                self._fares.setdefault((o, d), []).append(fare)
        self._by_name: dict[str, set[str]] = {}
        for code, name in self.names.items():
            if norm(name):
                self._by_name.setdefault(norm(name), set()).add(code)
        partners: dict[str, set[str]] = {}
        for o, d in self._fares:
            partners.setdefault(o, set()).add(d)
            partners.setdefault(d, set()).add(o)
        self._reach = {c: len(p) for c, p in partners.items()}  # how many stations each has fares to: the hubs rank first

    @property
    def count(self) -> int:
        """How many routes the tables list."""

        return len(self._fares)

    def _codes(self, names: list[str]) -> list[str]:
        return sorted({c for n in names for c in self._by_name[n]}, key=lambda c: (self.names[c], c))

    def _having(self, words: list[str]) -> list[str]:
        if not words:
            return []
        return [n for n in self._by_name if all(any(nw.startswith(w) for nw in n.split()) for w in words)]

    def stations(self, query: str) -> list[str]:
        """UIC codes for a station or city name, from the first of these that finds any: the name itself;
        a city's stations ('Paris', 'Lyon'); SNCF's name inside a longer one ('Strasbourg Ville', 'Paris Gare
        de Lyon Hall 1 - 2'); the stations with every word ('Part-Dieu', 'CDG'), then without 'gare' ('Gare
        du Nord'); a near spelling."""

        q = norm(query)
        q = ALIASES.get(q, q)
        if not q:
            return []
        if q in self._by_name:
            return self._codes([q])
        if len(q) < 3:
            return []
        names = list(self._by_name)
        city = [n for n in names if n.startswith(q + " ")]
        if city:
            return self._codes(city)
        inside = [n for n in names if q.startswith(n + " ")]
        if inside:
            longest = max(map(len, inside))
            return self._codes([n for n in inside if len(n) == longest])
        words = [w for w in q.split() if w not in SMALL_WORDS and not (w.isdigit() and len(w) <= 2)]
        found = self._having(words) or self._having([w for w in words if w not in ("gare", "station")])
        if found:
            return self._codes(found)
        return self._codes(difflib.get_close_matches(q, names, n=1, cutoff=0.85))

    def route(self, o: str, d: str) -> list[Fare]:
        """The fares from o to d: those listed that way, then those SNCF lists only the other way."""

        rows = list(self._fares.get((o, d), ()))
        have = {f[:4] for f in rows}
        rows += [f for f in self._fares.get((d, o), ()) if f[:4] not in have]
        return sorted(rows, key=_order)

    def _rank(self, pair: tuple[str, str]) -> tuple[Any, ...]:
        o, d = pair
        return (-(self._reach.get(o, 0) + self._reach.get(d, 0)), self.names[o], self.names[d])

    def routes(self, origins: list[str], destinations: list[str]) -> list[tuple[list[tuple[str, str]], list[Fare]]]:
        """The listed routes between the two sets of stations, as (station pairs, fares): SNCF often prices
        a city's stations alike, so pairs with the same fares come together. The busiest stations' first."""

        groups: dict[tuple[Fare, ...], list[tuple[str, str]]] = {}
        for o in origins:
            for d in destinations:
                if o != d:
                    rows = self.route(o, d)
                    if rows:
                        groups.setdefault(tuple(rows), []).append((o, d))
        out = [(sorted(pairs, key=self._rank), list(rows)) for rows, pairs in groups.items()]
        out.sort(key=lambda g: self._rank(g[0][0]))
        return out

    def city(self, codes: list[str]) -> list[str]:
        """Every station in the same cities as these, going by the first word of SNCF's names."""

        cities = set()
        for c in codes:
            first = norm(self.names.get(c)).split()[:1]
            if first and first[0] not in NOT_A_CITY and len(first[0]) >= 3:
                cities.add(first[0])
        return self._codes([n for n in self._by_name if n.split()[0] in cities]) if cities else []


def fare_out(f: Fare) -> dict[str, Any]:
    row: dict[str, Any] = {
        "operator": OPERATORS.get(f.operator, f.operator),
        "class": CLASSES.get(f.cls, f.cls),
        "fare": FARES.get(f.fare, f.fare),
        "fare_fr": f.fare,
        "place": PLACES.get(f.place, f.place) or None,
    }
    if f.low == f.high:
        row["eur"] = f.low
    else:
        row["eur_from"], row["eur_to"] = f.low, f.high
    return clean(row)


class FrenchFares:
    def __init__(self, sncf: SNCF, rail: Rail, *, clock: Callable[[], float] = time.monotonic):
        self.sncf, self.rail, self._clock = sncf, rail, clock
        self._tables: FareTables | None = None
        self._updated: dict[str, str] = {}
        self._read_at: float | None = None
        self._tried_at: float | None = None
        self._lock = asyncio.Lock()

    def _fresh(self, now: float) -> FareTables | None:
        if self._tables is not None and self._read_at is not None and now - self._read_at < KEEP_S:
            return self._tables
        return None

    async def tables(self) -> FareTables:
        """SNCF's tables: read when first needed and again after a day. A failed read keeps the old ones."""

        fresh = self._fresh(self._clock())
        if fresh:
            return fresh
        async with self._lock:
            now = self._clock()
            fresh = self._fresh(now)
            if fresh:
                return fresh
            if self._tables is not None and self._tried_at is not None and now - self._tried_at < RETRY_S:
                return self._tables
            self._tried_at = now
            try:
                tgv, ic, tgv_at, ic_at = await asyncio.gather(
                    self.sncf.table(TGV), self.sncf.table(INTERCITES), self.sncf.updated(TGV), self.sncf.updated(INTERCITES)
                )
                tables = await asyncio.to_thread(FareTables, tgv, ic)
                if not tables.count:
                    raise FRError("SNCF's fare tables came back empty.")
            except (FRError, csv.Error) as e:
                if self._tables is None:
                    raise e if isinstance(e, FRError) else FRError("SNCF's fare tables couldn't be read.") from None
                log.warning("SNCF fares: couldn't read the tables again (%s); keeping the old ones", e)
                return self._tables
            self._tables, self._read_at = tables, now
            self._updated = {k: v for k, v in (("TGV INOUI and OUIGO", tgv_at), ("Intercités", ic_at)) if v}
            log.info("SNCF fares: %d routes between %d stations", tables.count, len(tables.names))
            return tables

    async def knows(self, origin: Any, destination: Any) -> bool:
        """Whether SNCF's tables know both places by name, which makes it a French trip."""

        o, d = _words(origin), _words(destination)
        if not (o and d) or len(o) > 120 or len(d) > 120:
            return False
        try:
            t = await self.tables()
        except ServiceError:
            return False
        return bool(t.stations(o)) and bool(t.stations(d))

    async def _station(self, t: FareTables, value: Any, role: str) -> list[str]:
        s = _words(value)
        if not s:
            raise ToolError(f"Say the {role}: a station or city in France.")
        if len(s) > 120:
            raise ToolError(f"The {role} is too long for a station name.")
        if STOP_ID.fullmatch(s):  # an id from find_stations: SNCF's tables know stations by name
            named = self.rail._known.get(s, {}).get("name")
            if not named:
                raise ToolError(f"Give the {role} by name (for example 'Paris Gare de Lyon').")
            s = named
        codes = t.stations(s)
        if not codes:  # Transitous may know it by a name closer to SNCF's: 'Gare du Nord' is 'Paris Gare du Nord'
            try:
                st = await self.rail._station(s, trains_only=True, role=role)
            except (ToolError, ServiceError):
                st = {}
            if st.get("name") and str(st.get("country") or "FR").upper() == "FR":
                codes = t.stations(st["name"])
        if not codes:
            raise ToolError(
                f"SNCF's fare tables have no station matching {s!r}. They cover the stations TGV INOUI, OUIGO and "
                "Intercités trains call at, by SNCF's names (e.g. 'Paris Gare de Lyon', 'Lyon Part Dieu', 'Marseille "
                "St Charles'). Regional TER fares aren't in SNCF's open data."
            )
        if len(codes) > MAX_STATIONS:
            some = ", ".join(t.names[c] for c in codes[:5])
            raise ToolError(f"{s!r} fits {len(codes)} stations in SNCF's fare tables ({some}, ...): name the station.")
        return codes

    async def fares(self, a: dict[str, Any]) -> dict[str, Any]:
        t = await self.tables()
        origins = await self._station(t, a.get("origin"), "origin")
        destinations = await self._station(t, a.get("destination"), "destination")
        found = t.routes(origins, destinations)

        def said(pairs: list[tuple[str, str]], n: int) -> list[str]:
            out = [f"{t.names[o]} to {t.names[d]}" for o, d in pairs[:n]]
            return out + [f"and {len(pairs) - n} more"] if len(pairs) > n else out

        if not found:
            names = ", ".join(t.names[c] for c in origins[:3]), ", ".join(t.names[c] for c in destinations[:3])
            near = t.routes(t.city(origins) or origins, t.city(destinations) or destinations)
            msg = f"SNCF's fare tables list no route between {names[0]} and {names[1]}."
            if near:
                msg += " They do list " + "; ".join(said([p for pairs, _ in near for p in pairs], 4)) + "."
            raise ToolError(msg + " Regional TER fares aren't in SNCF's open data: see sncf-connect.com.")
        routes = [{"stations": said(pairs, 8), "fares": [fare_out(f) for f in rows]} for pairs, rows in found[:MAX_ROUTES]]
        notes = [
            "Each range is SNCF's published span for that fare, one way: from the cheapest price SNCF sells on "
            "this route to the dearest. It isn't the price of a given train or day: TGV INOUI and OUIGO prices "
            "move with demand and with how early one books.",
            "SNCF prices many routes between the same cities alike, so a fare list can hold for several pairs of "
            "stations; that isn't to say a direct train runs between each pair (plan_journey says which do).",
            "SNCF lists each TGV INOUI and Intercités route once, under one direction; those fares are shown for "
            "either direction.",
            "Regional TER trains aren't in SNCF's open fare data.",
        ]
        if a.get("when"):
            notes.append("The ranges don't change with the date asked: see sncf-connect.com or ouigo.com for a given train's price.")
        if a.get("children"):
            notes.append("Children's fares aren't in SNCF's open data: see sncf-connect.com.")
        more = said([p for pairs, _ in found[MAX_ROUTES:] for p in pairs], 6)
        return clean(
            {
                "currency": "EUR",
                "routes": routes,
                "more_routes": more or None,
                "notes": notes,
                "buy_at": BUY_AT,
                "sncf_tables_updated": self._updated or None,
                "attribution": FR_ATTRIBUTION,
            }
        )

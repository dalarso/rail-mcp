"""DB's own word on German stations (db.py, OpenBoards):

- `departures` at a German station gains DB's details on each train it can match (by train number and
  planned time): DB's delay reasons and service deviations (German only, as DB gives them), notes,
  cancellations, replacement buses, and DB's own live time and platform. DB's disruption notices for
  the station come once, at board level.
- `disruptions` for country DE: DB's notices for one station, and the trains there in the next two
  hours that are cancelled, late or have something DB wants travellers to know.

Matching keeps Transitous's rows (and their trip_ids for train_details). DB-only rows join the board
only when they are replacement or extra services, which Transitous may not have.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from .db import DB, DBError, db_stop
from .tools import Rail, ToolError, _count, _instant, clean, local, minutes_late, plain

DB_ATTRIBUTION = "Station boards and messages from DB InfraGO AG (OpenBoards, DB API Marketplace)."
DE_TZ = "Europe/Berlin"
MATCH_S = 120  # a DB row and a Transitous row are one train when their planned times are this close
LATE_MIN = 5  # disruptions lists trains at least this late
KINDS = {
    "HIGH_SPEED_TRAIN": "high-speed train",
    "INTERCITY_TRAIN": "intercity train",
    "INTER_REGIONAL_TRAIN": "interregional train",
    "REGIONAL_TRAIN": "regional train",
    "CITY_TRAIN": "suburban train",
    "SUBWAY": "metro",
    "TRAM": "tram",
    "BUS": "bus",
    "FERRY": "ferry",
}


def _text(m: dict[str, Any], *, short: bool = False) -> str:
    """A message's words: English when DB has them, else German."""

    ds = [d for d in m.get("descriptions") or [] if isinstance(d, dict)]
    ds.sort(key=lambda d: d.get("language") != "eng")
    for d in ds:
        t = plain(d.get("textShort") if short and d.get("textShort") else d.get("text") or d.get("textShort"))
        if t:
            return t
    return ""


def _text_lang(m: dict[str, Any]) -> tuple[str, str]:
    """(text, language): English when DB has it, else whatever it has."""

    ds = sorted((d for d in m.get("descriptions") or [] if isinstance(d, dict)), key=lambda d: d.get("language") != "eng")
    for d in ds:
        t = plain(d.get("text") or d.get("textShort"))
        if t:
            return t, str(d.get("language") or "")
    return "", ""


def _link(m: dict[str, Any]) -> str | None:
    for d in m.get("descriptions") or []:
        for link in (d or {}).get("links") or []:
            url = (link or {}).get("url")
            if isinstance(url, str) and url.startswith("https://"):
                return url
    return None


class Board:
    """One OpenBoards answer, read: its messages by id, station names by DB number, rows parsed."""

    def __init__(self, data: Any):
        data = data if isinstance(data, dict) else {}
        self.messages: dict[int, tuple[str, dict[str, Any]]] = {}
        for category, items in (data.get("messages") or {}).items():
            for m in items if isinstance(items, list) else []:
                if isinstance(m, dict) and isinstance(m.get("messageID"), int):
                    self.messages[m["messageID"]] = (category, m)
        self.names: dict[str, str] = {}
        for sp in data.get("stopPlaces") or []:
            if isinstance(sp, dict) and sp.get("evaNumber"):
                names = sorted(sp.get("localizedNames") or [], key=lambda n: (n or {}).get("language") != "deu")
                if names and names[0].get("name"):
                    self.names[str(sp["evaNumber"])] = names[0]["name"]
        stations = [s for s in data.get("stations") or [] if isinstance(s, dict)]
        names = (stations[0].get("localizedNames") or []) if stations else []
        self.station = next((n.get("name") for n in names if isinstance(n, dict) and n.get("name")), None)
        raw = data.get("departures") if isinstance(data.get("departures"), list) else data.get("arrivals")
        self.rows = [self.row(r) for r in raw or [] if isinstance(r, dict) and isinstance(r.get("transport"), dict)]

    def row(self, r: dict[str, Any]) -> dict[str, Any]:
        t = r["transport"]
        ids = [i for i in r.get("messages") or [] if isinstance(i, int) and i in self.messages]
        by = lambda cat: [self.messages[i][1] for i in ids if self.messages[i][0] == cat]  # noqa: E731
        line = (t.get("line") or {}).get("name") if isinstance(t.get("line"), dict) else None
        number = t.get("journeyNumber")
        direction = ((t.get("direction") or {}).get("stopPlaces") or [{}])[0] if isinstance(t.get("direction"), dict) else {}
        replacement = t.get("replacementTransport") if isinstance(t.get("replacementTransport"), dict) else None
        info = r.get("journeyInfo") if isinstance(r.get("journeyInfo"), dict) else {}
        notes = [_text_lang(m) for m in by("notes")]
        together = []
        for partner in r.get("travelsWith") or []:
            if not isinstance(partner, dict):
                continue
            pline = (partner.get("line") or {}).get("name") if isinstance(partner.get("line"), dict) else None
            pnum = partner.get("journeyNumber")
            together.append(
                clean(
                    {
                        "train": f"{pline or partner.get('category') or ''} {pnum}".strip() if pnum else partner.get("journeyDescription"),
                        "to": self.names.get(str((partner.get("destination") or {}).get("evaNumber"))),
                        "splits_at": self.names.get(str((partner.get("separationAt") or {}).get("evaNumber"))),
                    }
                )
            )
        return {
            "number": number if isinstance(number, int) else None,
            "train": f"{line or t.get('category') or ''} {number}".strip() if number else line or t.get("category"),
            "kind": KINDS.get(str(t.get("type")), str(t.get("type") or "").lower().replace("_", " ") or None),
            "planned": r.get("timeSchedule"),
            "time": r.get("time") if r.get("timeType") != "SCHEDULE" else None,
            "platform": (r.get("platform") or {}).get("name") if isinstance(r.get("platform"), dict) else None,
            "platform_planned": (r.get("platformSchedule") or {}).get("name") if isinstance(r.get("platformSchedule"), dict) else None,
            "cancelled": r.get("cancelled") is True,
            "towards": self.names.get(str(direction.get("evaNumber"))) if isinstance(direction, dict) else None,
            "replacement": str(replacement.get("realType") or "replacement").lower() if replacement else None,
            # EXTRA is the second number of a coupled train (ICE 1925 runs with ICE 855): not a train of its own
            "extra": info.get("type") == "EXTRA",
            "travels_with": together,
            "reasons_de": [_text(m) for m in by("risCauseCodes") if _text(m)],
            "service_de": [_text(m) for m in by("risQualityDeviations") if _text(m)],
            "notes": [t for t, lang in notes if t and lang == "eng"],
            "notes_de": [t for t, lang in notes if t and lang != "eng"],
            "disruption_ids": [i for i in ids if self.messages[i][0] == "disruptions"],
        }

    def notices(self, only: set[int] | None = None, most: int = 6) -> list[dict[str, Any]]:
        out = []
        items = [(i, m) for i, (c, m) in self.messages.items() if c == "disruptions" and (only is None or i in only)]
        items.sort(key=lambda im: -(im[1].get("displayPriority") or 0))
        for i, m in items[:most]:
            out.append(
                clean(
                    {
                        "id": i,
                        "title": _text(m, short=True)[:200] or None,
                        "details": (_text(m)[:700] or None) if _text(m) != _text(m, short=True) else None,
                        "cause": str(m.get("cause") or "").lower().replace("_", " ") or None,
                        "link": _link(m),
                    }
                )
            )
        return out


def json_key(x: Any) -> str:
    return json.dumps(x, sort_keys=True, ensure_ascii=False)


def _number(train: Any) -> int | None:
    m = re.search(r"(\d+)\s*$", str(train or ""))
    return int(m.group(1)) if m else None


class DBTools:
    def __init__(self, db: DB, rail: Rail):
        self.db, self.rail = db, rail

    async def _board(self, stop: dict[str, list[str]], kind: str, start: datetime, end: datetime) -> Board:
        body = {
            "timeWindow": {
                "timeStart": start.astimezone(timezone.utc).replace(microsecond=0).isoformat(),
                "timeEnd": end.astimezone(timezone.utc).replace(microsecond=0).isoformat(),
            },
            "maxViaStops": 1,
            "maxEntriesPerTransportType": 40,
            "languages": ["eng", "deu"],
        }
        return Board(await self.db.board(kind, stop, body))

    async def enrich_board(
        self, station: dict[str, Any], arrivals: bool, rows: list[dict[str, Any]], out: dict[str, Any], long_distance: bool = False
    ) -> None:
        """Adds DB's details to a Transitous board at a German station (Rail.departures calls it). Replacement
        services only DB knows join the board, unless it's long-distance only."""

        stop = db_stop(station.get("id"))
        if not stop or not rows:
            return
        times = [t for t in (_instant(r.get("scheduled") or r.get("time")) for r in rows) if t]
        if not times:
            return
        start, end = min(times) - timedelta(minutes=1), max(times) + timedelta(minutes=1)
        end = min(end, start + timedelta(hours=4))
        try:
            board = await self._board(stop, "arrivals" if arrivals else "departures", start, end)
        except DBError as e:
            out["db_note"] = f"DB's own board couldn't be added: {e}"
            return
        used: set[int] = set()
        shown: set[int] = set()
        for row in rows:
            n = _number(row.get("train"))
            planned = _instant(row.get("scheduled") or row.get("time"))
            if n is None or planned is None:
                continue
            for i, d in enumerate(board.rows):
                if i in used or d["number"] != n:
                    continue
                dp = _instant(d["planned"])
                if dp is None or abs((dp - planned).total_seconds()) > MATCH_S:
                    continue
                used.add(i)
                self._merge(row, d)
                shown.update(d["disruption_ids"])
                break
        if not long_distance:
            rows.extend(self._db_row(d, arrivals) for i, d in enumerate(board.rows) if i not in used and d["replacement"] and not d["extra"])
        rows.sort(key=lambda r: str(r.get("time") or ""))  # DB's live times can reorder the board
        notices = board.notices(shown)
        if notices:
            out["db_disruptions"] = notices
        out["db_attribution"] = DB_ATTRIBUTION

    @staticmethod
    def _merge(row: dict[str, Any], d: dict[str, Any]) -> None:
        if d["time"] and d["planned"]:  # DB's live time for its own stations
            late = minutes_late(d["planned"], d["time"])
            row["time"] = local(d["time"], DE_TZ)
            row["delay_min"] = late
            if late:
                row["scheduled"] = local(d["planned"], DE_TZ)
            else:
                row.pop("scheduled", None)
            row["live"] = True
        if d["platform"]:
            row["platform"] = d["platform"]
            if d["platform_planned"] and d["platform_planned"] != d["platform"]:
                row["platform_was"] = d["platform_planned"]
            else:
                row.pop("platform_was", None)
        if d["cancelled"]:
            row["cancelled"] = True
        for k in ("replacement", "reasons_de", "service_de", "notes", "notes_de", "travels_with"):
            if d[k]:
                row[k] = list({json_key(x): x for x in d[k]}.values())[:4] if isinstance(d[k], list) else d[k]
        if d["disruption_ids"]:
            row["see_db_disruptions"] = list(dict.fromkeys(d["disruption_ids"]))[:6]

    @staticmethod
    def _db_row(d: dict[str, Any], arrivals: bool) -> dict[str, Any]:
        row: dict[str, Any] = {"time": local(d["time"] or d["planned"], DE_TZ), "train": d["train"], "kind": d["kind"]}
        if d["time"] and d["planned"]:
            row["delay_min"] = minutes_late(d["planned"], d["time"])
        row["from" if arrivals else "to"] = d["towards"]
        DBTools._merge(row, {**d, "time": None})
        row["only_in_db"] = True
        return clean(row)

    async def disruptions(self, a: dict[str, Any]) -> dict[str, Any]:
        if not a.get("station"):
            raise ToolError("For Germany, name a station: DB's notices are per station.")
        st = await self.rail._station(a.get("station"), trains_only=True, role="station")
        stop = db_stop(st.get("id"))
        if not stop:
            raise ToolError(
                f"Couldn't find DB's id for {st.get('name')!r}. Try find_stations and pass a German station's id, "
                "or use departures."
            )
        hours = _count(a.get("hours"), 1, 4, 2)
        now = datetime.now(timezone.utc)
        board = await self._board(stop, "departures", now - timedelta(minutes=5), now + timedelta(hours=hours))
        trains = []
        for d in board.rows:
            if d["extra"] and d["travels_with"]:  # its partner's row speaks for the coupled train
                continue
            late = minutes_late(d["planned"], d["time"]) if d["time"] else None
            if not (d["cancelled"] or (late or 0) >= LATE_MIN or d["reasons_de"] or d["service_de"] or d["replacement"]):
                continue
            trains.append(
                clean(
                    {
                        "time": local(d["time"] or d["planned"], DE_TZ),
                        "scheduled": local(d["planned"], DE_TZ) if late else None,
                        "train": d["train"],
                        "to": d["towards"],
                        "delay_min": late,
                        "cancelled": d["cancelled"] or None,
                        "platform": d["platform"],
                        "platform_was": d["platform_planned"] if d["platform_planned"] != d["platform"] else None,
                        "replacement": d["replacement"],
                        "travels_with": d["travels_with"],
                        "reasons_de": list(dict.fromkeys(d["reasons_de"]))[:3],
                        "service_de": list(dict.fromkeys(d["service_de"]))[:3],
                    }
                )
            )
        trains.sort(key=lambda r: str(r.get("time") or ""))
        out: dict[str, Any] = {
            "country": "DE",
            "operator": "DB",
            "station": board.station or st.get("name"),
            "window_hours": hours,
            "disruptions": board.notices(None, 8),
            "trains_affected": trains[:20],
            "more_trains": len(trains) - 20 if len(trains) > 20 else None,
            "language_note": "reasons_de, service_de and notes_de are DB's own words, in German only: translate them for the traveller.",
            "attribution": DB_ATTRIBUTION,
        }
        if not out["disruptions"] and not trains:
            out["note"] = "DB reports nothing unusual there for that window."
        return clean(out)

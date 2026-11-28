"""Italy's live word (it.py, ViaggiaTreno), for Trenitalia's and Trenord's trains:

- `departures` at an Italian station: each train matched by number and planned time gains ViaggiaTreno's
  live delay, actual platform, cancellation and status.
- `train_details` for an Italian train: its live run (`live_italy`): the current delay, where it was last
  seen, and actual times and platforms at the stations it has passed.
- `disruptions` for IT: Trenitalia's national infomobility notices, in Italian.

ViaggiaTreno doesn't forecast: a train that hasn't left shows delay 0, which isn't "on time", so a delay
is only claimed for a train that is running or has left.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .db_tools import _number
from .it import ITError, ViaggiaTreno
from .tools import Rail, _instant, clean, local, plain

IT_TZ = "Europe/Rome"
IT_ATTRIBUTION = "Live Italian train data from ViaggiaTreno (Trenitalia), for personal information only."
MATCH_S = 120
TRENITALIA_ID = re.compile(r"(?:^|_)(\d{5}):station$")  # Transitous's Trenitalia stops carry RFI's code: it-trenitalia_01700:station
ITALIAN_OPERATORS = ("trenitalia", "trenord", "tper", "tilo")
NOTICE = re.compile(r'<a\b[^>]*class="headingNewsAccordionBox([^"]*)"[^>]*>(.*?)</a>', re.S | re.I)


def vt_code(stop_id: Any) -> str | None:
    m = TRENITALIA_ID.search(str(stop_id or ""))
    return f"S{m.group(1)}" if m else None


def ms(value: Any) -> str | None:
    """A ViaggiaTreno time (ms since the epoch) as an ISO instant for local()."""

    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat()


def english(texts: Any) -> str | None:
    """ViaggiaTreno's comp* texts come in Italian, English, German…: the English one, else the Italian."""

    if isinstance(texts, list) and texts:
        return plain(texts[1] if len(texts) > 1 and texts[1] else texts[0]) or None
    return plain(texts) or None if isinstance(texts, str) else None


ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50}


def same_platform(a: str | None, b: str | None) -> bool:
    """'16' and 'XVI': some stations' planned platforms come in Roman numerals."""

    def arabic(s: str) -> str:
        s = s.strip().upper()
        if s and all(c in ROMAN for c in s):
            total = 0
            for i, c in enumerate(s):
                v = ROMAN[c]
                total += -v if i + 1 < len(s) and ROMAN[s[i + 1]] > v else v
            return str(total)
        return s

    return bool(a and b) and arabic(a) == arabic(b)


def running(d: dict[str, Any]) -> bool:
    return bool(d.get("circolante") or d.get("partito") or d.get("inStazione") or d.get("arrivato")) and not d.get("nonPartito")


def notices(html: str) -> list[dict[str, Any]]:
    out, seen = [], set()
    for cls, title in NOTICE.findall(html or ""):
        t = plain(title)
        if t and t not in seen:
            seen.add(t)
            out.append(clean({"title": t, "highlighted": True if "inEvidenza" in cls else None}))
    return out


class ItalyLive:
    def __init__(self, vt: ViaggiaTreno, rail: Rail):
        self.vt, self.rail = vt, rail

    async def _code(self, station: dict[str, Any]) -> str | None:
        code = vt_code(station.get("id"))
        if code or str(station.get("country") or "").upper() != "IT" or not station.get("name"):
            return code
        found = await self.vt.stations(str(station["name"]))
        name = " ".join(str(station["name"]).upper().split())
        exact = [c for n, c in found if n == name]
        return (exact or [c for _, c in found] or [None])[0]

    async def enrich_board(
        self, station: dict[str, Any], arrivals: bool, rows: list[dict[str, Any]], out: dict[str, Any], long_distance: bool = False
    ) -> None:
        try:
            code = await self._code(station)
        except ITError:
            code = None
        if not code or not rows:
            return
        times = [t for t in (_instant(r.get("scheduled") or r.get("time")) for r in rows) if t]
        if not times:
            return
        try:
            board = await self.vt.board(code, arrivals, min(times) - timedelta(minutes=1))
        except ITError as e:
            out["it_note"] = f"ViaggiaTreno's live data couldn't be added: {e}"
            return
        key = "orarioArrivo" if arrivals else "orarioPartenza"
        by_number: dict[int, list[dict[str, Any]]] = {}
        for d in board:
            if isinstance(d.get("numeroTreno"), int):
                by_number.setdefault(d["numeroTreno"], []).append(d)
        matched = 0
        for row in rows:
            n, planned = _number(row.get("train")), _instant(row.get("scheduled") or row.get("time"))
            if n is None or planned is None:
                continue
            for d in by_number.get(n, []):
                when = _instant(ms(d.get(key)))
                if when and abs((when - planned).total_seconds()) <= MATCH_S:
                    self._merge(row, d, when, arrivals)
                    matched += 1
                    break
        if matched:
            rows.sort(key=lambda r: str(r.get("time") or ""))
            out["it_attribution"] = IT_ATTRIBUTION

    @staticmethod
    def _merge(row: dict[str, Any], d: dict[str, Any], planned: datetime, arrivals: bool) -> None:
        late = d.get("ritardo")
        if isinstance(late, int) and not isinstance(late, bool) and late < 0 and not arrivals:
            late = 0  # an early arrival doesn't make a train leave before its time
        if running(d) and isinstance(late, int) and not isinstance(late, bool):
            row["time"] = local((planned + timedelta(minutes=late)).isoformat(), IT_TZ)
            row["delay_min"] = late
            if late:
                row["scheduled"] = local(planned.isoformat(), IT_TZ)
            else:
                row.pop("scheduled", None)
            row["live"] = True
        side = "Arrivo" if arrivals else "Partenza"
        actual = plain(d.get(f"binarioEffettivo{side}Descrizione")) or None
        planned_pl = plain(d.get(f"binarioProgrammato{side}Descrizione")) or None
        if actual or planned_pl:
            row["platform"] = actual or planned_pl
            if actual and planned_pl and not same_platform(actual, planned_pl):
                row["platform_was"] = planned_pl
            else:
                row.pop("platform_was", None)
        if d.get("provvedimento") == 1:
            row["cancelled"] = True
        status = plain(d.get("subTitle"))
        if status:
            row["status_it"] = status

    async def enrich_trip(self, legs: list[dict[str, Any]], out: dict[str, Any]) -> None:
        first = legs[0] if legs else {}
        operator = str(first.get("agencyName") or "").lower()
        start = (first.get("from") or {}) if isinstance(first.get("from"), dict) else {}
        if start.get("tz") != IT_TZ and not any(o in operator for o in ITALIAN_OPERATORS):
            return
        n = _number(out.get("train"))
        day = _instant(start.get("scheduledDeparture") or start.get("departure"))
        if n is None or day is None:
            return
        label_day = day.astimezone(ZoneInfo(IT_TZ)).strftime("%d/%m/%y")
        try:
            runs = [r for r in await self.vt.train_runs(n) if r[0].endswith(label_day)]
            if not runs:
                return
            run = await self.vt.run(runs[0][1], n, runs[0][2])
        except ITError as e:
            out["it_note"] = f"ViaggiaTreno's live run couldn't be added: {e}"
            return
        if not run:
            return
        stops = []
        for f in run.get("fermate") or []:
            if not isinstance(f, dict):
                continue
            # programmata is the arrival at a stop on the way, the departure at the first: say both, as planned and as run
            arrived, departed = ms(f.get("arrivoReale")), ms(f.get("partenzaReale"))
            pl_actual = plain(f.get("binarioEffettivoPartenzaDescrizione") or f.get("binarioEffettivoArrivoDescrizione")) or None
            pl_planned = plain(f.get("binarioProgrammatoPartenzaDescrizione") or f.get("binarioProgrammatoArrivoDescrizione")) or None
            stops.append(
                clean(
                    {
                        "station": f.get("stazione"),
                        "arrives": local(ms(f.get("arrivo_teorico")), IT_TZ),
                        "departs": local(ms(f.get("partenza_teorica")), IT_TZ),
                        "arrived": local(arrived, IT_TZ),
                        "departed": local(departed, IT_TZ),
                        "delay_min": f.get("ritardo") if (arrived or departed) else None,
                        "platform": pl_actual or pl_planned,
                        "platform_was": pl_planned if pl_actual and pl_planned and not same_platform(pl_actual, pl_planned) else None,
                    }
                )
            )
        live = clean(
            {
                "train": plain(run.get("compNumeroTreno")) or None,
                "from": run.get("origine"),
                "to": run.get("destinazione"),
                "delay_min": run.get("ritardo") if running(run) else None,
                "status": english(run.get("compRitardoAndamento")) if running(run) else None,
                "status_it": plain(run.get("subTitle")) or None,
                "last_seen": clean({"station": run.get("stazioneUltimoRilevamento"), "time": run.get("compOraUltimoRilevamento")})
                if run.get("stazioneUltimoRilevamento")
                else None,
                "cancelled": True if run.get("provvedimento") == 1 else None,
                "stops": stops,
            }
        )
        out["live_italy"] = live
        if running(run):
            out["live"] = True
        out["it_attribution"] = IT_ATTRIBUTION

    async def disruptions(self, a: dict[str, Any]) -> dict[str, Any]:
        try:
            items = notices(await self.vt.notices())
        except ITError as e:
            raise ITError(f"ViaggiaTreno's notices couldn't be read: {e}") from None
        out = {
            "country": "IT",
            "operator": "Trenitalia (ViaggiaTreno)",
            "notices": items[:20],
            "language_note": "Trenitalia's notices are in Italian: translate them for the traveller.",
            "note": "These are national. For one station, departures shows its live board." if a.get("station") else None,
            "attribution": IT_ATTRIBUTION,
        }
        if not items:
            out["note"] = "ViaggiaTreno lists no notices right now."
        return clean(out)

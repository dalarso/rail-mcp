import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from rail_mcp.config import Config
from rail_mcp.db import DB, DBError, db_stop
from rail_mcp.db_tools import Board, DBTools
from rail_mcp.extras import disruptions_tool
from rail_mcp.server import make_mcp
from rail_mcp.tools import Rail, ToolError

KOELN = {"type": "STOP", "id": "de-DELFI_de:05315:11201", "name": "Köln Hbf", "tz": "Europe/Berlin", "country": "DE"}


def desc(eng=None, deu=None, short=None, link=None):
    out = []
    if eng:
        out.append({"language": "eng", "text": eng, **({"textShort": short} if short else {}), **({"links": [{"url": link}]} if link else {})})
    if deu:
        out.append({"language": "deu", "text": deu})
    return out


def db_row(number, category, planned, time=None, platform="1", platform_planned=None, msgs=(), towards="8000105", **more):
    t = {"category": category, "journeyNumber": number, "type": more.pop("type", "HIGH_SPEED_TRAIN"),
         "direction": {"stopPlaces": [{"evaNumber": towards}]}, **more.pop("transport", {})}
    return {"departureId": f"x{number}", "transport": t, "timeSchedule": planned, "time": time or planned,
            "timeType": more.pop("timeType", "REAL"), "platform": {"name": platform},
            "platformSchedule": {"name": platform_planned or platform}, "messages": list(msgs),
            "journeyInfo": {"type": more.pop("journey_type", "REGULAR")}, **more}


ANSWER = {
    "messages": {
        "risCauseCodes": [{"messageID": 5, "code": "43", "descriptions": desc(deu="Verspätung eines vorausfahrenden Zuges")}],
        "risQualityDeviations": [{"messageID": 6, "code": "86", "descriptions": desc(deu="Gesamter Zug ohne Reservierung")}],
        "notes": [{"messageID": 7, "descriptions": desc(eng="Different train. Bistro in car 10.", deu="Anderes Fahrzeug.")},
                  {"messageID": 8, "descriptions": desc(deu="Größerer Spalt zwischen Zug und Bahnsteig.")}],
        "disruptions": [{"messageID": 2, "cause": "CONSTRUCTION", "displayPriority": 60,
                         "descriptions": desc(eng="Bridge works: S1 and S2 suspended between Höchst and Ost all weekend.",
                                              short="S1/S2: no trains Höchst – Ost", link="https://him.static-bahn.de/x.pdf")}],
        "attributes": [{"messageID": 9, "code": "FK", "descriptions": desc(deu="Fahrradmitnahme begrenzt möglich")}],
    },
    "stopPlaces": [{"evaNumber": "8000105", "localizedNames": [{"language": "deu", "name": "Frankfurt (Main) Hbf"}]},
                   {"evaNumber": "8000207", "localizedNames": [{"language": "deu", "name": "Köln Hbf"}]}],
    "stations": [{"localizedNames": [{"language": "deu", "name": "Köln Hbf"}], "stada": "3320"}],
    "departures": [
        db_row(1036, "ICE", "2026-11-28T08:00:00+01:00", "2026-11-28T08:08:30+01:00", platform="5", platform_planned="4",
               msgs=[5, 6, 7, 8, 9, 2],
               travelsWith=[{"category": "ICE", "journeyNumber": 1925, "destination": {"evaNumber": "8000207"},
                             "separationAt": {"evaNumber": "8000105"}}]),
        db_row(1925, "ICE", "2026-11-28T08:00:00+01:00", "2026-11-28T08:08:30+01:00", platform="5", journey_type="EXTRA",
               travelsWith=[{"category": "ICE", "journeyNumber": 1036}], msgs=[5]),
        db_row(4504, "RE", "2026-11-28T08:10:00+01:00", cancelled=True, type="REGIONAL_TRAIN", transport={"line": {"name": "RE5"}}),
        db_row(99001, "BUS", "2026-11-28T08:12:00+01:00", type="BUS", transport={"replacementTransport": {"realType": "BUS"}},
               towards="8000207"),
        db_row(2025, "IC", "2026-11-28T08:20:00+01:00", timeType="SCHEDULE"),
    ],
}


class FakeDB:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer, error, []

    async def board(self, kind, stop, body):
        self.calls.append((kind, stop, body))
        if self.error:
            raise self.error
        return self.answer


class FakeTransitous:
    async def geocode(self, text, **kw):
        return [KOELN] if "köln" in text.lower() else []


class PiecesTest(unittest.TestCase):
    def test_db_stop(self):
        self.assertEqual(db_stop("de-DELFI_de:05315:11201"), {"dhids": ["de:05315:11201"]})
        self.assertEqual(db_stop("at-Railway-Current-Reference-Data-2026_de:11000:900003200:2:52"), {"dhids": ["de:11000:900003200"]})
        self.assertEqual(db_stop("de-DELFI_000008000105"), {"evaNumbers": ["8000105"]})
        self.assertIsNone(db_stop("nl-OpenOV_stoparea:1"))
        self.assertIsNone(db_stop(None))

    def test_board_rows(self):
        b = Board(ANSWER)
        self.assertEqual(b.station, "Köln Hbf")
        ice, extra, re5, bus, ic = b.rows
        self.assertEqual((ice["train"], ice["number"], ice["towards"]), ("ICE 1036", 1036, "Frankfurt (Main) Hbf"))
        self.assertEqual(ice["reasons_de"], ["Verspätung eines vorausfahrenden Zuges"])
        self.assertEqual(ice["service_de"], ["Gesamter Zug ohne Reservierung"])
        self.assertEqual(ice["notes"], ["Different train. Bistro in car 10."])  # English when DB has it
        self.assertEqual(ice["notes_de"], ["Größerer Spalt zwischen Zug und Bahnsteig."])  # German-only, marked so
        self.assertEqual(ice["travels_with"], [{"train": "ICE 1925", "to": "Köln Hbf", "splits_at": "Frankfurt (Main) Hbf"}])
        self.assertTrue(extra["extra"])
        self.assertEqual(ice["disruption_ids"], [2])
        self.assertEqual(re5["train"], "RE5 4504")
        self.assertTrue(re5["cancelled"])
        self.assertFalse(bus["extra"])
        self.assertEqual(bus["replacement"], "bus")
        self.assertIsNone(ic["time"])  # timetable only
        self.assertEqual(b.notices(), [{"id": 2, "title": "S1/S2: no trains Höchst – Ost",
                                        "details": "Bridge works: S1 and S2 suspended between Höchst and Ost all weekend.",
                                        "cause": "construction", "link": "https://him.static-bahn.de/x.pdf"}])


class EnrichTest(unittest.IsolatedAsyncioTestCase):
    async def test_board_gains_dbs_word(self):
        db = FakeDB(ANSWER)
        tools = DBTools(db, Rail(FakeTransitous()))
        rows = [
            {"time": "2026-11-28T08:00+01:00", "delay_min": 0, "train": "ICE 1036", "to": "Frankfurt(Main)Hbf", "platform": "4",
             "live": True, "trip_id": "t1"},
            {"time": "2026-11-28T08:10+01:00", "train": "RE5 4504", "to": "Koblenz", "live": False, "trip_id": "t2"},
            {"time": "2026-11-28T08:15+01:00", "train": "S 12", "to": "Horrem", "live": True, "trip_id": "t3"},
        ]
        out = {}
        await tools.enrich_board({"id": KOELN["id"], "name": "Köln Hbf"}, False, rows, out)
        kind, stop, body = db.calls[0]
        self.assertEqual((kind, stop), ("departures", {"dhids": ["de:05315:11201"]}))
        self.assertEqual(body["timeWindow"], {"timeStart": "2026-11-28T06:59:00+00:00", "timeEnd": "2026-11-28T07:16:00+00:00"})
        ice, re5, bus, s12 = rows  # the DB-only replacement bus joins in time order; ICE 1925 (coupled) doesn't
        self.assertEqual((ice["time"], ice["scheduled"], ice["delay_min"]), ("2026-11-28T08:08+01:00", "2026-11-28T08:00+01:00", 8))
        self.assertEqual((ice["platform"], ice["platform_was"]), ("5", "4"))
        self.assertEqual(ice["reasons_de"], ["Verspätung eines vorausfahrenden Zuges"])
        self.assertEqual(ice["see_db_disruptions"], [2])
        self.assertEqual(ice["travels_with"][0]["splits_at"], "Frankfurt (Main) Hbf")
        self.assertEqual(ice["trip_id"], "t1")  # still good for train_details
        self.assertTrue(re5["cancelled"])
        self.assertEqual((bus["train"], bus["replacement"], bus["only_in_db"], bus["to"]), ("BUS 99001", "bus", True, "Köln Hbf"))
        self.assertNotIn("reasons_de", s12)  # no DB train with that number: untouched
        self.assertEqual([n["id"] for n in out["db_disruptions"]], [2])
        self.assertIn("DB InfraGO", out["db_attribution"])

    async def test_long_distance_boards_get_no_replacement_buses_and_rows_follow_dbs_times(self):
        tools = DBTools(FakeDB(ANSWER), Rail(FakeTransitous()))
        rows = [
            {"time": "2026-11-28T08:00+01:00", "train": "ICE 1036", "live": True},
            {"time": "2026-11-28T08:05+01:00", "train": "IC 2025", "live": True},
        ]
        await tools.enrich_board({"id": KOELN["id"]}, False, rows, {}, True)
        self.assertEqual([r["train"] for r in rows], ["IC 2025", "ICE 1036"])  # the ICE is 8 late by DB: now 08:08
        self.assertFalse(any(r.get("only_in_db") for r in rows))

    async def test_no_call_without_a_german_id_and_errors_are_a_note(self):
        db = FakeDB(ANSWER)
        tools = DBTools(db, Rail(FakeTransitous()))
        await tools.enrich_board({"id": "nl-OpenOV_stoparea:1"}, False, [{"time": "2026-11-28T08:00+01:00", "train": "IC 1"}], {})
        self.assertEqual(db.calls, [])
        tools = DBTools(FakeDB(error=DBError("DB had trouble (HTTP 503).")), Rail(FakeTransitous()))
        out = {}
        rows = [{"time": "2026-11-28T08:00+01:00", "train": "ICE 1036"}]
        await tools.enrich_board({"id": KOELN["id"]}, False, rows, out)
        self.assertIn("HTTP 503", out["db_note"])
        self.assertEqual(rows, [{"time": "2026-11-28T08:00+01:00", "train": "ICE 1036"}])

    async def test_disruptions_de(self):
        db = FakeDB(ANSWER)
        tools = DBTools(db, Rail(FakeTransitous()))
        out = await tools.disruptions({"station": "Köln Hbf"})
        self.assertEqual(out["station"], "Köln Hbf")
        self.assertEqual([t["train"] for t in out["trains_affected"]], ["ICE 1036", "RE5 4504", "BUS 99001"])
        self.assertEqual(out["trains_affected"][0]["delay_min"], 8)
        self.assertEqual(out["disruptions"][0]["cause"], "construction")
        self.assertIn("German", out["language_note"])
        with self.assertRaises(ToolError):
            await tools.disruptions({})
        with self.assertRaises(ToolError):
            await tools.disruptions({"station": "Nowhere Junction"})


class DispatchTest(unittest.IsolatedAsyncioTestCase):
    async def test_routes_by_country(self):
        seen = []

        async def nl(a):
            seen.append(("NL", a))
            return {"ok": "nl"}

        async def de(a):
            seen.append(("DE", a))
            return {"ok": "de"}

        tool = disruptions_tool({"NL": nl, "DE": de})
        self.assertEqual(tool.listing()["inputSchema"]["required"], ["country"])
        self.assertEqual(await tool.run({"country": "de", "station": "Köln Hbf"}), {"ok": "de"})
        self.assertEqual(seen[-1], ("DE", {"station": "Köln Hbf"}))
        with self.assertRaises(ToolError):
            await tool.run({"station": "x"})
        with self.assertRaises(ToolError):
            await tool.run({"country": "DE", "station": "x", "include_planned": True})
        with self.assertRaises(ToolError):
            await tool.run({"country": "NL", "hours": 2})
        only = disruptions_tool({"NL": nl})
        self.assertNotIn("required", only.listing()["inputSchema"])
        self.assertEqual(await only.run({}), {"ok": "nl"})
        self.assertNotIn("hours", only.listing()["inputSchema"]["properties"])

    async def test_wiring(self):
        mcp, close = make_mcp(Config(db_client_id="id", db_api_key="key", sncf_fares=False), None)
        self.assertIn("disruptions", mcp.tools)
        self.assertNotIn("fares", mcp.tools)
        self.assertIn("reasons_de", mcp.instructions)
        await close()


async def board_handler(request: web.Request) -> web.Response:
    if request.headers.get("DB-Api-Key") != "secret":
        return web.json_response({"httpCode": "403", "httpMessage": "Forbidden", "moreInformation": "Not registered to plan"}, status=403)
    body = await request.json()
    seen = {k: request.headers.get(k, "") for k in ("DB-Client-Id", "User-Agent", "Origin", "Sec-Fetch-Site")}
    return web.json_response({"departures": [], "seen": seen, "body": body})


class DBClientTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = web.Application()
        app.router.add_post("/departures", board_handler)
        self.server = TestServer(app)
        await self.server.start_server()

    async def asyncTearDown(self):
        await self.server.close()

    async def test_keys_headers_and_body(self):
        db = DB("client", "secret", base=str(self.server.make_url("")))
        try:
            data = await db.board("departures", {"dhids": ["de:05315:11201"]}, {"maxViaStops": 1})
            self.assertEqual(data["body"], {"stopPlaceOrStation": {"dhids": ["de:05315:11201"]}, "maxViaStops": 1})
            self.assertEqual(data["seen"]["DB-Client-Id"], "client")
            self.assertIn("Chrome/158", data["seen"]["User-Agent"])
            self.assertEqual(data["seen"]["Origin"], "https://developers.deutschebahn.com")
        finally:
            await db.close()

    async def test_not_subscribed(self):
        db = DB("client", "wrong", base=str(self.server.make_url("")))
        try:
            with self.assertRaises(DBError) as e:
                await db.board("departures", {"dhids": ["de:05315:11201"]}, {})
            self.assertIn("subscribed to OpenBoards", str(e.exception))
        finally:
            await db.close()


if __name__ == "__main__":
    unittest.main()

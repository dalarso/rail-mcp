import unittest
from datetime import datetime, timezone

from rail_mcp.config import Config
from rail_mcp.extras import disruptions_tool
from rail_mcp.it import ITError, js_date
from rail_mcp.it_tools import ItalyLive, english, notices, same_platform, vt_code
from rail_mcp.mcp import Mcp
from rail_mcp.server import make_mcp
from rail_mcp.tools import Rail, Tool

T0830 = int(datetime(2026, 11, 28, 7, 30, tzinfo=timezone.utc).timestamp() * 1000)  # 08:30 in Rome
T0843 = int(datetime(2026, 11, 28, 7, 43, tzinfo=timezone.utc).timestamp() * 1000)
T0900 = int(datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc).timestamp() * 1000)
DAY = int(datetime(2026, 11, 27, 23, 0, tzinfo=timezone.utc).timestamp() * 1000)

BOARD = [
    {"numeroTreno": 9613, "orarioPartenza": T0830, "ritardo": 12, "partito": True, "circolante": True,
     "binarioProgrammatoPartenzaDescrizione": None, "binarioEffettivoPartenzaDescrizione": "8", "provvedimento": 0},
    {"numeroTreno": 25510, "orarioPartenza": T0843, "ritardo": 2, "circolante": True,
     "binarioProgrammatoPartenzaDescrizione": "4", "binarioEffettivoPartenzaDescrizione": "7", "provvedimento": 0},
    {"numeroTreno": 2355, "orarioPartenza": T0900, "ritardo": 0, "nonPartito": True, "provvedimento": 1,
     "subTitle": "Treno cancellato"},
]

RUN = {
    "compNumeroTreno": " FR 9613", "origine": "MILANO CENTRALE", "destinazione": "NAPOLI CENTRALE", "ritardo": 12,
    "circolante": True, "stazioneUltimoRilevamento": "MILANO ROGOREDO", "compOraUltimoRilevamento": "08:51",
    "compRitardoAndamento": ["con un ritardo di 12 min.", "12 minutes late"], "subTitle": "", "provvedimento": 0,
    "fermate": [
        {"stazione": "MILANO CENTRALE", "programmata": T0830, "partenza_teorica": T0830, "partenzaReale": T0830 + 12 * 60000,
         "ritardo": 12, "binarioEffettivoPartenzaDescrizione": "8"},
        {"stazione": "BOLOGNA C.LE/AV", "programmata": T0900 + 3600000, "arrivo_teorico": T0900 + 3600000,
         "partenza_teorica": T0900 + 3780000, "ritardo": 0},
    ],
}


class FakeVT:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    async def stations(self, name):
        self.calls.append(("stations", name))
        return [("MILANO CENTRALE", "S01700"), ("MILANO CADORNA", "S01066")]

    async def board(self, code, arrivals, when):
        self.calls.append(("board", code, arrivals, when))
        if self.error:
            raise self.error
        return BOARD

    async def train_runs(self, number):
        self.calls.append(("runs", number))
        return [("9613 - MILANO CENTRALE - 28/11/26", "S01700", DAY), ("9613 - MILANO CENTRALE - 27/11/26", "S01700", DAY - 86400000)]

    async def run(self, origin, number, day):
        self.calls.append(("run", origin, number, day))
        return RUN

    async def notices(self):
        return ('<ul><li><a href="#" id="x" class="headingNewsAccordionBox inEvidenza" id="A">Linea Ventimiglia - Cuneo: '
                'circolazione sospesa</a></li><li><a href="#" class="headingNewsAccordionBox " id="B">INFOTRENI FRECCE</a></li>'
                '<li><a href="#" class="headingNewsAccordionBox " id="C">INFOTRENI FRECCE</a></li></ul>')


class FakeTransitous:
    pass


class PiecesTest(unittest.TestCase):
    def test_pieces(self):
        self.assertEqual(vt_code("it-trenitalia_01700:station"), "S01700")
        self.assertIsNone(vt_code("de-DELFI_de:05315:11201"))
        self.assertEqual(js_date(datetime(2026, 11, 28, 7, 54, 46, tzinfo=timezone.utc)), "Sat Nov 28 2026 08:54:46 GMT+0100")
        self.assertEqual(js_date(datetime(2026, 7, 3, 7, 0, tzinfo=timezone.utc)), "Fri Jul 03 2026 09:00:00 GMT+0200")
        self.assertEqual(english(["ritardo 2 min.", "delay 2 min.", "Versp&#228;tung 2 Min."]), "delay 2 min.")
        self.assertEqual(notices(""), [])
        self.assertTrue(same_platform("16", "XVI"))
        self.assertTrue(same_platform("4", "IV"))
        self.assertFalse(same_platform("7", "4"))


class BoardTest(unittest.IsolatedAsyncioTestCase):
    async def test_board(self):
        vt = FakeVT()
        italy = ItalyLive(vt, Rail(FakeTransitous()))
        rows = [
            {"time": "2026-11-28T08:30+01:00", "train": "FR 9613", "to": "Napoli", "live": False},
            {"time": "2026-11-28T08:43+01:00", "train": "RE80 25510", "to": "Chiasso", "platform": "4", "live": False},
            {"time": "2026-11-28T09:00+01:00", "train": "RE13 2355", "to": "Asti", "live": False},
            {"time": "2026-11-28T09:05+01:00", "train": "FR 9999", "to": "Roma", "live": False},
        ]
        out = {}
        await italy.enrich_board({"id": "it-trenitalia_01700:station", "name": "MILANO CENTRALE"}, False, rows, out)
        self.assertEqual(vt.calls[0][:3], ("board", "S01700", False))
        fr, reg, re13, other = rows
        self.assertEqual((fr["time"], fr["delay_min"], fr["scheduled"], fr["platform"], fr["live"]),
                         ("2026-11-28T08:42+01:00", 12, "2026-11-28T08:30+01:00", "8", True))
        self.assertEqual((reg["platform"], reg["platform_was"], reg["delay_min"]), ("7", "4", 2))
        self.assertTrue(re13["cancelled"])
        self.assertNotIn("delay_min", re13)  # not left yet: ViaggiaTreno's 0 isn't "on time"
        self.assertEqual(re13["status_it"], "Treno cancellato")
        self.assertNotIn("delay_min", other)
        self.assertIn("ViaggiaTreno", out["it_attribution"])

    async def test_early_trains_leave_on_time_but_arrive_early(self):
        early = [{"numeroTreno": 9620, "orarioPartenza": T0830, "orarioArrivo": T0830, "ritardo": -5, "circolante": True}]

        class EarlyVT(FakeVT):
            async def board(self, code, arrivals, when):
                return early

        italy = ItalyLive(EarlyVT(), Rail(FakeTransitous()))
        dep = [{"time": "2026-11-28T08:30+01:00", "train": "FR 9620"}]
        await italy.enrich_board({"id": "it-trenitalia_08409:station"}, False, dep, {})
        self.assertEqual((dep[0]["time"], dep[0]["delay_min"]), ("2026-11-28T08:30+01:00", 0))
        arr = [{"time": "2026-11-28T08:30+01:00", "train": "FR 9620"}]
        await italy.enrich_board({"id": "it-trenitalia_08409:station"}, True, arr, {})
        self.assertEqual((arr[0]["time"], arr[0]["delay_min"]), ("2026-11-28T08:25+01:00", -5))

    async def test_station_by_name_and_errors(self):
        vt = FakeVT(error=ITError("ViaggiaTreno had trouble (HTTP 503)."))
        italy = ItalyLive(vt, Rail(FakeTransitous()))
        out = {}
        await italy.enrich_board({"id": "it-Lombardia-Trenord_x", "name": "Milano Centrale", "country": "IT"}, False,
                                 [{"time": "2026-11-28T08:30+01:00", "train": "FR 9613"}], out)
        self.assertEqual(vt.calls[0], ("stations", "Milano Centrale"))
        self.assertEqual(vt.calls[1][1], "S01700")
        self.assertIn("HTTP 503", out["it_note"])
        vt2 = FakeVT()
        await ItalyLive(vt2, Rail(FakeTransitous())).enrich_board({"id": "de-DELFI_de:05315:11201", "country": "DE"}, False,
                                                                  [{"time": "2026-11-28T08:30+01:00", "train": "ICE 1"}], {})
        self.assertEqual(vt2.calls, [])  # not Italian: nothing asked


class TripTest(unittest.IsolatedAsyncioTestCase):
    async def test_live_run(self):
        vt = FakeVT()
        italy = ItalyLive(vt, Rail(FakeTransitous()))
        legs = [{"agencyName": "Trenitalia", "from": {"tz": "Europe/Rome", "scheduledDeparture": "2026-11-28T07:30:00Z"}}]
        out = {"train": "FR 9613", "live": False}
        await italy.enrich_trip(legs, out)
        self.assertEqual(vt.calls[-1], ("run", "S01700", 9613, DAY))  # the run of the trip's own day
        live = out["live_italy"]
        self.assertEqual((live["delay_min"], live["status"], live["last_seen"]), (12, "12 minutes late", {"station": "MILANO ROGOREDO", "time": "08:51"}))
        self.assertEqual(live["stops"][0], {"station": "MILANO CENTRALE", "departs": "2026-11-28T08:30+01:00",
                                            "departed": "2026-11-28T08:42+01:00", "delay_min": 12, "platform": "8"})
        self.assertEqual((live["stops"][1]["arrives"], live["stops"][1]["departs"]), ("2026-11-28T10:00+01:00", "2026-11-28T10:03+01:00"))
        self.assertNotIn("delay_min", live["stops"][1])  # not reached yet
        self.assertTrue(out["live"])
        german = {"train": "ICE 1"}
        await italy.enrich_trip([{"agencyName": "DB Fernverkehr AG", "from": {"tz": "Europe/Berlin"}}], german)
        self.assertNotIn("live_italy", german)

    async def test_notices_and_dispatch(self):
        italy = ItalyLive(FakeVT(), Rail(FakeTransitous()))
        out = await italy.disruptions({})
        self.assertEqual(out["notices"], [{"title": "Linea Ventimiglia - Cuneo: circolazione sospesa", "highlighted": True},
                                          {"title": "INFOTRENI FRECCE"}])
        tool = disruptions_tool({"IT": italy.disruptions})
        self.assertEqual((await tool.run({}))["country"], "IT")


class ServiceErrorTest(unittest.IsolatedAsyncioTestCase):
    async def test_any_service_error_is_said_in_plain_words(self):
        async def broken(a):
            raise ITError("ViaggiaTreno had trouble (HTTP 502).")

        mcp = Mcp([Tool("x", "X", "x", broken, {})], instructions="", access=None)
        _, body = await mcp.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "x"}}, None)
        self.assertTrue(body["result"]["isError"])
        self.assertIn("HTTP 502", body["result"]["content"][0]["text"])

    async def test_switch(self):
        mcp, close = make_mcp(Config(viaggiatreno=True), None)
        self.assertIn("disruptions", mcp.tools)
        self.assertIn("ViaggiaTreno", mcp.instructions)
        await close()
        mcp, close = make_mcp(Config(), None)
        self.assertNotIn("ViaggiaTreno", mcp.instructions)
        await close()


if __name__ == "__main__":
    unittest.main()

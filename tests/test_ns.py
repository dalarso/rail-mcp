import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from rail_mcp.config import Config
from rail_mcp.ns import NS, NSError
from rail_mcp.ns_tools import NSTools
from rail_mcp.server import make_mcp
from rail_mcp.tools import Rail, ToolError

ASD = {"id": {"uicCode": "8400058", "code": "ASD"}, "names": {"long": "Amsterdam Centraal"}, "country": "NL"}
UT = {"id": {"uicCode": "8400621", "code": "UT"}, "names": {"long": "Utrecht Centraal"}, "country": "NL"}
BERLIN = {"id": {"uicCode": "8011160", "code": "BHF"}, "names": {"long": "Berlin Hbf"}, "country": "D"}


class FakeNS:
    def __init__(self):
        self.calls = []
        self.trips_answer = {"trips": []}
        self.price_answers = {}
        self.disruptions_answer = []

    async def stations(self, query, limit=5):
        self.calls.append(("stations", query))
        return {"amsterdam": [ASD], "utrecht": [UT, ASD], "berlin": [BERLIN]}.get(query.lower(), [])

    async def trips(self, params):
        self.calls.append(("trips", params))
        return self.trips_answer

    async def price(self, params):
        self.calls.append(("price", params))
        answer = self.price_answers.get((params["fromStation"], params["toStation"]))
        if answer is None:
            raise NSError("NS had trouble (HTTP 500). Try again in a moment.")
        return answer

    async def disruptions(self, params):
        self.calls.append(("disruptions", params))
        return self.disruptions_answer

    async def station_disruptions(self, code):
        self.calls.append(("station", code))
        return self.disruptions_answer


class FakeTransitous:
    pass


DISRUPTIONS = [
    {"type": "MAINTENANCE", "id": "m1", "title": "Amersfoort - Zwolle", "isActive": True, "impact": {"value": 2},
     "start": "2026-11-28T00:30:00+0100", "end": "2026-11-30T05:00:00+0100",
     "publicationSections": [{"section": {"stations": [{"name": "Amersfoort Centraal"}, {"name": "Zwolle"}]},
                              "consequence": {"description": "buses are running", "level": "NO_TRAINS"}}],
     "timespans": [{"start": "2026-11-28T00:30:00+0100", "end": "2026-11-30T05:00:00+0100", "period": "Saturday 00:30 until Monday 05:00.",
                    "situation": {"label": "Geen treinen"}, "cause": {"label": "werkzaamheden"},
                    "alternativeTransport": {"label": "Stopbussen tussen Amersfoort Centraal en Zwolle"},
                    "advices": ["Reis via Utrecht"]}]},
    {"type": "DISRUPTION", "id": "d1", "title": "Utrecht - Amsterdam", "isActive": True, "impact": {"value": 4},
     "expectedDuration": {"description": "tot ongeveer 15:00", "endTime": "2026-11-28T15:00:00+0100"},
     "summaryAdditionalTravelTime": {"label": "30 minuten extra reistijd"},
     "publicationSections": [{"section": {"stations": [{"name": "Utrecht Centraal"}, {"name": "Amsterdam Centraal"}]}}],
     "timespans": [{"start": "2026-11-28T11:02:00+0100", "situation": {"label": "Minder treinen"},
                    "cause": {"label": "een seinstoring"}, "advices": ["Houd rekening met 30 minuten extra reistijd"]}]},
    {"type": "CALAMITY", "id": "c1", "title": "Landelijke storing", "isActive": True,
     "description": "<p>Er rijden <b>geen</b> treinen.</p>", "url": "https://www.ns.nl/storing",
     "bodyItems": [{"type": "TEXT", "content": {"text": "<p>Replacement buses will run.</p>"}}]},
    {"type": "MAINTENANCE", "id": "m2", "title": "Later werk", "isActive": False},
]


class NSToolsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ns = FakeNS()
        self.tools = NSTools(self.ns, Rail(FakeTransitous()))

    async def test_fares(self):
        fares = [
            {"priceInCents": 1400, "product": "OVCHIPKAART_ENKELE_REIS", "travelClass": "FIRST_CLASS", "discountType": "NO_DISCOUNT"},
            {"priceInCents": 1000, "product": "OVCHIPKAART_ENKELE_REIS", "travelClass": "SECOND_CLASS", "discountType": "NO_DISCOUNT"},
            {"priceInCents": 600, "product": "OVCHIPKAART_ENKELE_REIS", "travelClass": "SECOND_CLASS", "discountType": "DISCOUNT_40_PERCENT"},
            {"priceInCents": 800, "product": "OVCHIPKAART_ENKELE_REIS", "travelClass": "SECOND_CLASS", "discountType": "DISCOUNT_20_PERCENT"},
            {"priceInCents": 2000, "product": "OVCHIPKAART_RETOUR", "travelClass": "SECOND_CLASS", "discountType": "NO_DISCOUNT"},
            {"priceInCents": 24200, "product": "TRAJECT_VRIJ_JAAR", "travelClass": "SECOND_CLASS", "discountType": "NO_DISCOUNT"},
        ]
        self.ns.trips_answer = {"trips": [
            {"optimal": False, "fares": fares, "productFare": {"priceInCents": 1260, "priceInCentsExcludingSupplement": 1000}},
            {"optimal": True, "fares": fares, "productFare": {"priceInCents": 1000, "priceInCentsExcludingSupplement": 1000},
             "fareOptions": {"isEticketBuyable": True, "isPossibleWithOvChipkaart": True, "isTotalPriceUnknown": False},
             "fareRoute": {"origin": {"name": "Amsterdam Centraal"}, "destination": {"name": "Utrecht Centraal"}}},
        ]}
        self.ns.price_answers[("ASD", "UT")] = {"payload": {"totalPriceInCents": 250, "travelProducts": ["RAILRUNNER"]}}
        out = await self.tools.fares({"origin": "Amsterdam", "destination": "Utrecht", "children": 2, "when": "2026-12-03T09:30"})
        trips = [c for c in self.ns.calls if c[0] == "trips"][0][1]
        self.assertEqual(trips, {"fromStation": "ASD", "toStation": "UT", "dateTime": "2026-12-03T08:30:00+00:00"})
        self.assertEqual(out["from"], {"station": "Amsterdam Centraal", "code": "ASD"})
        self.assertEqual(out["to"]["other_matches"], ["Amsterdam Centraal"])
        self.assertEqual(out["fare_route"], "Amsterdam Centraal – Utrecht Centraal")
        self.assertEqual(out["single"], [{"class": "second", "eur": 10.0}, {"class": "first", "eur": 14.0},
                                         {"class": "second", "discount": "20%", "eur": 8.0},
                                         {"class": "second", "discount": "40%", "eur": 6.0}])
        self.assertEqual(out["return"], [{"class": "second", "eur": 20.0}])
        self.assertNotIn("supplement_eur", out)  # the optimal trip has none
        self.assertIn("€10.00 to €12.60", out["notes"][1])
        self.assertNotIn("other", out)
        self.assertIn("season tickets", out["notes"][2])
        self.assertEqual(out["children"]["railrunner_eur_each_per_trip"], 2.5)
        self.assertEqual(out["pay_with"], {"e_ticket": True, "ov_chipkaart_or_bank_card": True})

    async def test_railrunner_falls_back_to_a_reference_route(self):
        self.ns.trips_answer = {"trips": [{"fares": [{"priceInCents": 3330, "product": "OVCHIPKAART_ENKELE_REIS",
                                                       "travelClass": "SECOND_CLASS", "discountType": "NO_DISCOUNT"}]}]}
        self.ns.price_answers[("ASD", "UT")] = {"payload": {"totalPriceInCents": 250}}
        out = await self.tools.fares({"origin": "Utrecht", "destination": "Amsterdam", "children": 1})
        self.assertEqual(out["children"]["railrunner_eur_each_per_trip"], 2.5)
        self.assertEqual([c[1]["fromStation"] for c in self.ns.calls if c[0] == "price"], ["UT", "ASD"])

    async def test_fares_refusals(self):
        with self.assertRaises(ToolError):
            await self.tools.fares({"origin": "Amsterdam", "destination": "Berlin"})
        with self.assertRaises(ToolError):
            await self.tools.fares({"origin": "Amsterdam", "destination": "Nowhere"})
        with self.assertRaises(ToolError):  # no priced trip
            await self.tools.fares({"origin": "Amsterdam", "destination": "Utrecht"})

    async def test_disruptions(self):
        self.ns.disruptions_answer = DISRUPTIONS
        out = await self.tools.disruptions({})
        self.assertEqual(self.ns.calls[-1], ("disruptions", {"isActive": True}))
        kinds = [d["kind"] for d in out["disruptions"]]
        self.assertEqual(kinds, ["major disruption", "disruption", "engineering works"])  # the inactive one left out
        calamity, signal, works = out["disruptions"]
        self.assertEqual(calamity["details"], "Er rijden geen treinen. Replacement buses will run.")
        self.assertEqual(calamity["url"], "https://www.ns.nl/storing")
        self.assertEqual(signal["routes"], ["Utrecht Centraal – Amsterdam Centraal"])
        self.assertEqual(signal["extra_travel_time"], "30 minuten extra reistijd")
        self.assertEqual(signal["expected_end"], "2026-11-28T15:00+01:00")
        self.assertEqual(signal["cause"], "een seinstoring")
        self.assertEqual(works["alternative_transport"], ["Stopbussen tussen Amersfoort Centraal en Zwolle"])
        self.assertEqual(works["advice"], ["Reis via Utrecht"])
        self.assertEqual(works["from"], "2026-11-28T00:30+01:00")
        self.assertEqual(works["effect"], ["no trains: buses are running"])
        self.assertEqual(works["period"], "Saturday 00:30 until Monday 05:00.")
        self.assertIn("NS", out["attribution"])

    async def test_disruptions_by_station_and_planned(self):
        self.ns.disruptions_answer = DISRUPTIONS
        out = await self.tools.disruptions({"station": "Utrecht"})
        self.assertEqual(self.ns.calls[-1], ("station", "UT"))
        self.assertEqual(out["station"], {"station": "Utrecht Centraal", "code": "UT"})
        out = await self.tools.disruptions({"include_planned": True})
        self.assertEqual(self.ns.calls[-1], ("disruptions", {}))
        self.assertEqual(len(out["disruptions"]), 4)
        with self.assertRaises(ToolError):
            await self.tools.disruptions({"country": "DE"})


async def stations_handler(request: web.Request) -> web.Response:
    if request.headers.get("Ocp-Apim-Subscription-Key") != "abc123":
        return web.json_response({"statusCode": 401, "message": "Access denied due to invalid subscription key."}, status=401)
    seen = {k: request.headers.get(k, "") for k in ("User-Agent", "Origin", "Sec-Ch-Ua", "Sec-Fetch-Site")}
    return web.json_response({"payload": [ASD], "seen": seen, "query": dict(request.query)})


class NSClientTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = web.Application()
        app.router.add_get("/nsapp-stations/v3", stations_handler)
        self.server = TestServer(app)
        await self.server.start_server()

    async def asyncTearDown(self):
        await self.server.close()

    async def test_key_and_desktop_headers(self):
        ns = NS("abc123", base=str(self.server.make_url("")))
        try:
            data = await ns.get("/nsapp-stations/v3", {"q": "Amsterdam", "includeNonPlannableStations": False})
            self.assertIn("Chrome/158", data["seen"]["User-Agent"])
            self.assertEqual(data["seen"]["Origin"], "https://apiportal.ns.nl")
            self.assertEqual(data["seen"]["Sec-Fetch-Site"], "same-site")
            self.assertEqual(data["query"]["includeNonPlannableStations"], "false")
            self.assertEqual(await ns.stations("Amsterdam"), [ASD])
        finally:
            await ns.close()

    async def test_bad_key(self):
        ns = NS("wrong", base=str(self.server.make_url("")))
        try:
            with self.assertRaises(NSError) as e:
                await ns.get("/nsapp-stations/v3")
            self.assertIn("refused the API key", str(e.exception))
        finally:
            await ns.close()


class WiringTest(unittest.IsolatedAsyncioTestCase):
    async def test_ns_tools_only_with_a_key(self):
        mcp, close = make_mcp(Config(sncf_fares=False), None)
        self.assertNotIn("fares", mcp.tools)
        self.assertIn("no fares", mcp.instructions)
        await close()
        mcp, close = make_mcp(Config(ns_api_key="abc123"), None)
        self.assertIn("fares", mcp.tools)
        self.assertIn("disruptions", mcp.tools)
        self.assertIn("NS prices within the Netherlands", mcp.instructions)
        await close()


if __name__ == "__main__":
    unittest.main()

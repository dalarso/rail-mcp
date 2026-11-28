import unittest
import xml.etree.ElementTree as ET

from rail_mcp.ch import CHError, fare_request, location_request, parse, q
from rail_mcp.ch_tools import SwissFares, prices, trip_summary
from rail_mcp.config import Config
from rail_mcp.extras import fares_tool
from rail_mcp.server import make_mcp
from rail_mcp.tools import Rail, ToolError

NS = 'xmlns="http://www.vdv.de/ojp" xmlns:siri="http://www.siri.org.uk/siri"'

TRIPS = f"""<OJP {NS} version="2.0"><OJPResponse><siri:ServiceDelivery><OJPTripDelivery>
<TripResponseContext><Places>
  <Place><StopPoint><siri:StopPointRef>ch:1:sloid:3000:31:31</siri:StopPointRef><ParentRef>ch:1:sloid:3000</ParentRef></StopPoint></Place>
  <Place><StopPoint><siri:StopPointRef>ch:1:sloid:7000:4:7</siri:StopPointRef><ParentRef>ch:1:sloid:7000</ParentRef></StopPoint></Place>
</Places></TripResponseContext>
<TripResult><Trip><Id>T1</Id><StartTime>2026-12-03T08:02:00Z</StartTime><EndTime>2026-12-03T08:58:00Z</EndTime><Transfers>0</Transfers>
  <Leg><Id>1</Id><TimedLeg>
    <LegBoard><siri:StopPointRef>ch:1:sloid:3000:31:31</siri:StopPointRef><StopPointName><Text>Zürich HB</Text></StopPointName>
      <ServiceDeparture><TimetabledTime>2026-12-03T08:02:00Z</TimetabledTime></ServiceDeparture></LegBoard>
    <LegAlight><siri:StopPointRef>ch:1:sloid:7000:4:7</siri:StopPointRef><StopPointName><Text>Bern</Text></StopPointName>
      <ServiceArrival><TimetabledTime>2026-12-03T08:58:00Z</TimetabledTime></ServiceArrival></LegAlight>
    <Service><PublishedServiceName><Text>IC8</Text></PublishedServiceName><TrainNumber>812</TrainNumber></Service>
  </TimedLeg></Leg>
</Trip></TripResult>
<TripResult><Trip><Id>T2</Id><StartTime>2026-12-03T08:06:00Z</StartTime><EndTime>2026-12-03T09:24:00Z</EndTime><Transfers>0</Transfers>
  <Leg><Id>1</Id><TimedLeg><Service><PublishedServiceName><Text>IR16</Text></PublishedServiceName></Service></TimedLeg></Leg>
</Trip></TripResult>
</OJPTripDelivery></siri:ServiceDelivery></OJPResponse></OJP>"""


def fare_answer(*products):
    results = "".join(
        f"<TripFareResult><FromLegIdRef>{a}</FromLegIdRef><ToLegIdRef>{b}</ToLegIdRef><FareProduct>"
        f"<FareProductId>{pid}</FareProductId><FareProductName>{name}</FareProductName><FareAuthorityText>Alliance SwissPass</FareAuthorityText>"
        f"<Price>{price}</Price><Currency>CHF</Currency><FareClass>{cls}</FareClass>{'<RequiredCard>HTA</RequiredCard>' if hta else ''}"
        "</FareProduct></TripFareResult>"
        for (a, b, pid, name, price, cls, hta) in products
    )
    return ET.fromstring(f"<OJP {NS}><OJPResponse><siri:ServiceDelivery><OJPFareDelivery><FareResult>{results}"
                         "</FareResult></OJPFareDelivery></siri:ServiceDelivery></OJPResponse></OJP>")


class XmlTest(unittest.TestCase):
    def test_requests(self):
        lir = location_request("Zürich <HB>")
        self.assertIn("<Name>Zürich &lt;HB&gt;</Name>", lir)  # escaped
        self.assertNotIn("{stamp}", lir)
        root = ET.fromstring(TRIPS)
        trip = next(root.iter(q("Trip")))
        req = ET.fromstring(fare_request(root, trip, True))
        refs = [e.text for e in req.iter(q("siri:StopPointRef"))]
        self.assertEqual(refs, ["ch:1:sloid:3000", "ch:1:sloid:7000"])  # commercial stops, as NOVA needs
        self.assertEqual([e.text for e in req.iter(q("EntitlementProductRef"))], ["HTA"])
        self.assertEqual(next(root.iter(q("Trip"))).find(f".//{q('siri:StopPointRef')}").text, "ch:1:sloid:3000:31:31")  # untouched
        full = ET.fromstring(fare_request(root, trip, False))
        self.assertIsNotNone(full.find(f".//{q('EntitlementProducts')}"))  # empty, or the service fails
        self.assertEqual(list(full.find(f".//{q('EntitlementProducts')}")), [])

    def test_parse_refuses_doctypes(self):
        with self.assertRaises(CHError):
            parse(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>')

    def test_trip_summary(self):
        trip = next(ET.fromstring(TRIPS).iter(q("Trip")))
        s = trip_summary(trip)
        self.assertEqual((s["departs"], s["arrives"], s["duration"], s["changes"]), ("2026-12-03T09:02+01:00", "2026-12-03T09:58+01:00", "56 min", 0))
        self.assertEqual(s["legs"][0]["train"], "IC8")  # the line: TrainNumber is often internal

    def test_prices(self):
        p = prices(fare_answer(("1", "1", "125", "Streckenbillett", "53.00", "secondClass", False),
                               ("1", "1", "125", "Streckenbillett", "91.00", "firstClass", False)))
        self.assertEqual(p[0], {"class": "second", "chf": 53.0, "ticket": "point-to-point ticket (Streckenbillett)", "issuer": "Alliance SwissPass"})
        self.assertEqual(p[1]["chf"], 91.0)
        saver = prices(fare_answer(("1", "1", "84004", "Sparbillett", "8.20", "secondClass", True)))
        self.assertTrue(saver[0]["saver"])
        self.assertEqual(saver[0]["needs"], "Half-fare travelcard")
        two = prices(fare_answer(("1", "1", "125", "Streckenbillett", "20.00", "secondClass", False),
                                 ("3", "3", "10972", "Libero Einzelbillett", "4.60", "secondClass", False),
                                 ("1", "3", "2361", "Tageskarte", "30.00", "secondClass", False)))  # a day pass: left out
        self.assertEqual(two[0]["chf"], 24.6)
        self.assertEqual([t["ticket"] for t in two[0]["tickets"]], ["point-to-point ticket (Streckenbillett)", "Libero Einzelbillett"])


class FakeOTD:
    def __init__(self, fail_second=False):
        self.calls, self.fail_second = [], fail_second

    async def stations(self, name):
        self.calls.append(("stations", name))
        table = {"zürich hb": [{"ref": "ch:1:sloid:91367", "name": "Zürich, Sihlpost/HB", "rail": False},
                               {"ref": "ch:1:sloid:3000", "name": "Zürich HB", "rail": True}],
                 "bern": [{"ref": "ch:1:sloid:7000", "name": "Bern", "rail": True}]}
        return table.get(name.lower(), [])

    async def trips(self, origin, destination, depart, n):
        self.calls.append(("trips", origin, destination, depart, n))
        return ET.fromstring(TRIPS)

    async def fare(self, delivery, trip, half):
        tid = trip.find(q("Id")).text
        self.calls.append(("fare", tid, half))
        if tid == "T2" and self.fail_second:
            raise CHError("SBB's fare service (a beta) had trouble (HTTP 500). Try again later.")
        price = "26.50" if half else "53.00"
        return fare_answer(("1", "1", "125", "Streckenbillett", price, "secondClass", half))


class FakeTransitous:
    STOPS = {"zürich hb": {"type": "STOP", "id": "ch-x_3000", "name": "Zürich HB", "country": "CH"},
             "bern": {"type": "STOP", "id": "ch-x_7000", "name": "Bern", "country": "CH"},
             "amsterdam centraal": {"type": "STOP", "id": "nl-x_1", "name": "Amsterdam Centraal", "country": "NL"}}

    async def geocode(self, text, **kw):
        return [self.STOPS[text.lower()]] if text.lower() in self.STOPS else []


class SwissFaresTest(unittest.IsolatedAsyncioTestCase):
    async def test_prices_the_next_trains(self):
        otd = FakeOTD(fail_second=True)
        out = await SwissFares(otd, Rail(FakeTransitous())).fares(
            {"origin": "Zürich HB", "destination": "Bern", "when": "2099-12-03T09:00", "half_fare": True})
        trips = [c for c in otd.calls if c[0] == "trips"][0]
        self.assertEqual(trips[1:], ("ch:1:sloid:3000", "ch:1:sloid:7000", "2099-12-03T08:00:00Z", 3))  # the rail station, not the tram stop
        first, second = out["trains"]
        self.assertEqual(first["prices"][0]["chf"], 26.5)
        self.assertIn("HTTP 500", second["note"])  # one train's failure doesn't sink the answer
        self.assertTrue(out["half_fare"])
        self.assertEqual(out["currency"], "CHF")
        self.assertIn("test system", out["notes"][0])

    async def test_refusals(self):
        tools = SwissFares(FakeOTD(), Rail(FakeTransitous()))
        with self.assertRaises(ToolError):
            await tools.fares({"origin": "Zürich HB", "destination": "Bern", "when": "2001-01-01T09:00"})
        with self.assertRaises(ToolError):
            await tools.fares({"origin": "Nowhere", "destination": "Bern"})


class FaresDispatchTest(unittest.IsolatedAsyncioTestCase):
    async def test_country_from_the_stations(self):
        seen = []

        async def nl(a):
            seen.append(("NL", a))
            return {"ok": "nl"}

        async def ch(a):
            seen.append(("CH", a))
            return {"ok": "ch"}

        tool = fares_tool({"NL": nl, "CH": ch}, Rail(FakeTransitous()))
        self.assertEqual(await tool.run({"origin": "Zürich HB", "destination": "Bern", "half_fare": True}), {"ok": "ch"})
        self.assertEqual(seen[-1], ("CH", {"origin": "Zürich HB", "destination": "Bern", "half_fare": True}))
        with self.assertRaises(ToolError) as e:
            await tool.run({"origin": "Amsterdam Centraal", "destination": "Bern"})
        self.assertIn("within one country", str(e.exception))
        with self.assertRaises(ToolError):
            await tool.run({"origin": "Amsterdam Centraal", "destination": "Amsterdam Centraal", "half_fare": True})
        self.assertEqual(await tool.run({"origin": "a", "destination": "b", "country": "nl"}), {"ok": "nl"})

    async def test_wiring(self):
        mcp, close = make_mcp(Config(otd_ojp_token="a", otd_ojpfare_token="b"), None)
        self.assertIn("fares", mcp.tools)
        self.assertIn("half_fare", mcp.tools["fares"].properties)
        self.assertNotIn("children", mcp.tools["fares"].properties)
        self.assertIn("SBB prices within Switzerland", mcp.instructions)
        await close()


if __name__ == "__main__":
    unittest.main()

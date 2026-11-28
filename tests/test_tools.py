import unittest

from rail_mcp.tools import ATTRIBUTION, Rail, ToolError, board, plain, same_place, train_name, when_param
from rail_mcp.transitous import Transitous, TransitousError

BERLIN = {"type": "STOP", "id": "de-DELFI_de:11000:900003201", "name": "Berlin Hbf", "tz": "Europe/Berlin", "lat": 52.525, "lon": 13.369,
          "country": "DE", "areas": [{"name": "Berlin", "adminLevel": 4, "matched": True, "default": True}], "modes": ["HIGHSPEED_RAIL", "SUBURBAN"]}
AMS = {"type": "STOP", "id": "nl-OpenOV_stoparea:1", "name": "Amsterdam Centraal", "tz": "Europe/Amsterdam", "lat": 52.379, "lon": 4.900}


def place(name, dep=None, sdep=None, arr=None, sarr=None, track=None, strack=None, **more):
    p = {"name": name, "tz": "Europe/Berlin", "lat": 0, "lon": 0}
    for k, v in (("departure", dep), ("scheduledDeparture", sdep), ("arrival", arr), ("scheduledArrival", sarr),
                 ("track", track), ("scheduledTrack", strack)):
        if v:
            p[k] = v
    return {**p, **more}


def train(name, number, frm, to, start, end, **more):
    return {"mode": "HIGHSPEED_RAIL", "displayName": name, "tripShortName": number, "agencyName": "DB Fernverkehr AG",
            "agencyUrl": "https://www.bahn.de", "headsign": to["name"], "from": frm, "to": to, "startTime": start, "endTime": end,
            "duration": 3600, "realTime": True, "tripId": f"trip-{number}", **more}


def walk(a, b, minutes):
    return {"mode": "WALK", "from": {"name": a}, "to": {"name": b}, "duration": minutes * 60, "realTime": False}


class FakeTransitous:
    def __init__(self):
        self.calls = []
        self.plan_answer = {"itineraries": []}
        self.board_answer = {"stopTimes": [], "place": {"name": "Berlin Hbf"}}
        self.trip_answer = {"legs": []}

    async def geocode(self, text, **kw):
        self.calls.append(("geocode", text, kw))
        return {"berlin hbf": [BERLIN], "amsterdam": [AMS, BERLIN]}.get(text.lower(), [])

    async def plan(self, params):
        self.calls.append(("plan", params))
        return self.plan_answer

    async def stoptimes(self, params):
        self.calls.append(("stoptimes", params))
        return self.board_answer

    async def trip(self, trip_id, language):
        self.calls.append(("trip", trip_id))
        return self.trip_answer


class PiecesTest(unittest.TestCase):
    def test_train_names(self):
        self.assertEqual(train_name({"displayName": "ICE 146", "tripShortName": "ICE 146"}), "ICE 146")
        self.assertEqual(train_name({"displayName": "RE50", "tripShortName": "004504"}), "RE50 4504")
        self.assertEqual(train_name({"displayName": "RE13", "tripShortName": "RE_13 - 2355"}), "RE13 2355")
        self.assertEqual(train_name({"displayName": "RE5", "tripShortName": "5"}), "RE5")
        self.assertEqual(train_name({"displayName": "14", "tripShortName": "RATP"}), "14")
        self.assertEqual(train_name({"routeShortName": "", "category": {"shortName": "IC"}, "tripShortName": "2025"}), "IC 2025")

    def test_plain_and_places(self):
        self.assertEqual(plain("<p>P&#233;riode : en semaine<br>Dates : 07/12</p>"), "Période : en semaine Dates : 07/12")
        self.assertTrue(same_place("Zürich HB", "ZUERICH HB"))
        self.assertTrue(same_place("Chiasso", "CHIASSO"))
        self.assertFalse(same_place("Basel SBB", "Basel Bad Bf"))

    def test_when(self):
        self.assertIsNone(when_param("", None))
        self.assertIsNone(when_param("now", None))
        self.assertEqual(when_param("2026-12-03T09:30", "Europe/Berlin"), "2026-12-03T08:30:00Z")
        self.assertEqual(when_param("2026-07-03 09:30", "Europe/Berlin"), "2026-07-03T07:30:00Z")
        self.assertEqual(when_param("2026-12-03T09:30+00:00", "Europe/Berlin"), "2026-12-03T09:30:00Z")
        self.assertEqual(when_param("2026-12-03T09:30", "Europe/Lisbon"), "2026-12-03T09:30:00Z")
        self.assertRegex(when_param("09:30", "Europe/Berlin"), r"T0[78]:30:00Z$")
        with self.assertRaises(ToolError):
            when_param("next tuesday", None)
        with self.assertRaises(ToolError):
            when_param("25:99", None)

    def test_board_merges_two_feeds_copies(self):
        rows = [
            {"time": "2026-11-28T07:34+01:00", "train": "ICE 220", "to": "Amsterdam Centraal", "operator": "NS International", "live": False},
            {"time": "2026-11-28T07:30+01:00", "train": "RE 1", "to": "Magdeburg", "live": True},
            {"time": "2026-11-28T07:34+01:00", "train": "ICE 220", "to": "Amsterdam Centraal", "operator": "DB", "live": True, "platform": "13"},
        ]
        out = board(rows, "to")
        self.assertEqual([r["train"] for r in out], ["RE 1", "ICE 220"])
        self.assertEqual(out[1]["operator"], "DB")
        self.assertNotIn("to_also_given_as", out[1])

    def test_board_merges_one_numbered_train_with_two_ends(self):
        rows = [
            {"time": "2026-11-28T08:18+01:00", "train": "ICE 143", "to": "Hengelo", "operator": "NS", "live": True, "platform": "11"},
            {"time": "2026-11-28T08:21+01:00", "scheduled": "2026-11-28T08:18+01:00", "train": "ICE 143", "to": "Hannover Hbf",
             "operator": "DB", "live": True, "platform": "11", "delay_min": 3},
            {"time": "2026-11-28T08:18+01:00", "train": "S1", "to": "Wiesbaden", "live": True},
            {"time": "2026-11-28T08:18+01:00", "train": "S1", "to": "Rödermark", "live": True},
        ]
        out = board(rows + [{"time": "2026-11-28T08:30+01:00", "train": "ICE 143", "to": "Hannover Hbf", "live": False}], "to")
        ice = [r for r in out if r["train"] == "ICE 143"]  # the third copy, 12 minutes off, is the same train too
        self.assertEqual(len(ice), 1)  # one numbered train at one planned time, whatever each feed says
        self.assertEqual((ice[0]["to"], ice[0]["to_also_given_as"]), ("Hannover Hbf", ["Hengelo"]))
        self.assertEqual(len([r for r in out if r["train"] == "S1"]), 2)  # a line name with two ends: two trains


class RailTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.t = FakeTransitous()
        self.rail = Rail(self.t)

    async def test_plan_journey(self):
        ham = place("Hamburg Hbf", arr="2026-12-03T10:05:00Z", sarr="2026-12-03T10:00:00Z", dep="2026-12-03T10:30:00Z",
                    sdep="2026-12-03T10:30:00Z", track="7", strack="5")
        self.t.plan_answer = {
            "itineraries": [
                {
                    "startTime": "2026-12-03T07:52:00Z", "endTime": "2026-12-03T13:00:00Z", "duration": 18480, "transfers": 1,
                    "legs": [
                        walk("Berlin Hbf", "BERLIN HBF", 8),
                        train("ICE 18", "18", place("BERLIN HBF", dep="2026-12-03T08:00:00Z", sdep="2026-12-03T08:00:00Z", track="6"),
                              ham, "2026-12-03T08:00:00Z", "2026-12-03T10:05:00Z",
                              alerts=[{"headerText": "Bauarbeiten", "descriptionText": "<b>Umleitung</b> &amp; Halt entfällt"}]),
                        walk("Hamburg Hbf", "HAMBURG HBF", 3),
                        train("ICE 18", "18", place("HAMBURG HBF", dep="2026-12-03T10:30:00Z", sdep="2026-12-03T10:30:00Z"),
                              place("Amsterdam Centraal", arr="2026-12-03T13:00:00Z", sarr="2026-12-03T13:00:00Z", tz="Europe/Amsterdam"),
                              "2026-12-03T10:30:00Z", "2026-12-03T13:00:00Z", agencyName="NS International", agencyUrl=None, realTime=False,
                              reservation="COMPULSORY", bikesAllowed=False),
                    ],
                }
            ],
            "nextPageCursor": "LATER|1",
        }
        out = await self.rail.plan_journey({"origin": "Berlin Hbf", "destination": "Amsterdam", "when": "2026-12-03T09:00"})
        plan = [c for c in self.t.calls if c[0] == "plan"][0][1]
        self.assertEqual(plan["fromPlace"], BERLIN["id"])
        self.assertEqual(plan["toPlace"], AMS["id"])
        self.assertEqual(plan["time"], "2026-12-03T08:00:00Z")
        self.assertEqual(plan["transitModes"], ["RAIL"])
        self.assertEqual(out["to"]["other_matches"], ["Berlin Hbf"])
        j = out["journeys"][0]
        self.assertEqual(j["departs"], "2026-12-03T09:00+01:00")  # the walk inside Berlin Hbf is dropped
        self.assertEqual(j["duration"], "5 h 00 min")
        first, change, second = j["legs"]
        self.assertEqual(first["train"], "ICE 18")
        self.assertEqual(first["arrives"], {"station": "Hamburg Hbf", "time": "2026-12-03T11:05+01:00", "delay_min": 5,
                                            "scheduled": "2026-12-03T11:00+01:00", "platform": "7", "platform_was": "5"})
        self.assertEqual(first["alerts"], [{"title": "Bauarbeiten", "details": "Umleitung & Halt entfällt"}])
        self.assertEqual(change, {"change_at": "Hamburg Hbf", "walk_min": 3})
        self.assertTrue(second["same_train_as_previous_leg"])
        self.assertEqual(second["reservation"], "required")
        self.assertNotIn("bikes", second)
        self.assertNotIn("delay_min", second["departs"])  # no live data: no delay claimed
        self.assertIn("same train", j["note"])
        self.assertEqual(j["operators"], [{"name": "DB Fernverkehr AG", "url": "https://www.bahn.de"}, {"name": "NS International"}])
        self.assertEqual(out["later"], "LATER|1")
        self.assertEqual(out["attribution"], ATTRIBUTION)

    async def test_station_inputs(self):
        await self.rail.plan_journey({"origin": "52.52,13.37", "destination": "de-DELFI_de:11000:900003201"})
        plan = self.t.calls[-1][1]
        self.assertEqual(plan["fromPlace"], "52.52,13.37")
        self.assertEqual(plan["toPlace"], "de-DELFI_de:11000:900003201")
        self.assertFalse(any(c[0] == "geocode" for c in self.t.calls))
        with self.assertRaises(ToolError):
            await self.rail.plan_journey({"origin": "Nowhere Junction", "destination": "Berlin Hbf"})
        with self.assertRaises(ToolError):
            await self.rail.plan_journey({"origin": "", "destination": "Berlin Hbf"})

    async def test_departures(self):
        alert = {"headerText": "Aufzug defekt", "descriptionText": "Gleis 7"}
        self.t.board_answer = {
            "place": {"name": "Berlin Hbf"},
            "stopTimes": [
                {"place": place("Berlin Hbf", dep="2026-11-28T07:10:00Z", sdep="2026-11-28T07:00:00Z", track="7", alerts=[alert]),
                 "realTime": True, "displayName": "ICE 1", "tripShortName": "1", "mode": "HIGHSPEED_RAIL", "headsign": "München Hbf",
                 "agencyName": "DB", "tripId": "t1"},
                {"place": place("Berlin Hbf", dep="2026-11-28T07:05:00Z", sdep="2026-11-28T07:05:00Z", track="2", alerts=[alert]),
                 "realTime": True, "displayName": "RE 1", "mode": "REGIONAL_RAIL", "headsign": "Magdeburg", "agencyName": "ODEG",
                 "tripId": "t2", "cancelled": True},
            ],
        }
        out = await self.rail.departures({"station": "Berlin Hbf", "long_distance": False})
        params = self.t.calls[-1][1]
        self.assertEqual(params["stopId"], BERLIN["id"])
        self.assertEqual(params["radius"], 150)
        self.assertNotIn("SUBWAY", params["mode"])
        rows = out["departures"]
        self.assertEqual([r["train"] for r in rows], ["RE 1", "ICE 1"])  # time order
        self.assertTrue(rows[0]["cancelled"])
        self.assertEqual(rows[1]["delay_min"], 10)
        # the alert in full on the first train that has it, by title after that
        self.assertEqual(rows[0]["alerts"], [{"title": "Aufzug defekt", "details": "Gleis 7"}])
        self.assertEqual(rows[1]["see_alerts"], ["Aufzug defekt"])

    async def test_departures_never_leave_early(self):
        self.t.board_answer = {"place": {"name": "Berlin Hbf"}, "stopTimes": [
            {"place": place("Berlin Hbf", dep="2026-11-28T07:20:00Z", sdep="2026-11-28T07:30:00Z"), "realTime": True,
             "displayName": "FR 9414", "mode": "HIGHSPEED_RAIL", "headsign": "Napoli", "tripId": "t9"}]}
        rows = (await self.rail.departures({"station": "Berlin Hbf"}))["departures"]
        self.assertEqual((rows[0]["time"], rows[0]["delay_min"]), ("2026-11-28T08:30+01:00", 0))
        self.assertNotIn("scheduled", rows[0])

    async def test_train_details(self):
        self.t.trip_answer = {"legs": [train("ICE 220", "220",
                                             place("Frankfurt Hbf", dep="2026-11-28T06:36:00Z", sdep="2026-11-28T06:34:00Z", track="13"),
                                             place("Amsterdam Centraal", arr="2026-11-28T10:29:00Z", sarr="2026-11-28T10:29:00Z", track="5a"),
                                             "2026-11-28T06:36:00Z", "2026-11-28T10:29:00Z",
                                             intermediateStops=[place("Köln Hbf", arr="2026-11-28T07:45:00Z", sarr="2026-11-28T07:43:00Z",
                                                                      dep="2026-11-28T07:49:00Z", sdep="2026-11-28T07:49:00Z", cancelled=True)])]}
        out = await self.rail.train_details({"trip_id": "trip-220"})
        self.assertEqual(out["train"], "ICE 220")
        self.assertEqual([s["station"] for s in out["stops"]], ["Frankfurt Hbf", "Köln Hbf", "Amsterdam Centraal"])
        self.assertEqual(out["stops"][0]["delay_min"], 2)
        self.assertEqual(out["stops"][1]["delay_min"], 0)  # the departure's delay where there is one
        self.assertTrue(out["stops"][1]["cancelled"])
        with self.assertRaises(ToolError):
            await self.rail.train_details({"trip_id": ""})


class BudgetTest(unittest.IsolatedAsyncioTestCase):
    async def test_daily_plan_budget(self):
        t = Transitous("https://example.invalid", "https://example.com", 2, clock=lambda: 0.0)
        self.assertEqual(t.user_agent.split(" ")[1], "(+https://example.com)")
        t.plans.allow()
        t.plans.allow()
        with self.assertRaises(TransitousError) as e:
            await t.plan({})
        self.assertIn("journey searches", str(e.exception))
        await t.close()


if __name__ == "__main__":
    unittest.main()

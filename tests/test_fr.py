import os
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestServer

from rail_mcp import config, fr_tools
from rail_mcp.config import Config
from rail_mcp.extras import fares_tool
from rail_mcp.fr import INTERCITES, SNCF, TGV, FRError
from rail_mcp.fr_tools import KEEP_S, RETRY_S, FareTables, FrenchFares, norm
from rail_mcp.net import ServiceError
from rail_mcp.server import make_mcp
from rail_mcp.tools import Rail, ToolError

TGV_CSV = """transporteur;gare_origine;gare_origine_code_uic;gare_destination;gare_destination_code_uic;classe;profil_tarifaire;prix_minimum;prix_maximum
TGV INOUI;LYON PART DIEU;87723197;PARIS GARE DE LYON;87686006;2;Tarif Normal;25.5;115.0
TGV INOUI;LYON PART DIEU;87723197;PARIS GARE DE LYON;87686006;1;Tarif Normal;29.5;178.0
TGV INOUI;LYON PART DIEU;87723197;PARIS GARE DE LYON;87686006;2;Tarif Elève - Etudiant - Apprenti;20.0;20.0
TGV INOUI;LYON PART DIEU;87723197;PARIS GARE DE LYON;87686006;2;Tarif Avantage;17.5;80.0
OUIGO;PARIS GARE DE LYON;87686006;LYON PART DIEU;87723197;2;Tarif Normal;16.0;99.0
OUIGO;LYON PART DIEU;87723197;PARIS GARE DE LYON;87686006;2;Tarif Normal;16.0;99.0
TGV INOUI;LILLE EUROPE;87223263;PARIS NORD;87271007;2;Tarif Normal;15.0;71.0
TGV INOUI;LILLE FLANDRES;87286005;PARIS NORD;87271007;2;Tarif Normal;15.0;71.0
TGV INOUI;LILLE EUROPE;87223263;PARIS GARE DE LYON;87686006;2;Tarif Normal;15.0;71.0
TGV INOUI;MARSEILLE ST CHARLES;87751008;PARIS GARE DE LYON;87686006;2;Tarif Normal;25.5;138.0
OUIGO;AEROPORT CDG2 TGV ROISSY;87271494;MARNE LA VALLEE CHESSY;87111849;2;Tarif Normal;10.0;19.0
TGV INOUI;PARIS EST;87113001;STRASBOURG;87212027;2;Tarif Normal;25.5;125.0
TGV INOUI;NOWHERE JUNCTION;;PARIS EST;87113001;2;Tarif Normal;10;20
TGV INOUI;NANCY;87141002;PARIS EST;87113001;2;Tarif Normal;n/a;20
"""

IC_CSV = """transporteur;origine;origine_uic8;destination;destination_uic8;classe;profil_tarifaire;type_place;prix_min;prix_max
Intercités de nuit à\xa0réservation obligatoire;PARIS AUSTERLITZ;87547000;BRIANCON;87763029;2;Tarif Normal;couchette;29.0;160.0
Intercités de nuit à réservation obligatoire;PARIS AUSTERLITZ;87547000;BRIANCON;87763029;2;Tarif Normal;assise;19.0;122.0
Intercités de jour sans réservation obligatoire;PARIS AUSTERLITZ;87547000;LIMOGES BENEDICTINS;87592006;2;Tarif Normal;assise;12,5;45
"""

PD, GDL, NORD, EST, AUST = "87723197", "87686006", "87271007", "87113001", "87547000"
LILLE_E, LILLE_F, CDG, MLV = "87223263", "87286005", "87271494", "87111849"


class FakeSNCF:
    def __init__(self):
        self.calls, self.fail = [], False

    async def table(self, dataset):
        self.calls.append(("table", dataset))
        if self.fail:
            raise FRError("SNCF's open-data portal had trouble (HTTP 503).")
        return TGV_CSV if dataset == TGV else IC_CSV

    async def updated(self, dataset):
        return "2026-03-17" if dataset == TGV else "2025-12-26"


class FakeTransitous:
    STOPS = {
        "disneyland": {"type": "STOP", "id": "fr-x_1", "name": "Marne-la-Vallée Chessy", "country": "FR"},
        "paris gare de lyon": {"type": "STOP", "id": "fr-x_2", "name": "Paris Gare de Lyon", "country": "FR"},
        "lyon part-dieu": {"type": "STOP", "id": "fr-x_3", "name": "Lyon Part-Dieu", "country": "FR"},
        "bruxelles-midi": {"type": "STOP", "id": "be-x_1", "name": "Bruxelles-Midi", "country": "BE"},
        "disneyland paris": {"type": "STOP", "id": "hk-x_1", "name": "Disneyland Resort", "country": "CN"},
    }

    async def geocode(self, text, **kw):
        return [self.STOPS[text.lower()]] if text.lower() in self.STOPS else []


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class PiecesTest(unittest.TestCase):
    def test_names(self):
        self.assertEqual(norm("Saint-Pierre-des-Corps"), "st pierre des corps")
        self.assertEqual(norm("Aéroport Charles-de-Gaulle 2 TGV"), "aeroport cdg 2 tgv")
        self.assertEqual(norm("LYON-SAINT EXUPERY TGV"), "lyon st exupery tgv")
        self.assertEqual(norm(None), "")


class TablesTest(unittest.TestCase):
    def setUp(self):
        self.t = FareTables(TGV_CSV, IC_CSV)

    def names(self, query):
        return [self.t.names[c] for c in self.t.stations(query)]

    def test_rows_kept_and_skipped(self):
        self.assertEqual(self.t.count, 10)  # the row without a code and the one without a price are left out
        self.assertNotIn("87141002", self.t.names)
        self.assertEqual(self.t.names[AUST], "PARIS AUSTERLITZ")

    def test_station_names(self):
        self.assertEqual(self.names("Paris"), ["PARIS AUSTERLITZ", "PARIS EST", "PARIS GARE DE LYON", "PARIS NORD"])
        self.assertEqual(self.names("Gare du Nord"), ["PARIS NORD"])  # no 'gare' in SNCF's name
        self.assertEqual(self.names("Gare de Lyon"), ["PARIS GARE DE LYON"])  # not every station in Lyon
        self.assertEqual(self.names("Paris Gare de Lyon Hall 1 - 2"), ["PARIS GARE DE LYON"])
        self.assertEqual(self.names("Lyon Part-Dieu"), ["LYON PART DIEU"])
        self.assertEqual(self.names("CDG"), ["AEROPORT CDG2 TGV ROISSY"])
        self.assertEqual(self.names("Aéroport Charles de Gaulle 2 TGV"), ["AEROPORT CDG2 TGV ROISSY"])
        self.assertEqual(self.names("Strasbourg Ville"), ["STRASBOURG"])
        self.assertEqual(self.names("Marseile St Charles"), ["MARSEILLE ST CHARLES"])
        self.assertEqual(self.names("Disneyland Paris"), ["MARNE LA VALLEE CHESSY"])
        self.assertEqual(self.names("Nancy"), [])
        self.assertEqual(self.names("Bruxelles"), [])
        self.assertEqual(self.names("St"), [])

    def test_a_route_both_ways(self):
        rows = self.t.route(GDL, PD)  # TGV INOUI listed Lyon to Paris only, OUIGO both ways
        self.assertEqual([(f.operator, f.cls, f.fare) for f in rows], [
            ("TGV INOUI", "2", "Tarif Normal"), ("TGV INOUI", "2", "Tarif Avantage"),
            ("TGV INOUI", "2", "Tarif Elève - Etudiant - Apprenti"), ("TGV INOUI", "1", "Tarif Normal"),
            ("OUIGO", "2", "Tarif Normal"),
        ])
        self.assertEqual(rows, self.t.route(PD, GDL))

    def test_same_fares_together(self):
        groups = self.t.routes(self.t.stations("Paris"), self.t.stations("Lille"))
        self.assertEqual(len(groups), 1)
        pairs, rows = groups[0]
        self.assertEqual(pairs[0], (GDL, LILLE_E))  # the stations with the most routes first
        self.assertEqual(set(pairs), {(GDL, LILLE_E), (NORD, LILLE_E), (NORD, LILLE_F)})
        self.assertEqual([(f.low, f.high) for f in rows], [(15.0, 71.0)])

    def test_intercites(self):
        rows = self.t.route(AUST, "87763029")
        self.assertEqual([(f.operator, f.place) for f in rows], [
            ("Intercités de nuit à réservation obligatoire", "assise"),
            ("Intercités de nuit à réservation obligatoire", "couchette"),
        ])
        self.assertEqual(self.t.route(AUST, "87592006")[0].low, 12.5)


class FrenchFaresTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sncf, self.clock = FakeSNCF(), Clock()
        self.ff = FrenchFares(self.sncf, Rail(FakeTransitous()), clock=self.clock)

    async def test_fares(self):
        out = await self.ff.fares({"origin": "Paris", "destination": "Lyon"})
        route = out["routes"][0]
        self.assertEqual(route["stations"], ["PARIS GARE DE LYON to LYON PART DIEU"])
        self.assertEqual(route["fares"][0], {"operator": "TGV INOUI", "class": "second", "fare": "standard",
                                             "fare_fr": "Tarif Normal", "eur_from": 25.5, "eur_to": 115.0})
        self.assertEqual(route["fares"][2]["eur"], 20.0)
        self.assertEqual(route["fares"][4]["operator"], "OUIGO (SNCF's low-cost TGV)")
        self.assertEqual(out["currency"], "EUR")
        self.assertEqual(out["sncf_tables_updated"], {"TGV INOUI and OUIGO": "2026-03-17", "Intercités": "2025-12-26"})
        self.assertIn("ODbL", out["attribution"])
        self.assertIn("isn't the price of a given train", out["notes"][0])
        self.assertNotIn("more_routes", out)

    async def test_night_train_and_notes(self):
        out = await self.ff.fares({"origin": "Paris Austerlitz", "destination": "Briançon", "when": "2026-12-03T21:00", "children": 1})
        fares = out["routes"][0]["fares"]
        self.assertEqual((fares[0]["place"], fares[1]["place"]), ("seat", "couchette"))
        self.assertEqual(fares[0]["operator"], "Intercités de Nuit (night train, reservation required)")
        self.assertTrue(any("date asked" in n for n in out["notes"]))
        self.assertTrue(any("Children" in n for n in out["notes"]))

    async def test_read_once_a_day_and_kept_when_a_read_fails(self):
        await self.ff.fares({"origin": "Paris", "destination": "Lyon"})
        await self.ff.fares({"origin": "Lyon", "destination": "Paris"})
        self.assertEqual(self.sncf.calls, [("table", TGV), ("table", INTERCITES)])
        self.clock.now += KEEP_S + 1
        self.sncf.fail = True
        out = await self.ff.fares({"origin": "Paris", "destination": "Lyon"})  # the old tables answer
        self.assertEqual(out["routes"][0]["stations"], ["PARIS GARE DE LYON to LYON PART DIEU"])
        tries = len(self.sncf.calls)
        await self.ff.fares({"origin": "Paris", "destination": "Lyon"})
        self.assertEqual(len(self.sncf.calls), tries)  # no new try straight away
        self.clock.now += RETRY_S + 1
        self.sncf.fail = False
        await self.ff.fares({"origin": "Paris", "destination": "Lyon"})
        self.assertGreater(len(self.sncf.calls), tries)

    async def test_first_read_failing_is_said(self):
        self.sncf.fail = True
        with self.assertRaises(FRError) as e:
            await self.ff.fares({"origin": "Paris", "destination": "Lyon"})
        self.assertIsInstance(e.exception, ServiceError)

    async def test_a_broken_table_is_said(self):
        class Broken(FakeSNCF):
            async def table(self, dataset):
                return TGV_CSV + 'TGV INOUI;"' + "x" * 200_000 + "\n"

        with self.assertRaises(FRError) as e:
            await FrenchFares(Broken(), Rail(FakeTransitous()), clock=Clock()).fares({"origin": "Paris", "destination": "Lyon"})
        self.assertIn("couldn't be read", str(e.exception))

    async def test_names_through_transitous(self):
        out = await self.ff.fares({"origin": "CDG", "destination": "Disneyland"})
        self.assertEqual(out["routes"][0]["stations"], ["AEROPORT CDG2 TGV ROISSY to MARNE LA VALLEE CHESSY"])

    async def test_refusals(self):
        with self.assertRaises(ToolError) as e:
            await self.ff.fares({"origin": "Bruxelles", "destination": "Paris"})
        self.assertIn("no station matching", str(e.exception))
        with self.assertRaises(ToolError) as e:
            await self.ff.fares({"origin": "Paris Est", "destination": "Lyon Part Dieu"})
        self.assertIn("no route between PARIS EST and LYON PART DIEU", str(e.exception))
        self.assertIn("PARIS GARE DE LYON to LYON PART DIEU", str(e.exception))  # what it does list
        with self.assertRaises(ToolError) as e:
            await self.ff.fares({"origin": "fr-x_999", "destination": "Lyon"})
        self.assertIn("by name", str(e.exception))
        with mock.patch.object(fr_tools, "MAX_STATIONS", 2), self.assertRaises(ToolError) as e:
            await self.ff.fares({"origin": "Paris", "destination": "Lyon"})
        self.assertIn("name the station", str(e.exception))


class DispatchTest(unittest.IsolatedAsyncioTestCase):
    async def test_france_by_its_stations(self):
        ff = FrenchFares(FakeSNCF(), Rail(FakeTransitous()), clock=Clock())

        async def ch(a):
            return {"ok": "ch"}

        tool = fares_tool({"CH": ch, "FR": ff.fares}, Rail(FakeTransitous()), knows={"FR": ff.knows})
        out = await tool.run({"origin": "Paris Gare de Lyon", "destination": "Lyon Part-Dieu"})
        self.assertEqual(out["routes"][0]["stations"], ["PARIS GARE DE LYON to LYON PART DIEU"])
        with self.assertRaises(ToolError) as e:
            await tool.run({"origin": "Paris Gare de Lyon", "destination": "Bruxelles-Midi"})
        self.assertIn("within one country", str(e.exception))
        # Transitous puts 'Disneyland Paris' in Hong Kong and doesn't know 'CDG': SNCF's names settle it
        out = await tool.run({"origin": "Disneyland Paris", "destination": "CDG"})
        self.assertEqual(out["routes"][0]["stations"], ["MARNE LA VALLEE CHESSY to AEROPORT CDG2 TGV ROISSY"])
        with self.assertRaises(ToolError) as e:
            await tool.run({"origin": "Disneyland Paris", "destination": "Paris Gare de Lyon"})
        self.assertIn("list no route between MARNE LA VALLEE CHESSY", str(e.exception))  # France's answer, not 'cross-border'
        with self.assertRaises(ToolError) as e:
            await tool.run({"origin": "Nowhere Junction", "destination": "Paris Gare de Lyon"})
        self.assertIn("No train station matches", str(e.exception))
        with self.assertRaises(ToolError):
            await tool.run({"origin": "Paris", "destination": "Lyon", "country": "FR", "half_fare": True})
        self.assertIn("France (SNCF's open data)", tool.listing()["description"])


class WiringTest(unittest.IsolatedAsyncioTestCase):
    async def test_on_unless_switched_off(self):
        mcp, close = make_mcp(Config(), None)
        self.assertIn("fares", mcp.tools)
        self.assertEqual(mcp.tools["fares"].properties["country"]["enum"], ["FR"])
        self.assertIn("SNCF's published price ranges within France", mcp.instructions)
        self.assertIn("SNCF open data", mcp.instructions)
        await close()
        mcp, close = make_mcp(Config(sncf_fares=False), None)
        self.assertNotIn("fares", mcp.tools)
        await close()

    def test_setting(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(config.load().sncf_fares)
        with mock.patch.dict(os.environ, {"RAIL_MCP_SNCF_FARES": "off"}, clear=True):
            self.assertFalse(config.load().sncf_fares)


SEEN: list[dict[str, str]] = []


async def csv_export(request: web.Request) -> web.Response:
    SEEN.append(dict(request.headers))
    if request.match_info["dataset"] == INTERCITES:
        return web.Response(status=503)
    if request.query.get("use_labels") != "false":
        return web.Response(status=400)
    resp = web.Response(body=("﻿" + TGV_CSV).encode(), content_type="text/csv", charset="utf-8")
    resp.enable_compression()
    return resp


async def dataset_meta(request: web.Request) -> web.Response:
    if request.match_info["dataset"] == INTERCITES:
        return web.Response(status=503)
    return web.json_response({"metas": {"default": {"data_processed": "2026-03-17T09:50:01+00:00", "title": "Tarifs"}}})


class ClientTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = web.Application()
        app.router.add_get("/api/explore/v2.1/catalog/datasets/{dataset}/exports/csv", csv_export)
        app.router.add_get("/api/explore/v2.1/catalog/datasets/{dataset}", dataset_meta)
        self.server = TestServer(app)
        await self.server.start_server()
        self.sncf = SNCF(base=str(self.server.make_url("")))

    async def asyncTearDown(self):
        await self.sncf.close()
        await self.server.close()

    async def test_tables_and_dates(self):
        text = await self.sncf.table(TGV)
        self.assertTrue(text.startswith("transporteur;"))  # no byte-order mark
        self.assertEqual(FareTables(text, "").count, 8)
        h = SEEN[-1]
        self.assertNotIn("Origin", h)  # the portal's own GETs carry none
        self.assertEqual(h["Referer"], "https://ressources.data.sncf.com/explore/dataset/tarifs-tgv-inoui-ouigo/export/")
        self.assertIn("Chrome/158", h["User-Agent"])
        self.assertTrue(h["Accept-Language"].startswith("fr-FR"))
        self.assertEqual(await self.sncf.updated(TGV), "2026-03-17")
        self.assertIsNone(await self.sncf.updated(INTERCITES))
        with self.assertRaises(FRError) as e:
            await self.sncf.table(INTERCITES)
        self.assertIn("HTTP 503", str(e.exception))


if __name__ == "__main__":
    unittest.main()

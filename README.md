# rail-mcp

An [MCP](https://modelcontextprotocol.io) server for European trains: plan journeys, read live departure
boards and follow a train's run, with delays, cancellations and platform changes where operators publish
them. It works with Claude (as a custom connector or in Claude Code) and any other MCP client.

All data comes from [Transitous](https://transitous.org), a free, open, community-run journey planner
built on operators' open data. Coverage includes all of Germany (DB and regional trains), the Netherlands
(NS), Switzerland (SBB), France (SNCF, TGV, Eurostar), Italy (Trenitalia) and most of the rest of Europe,
cross-border journeys included.

Fares, disruptions and operators' own explanations come from their APIs where you have a key: so far NS
(the Netherlands), DB (Germany), SBB (Switzerland) and, if you switch it on, Italy's ViaggiaTreno. France's
fare ranges come from SNCF's open data and need no key. See [Operator extras](#operator-extras). Elsewhere
there are **no fares or bookings**: European rail ticketing isn't open data. Results name the operator, so
you can book on its own site.

## Tools

| Tool | What it does |
|---|---|
| `plan_journey` | Journeys from A to B: times, changes, trains, platforms, live delays and cancellations. Departure or arrival time, a via station, max changes, bikes, trains only or all modes, paging to later or earlier journeys. |
| `departures` | A station's departure or arrival board, with live delays, platform changes, cancellations and service alerts. Optionally long-distance trains only. With DB keys, German stations add DB's own delay reasons, service notes, replacement buses and coupled-train splits. With ViaggiaTreno on, Italian stations add live delays and platforms (Trenitalia and Trenord). |
| `train_details` | Every stop of one train run (from a `trip_id` in a journey or on a board), with live times and platforms. With ViaggiaTreno on, an Italian train adds its live run: current delay, where it was last seen, actual times. |
| `find_stations` | Stations matching a name, with ids for the other tools. |
| `fares` | Ticket prices within one country, from the operator's own fare system. With an NS key: the Netherlands, per adult, single and return, both classes, the 20% and 40% subscription discounts, and the children's Railrunner fare. With opentransportdata.swiss tokens: Switzerland, the next trains from a time, both classes, full fare or with the Half-fare travelcard (a beta, see below). Without a key: France, SNCF's published price range for each route, class and fare type (TGV INOUI, OUIGO, Intercités), from its open data. The country comes from the stations. |
| `disruptions` | With an NS key: NS's current disruptions, major incidents and engineering works, network-wide or for one station. With DB keys: DB's notices for a German station, and its trains that are late, cancelled or flagged in the next hours. With ViaggiaTreno on: Trenitalia's national notices for Italy. |

Places are station names (local spellings work best: `Köln Hbf`, `Amsterdam Centraal`, `Zürich HB`,
`Paris Gare de Lyon`, `Milano Centrale`), station ids from `find_stations`, or `latitude,longitude`.
Times are each station's local time with its UTC offset. A time sent without an offset is read as the
station's local time.

Some things the answers handle that raw timetable data doesn't:
- Big stations are often split across feeds (Paris Gare de Lyon is one stop for RER and metro, another
  for TGVs), so boards take in every stop within 150 m. A train that two feeds both list is shown once,
  even when each gives its own end of the line (NS's ICE 143 to Hengelo, DB's to Hannover Hbf): the other
  is kept in `to_also_given_as`.
- A cross-border train that two operators both list (EC Zürich–Milano: SBB to Chiasso, Trenitalia after)
  comes back from the planner as two legs. The second is marked `same_train_as_previous_leg`, so the
  traveller isn't told to change trains.
- A delay is given only when there's live data (`live: true`). Without it, times are the timetable's.

## Using Transitous fairly

Transitous is run by volunteers, free for open-source, non-commercial use. This server follows its
[usage policy](https://transitous.org/api/):
- Every request sends `User-Agent: rail-mcp/<version> (+<contact>)`. Set `RAIL_MCP_CONTACT` to your own
  URL or e-mail address when you run your own copy.
- Journey searches are capped at 300 a day by default (`RAIL_MCP_PLANS_PER_DAY`, at most 700). Transitous
  asks to hear from clients above 720 a day.
- Station look-ups are cached for six hours.
- Every answer carries Transitous's attribution, and the instructions ask the model to credit it.

Data: Transitous and [its sources](https://transitous.org/sources/); map data © OpenStreetMap
contributors. If you use it a lot, consider [donating to Transitous](https://transitous.org/donate/).

## Operator extras

Each needs your own key and is off without it: its tools aren't even listed. France's fares need no key and are on by default.

**NS (the Netherlands)** adds `fares` and `disruptions`. The key is free:
1. Make an account at the [NS API portal](https://apiportal.ns.nl) (choose *Externe bezoeker*).
2. Subscribe to the **Ns-App** product.
3. Copy the subscription's primary key from your profile into `NS_API_KEY`.

How it uses NS's API:
- Fares come from NS's journey planner, whose trips carry their whole fare table. NS's price endpoint
  answered `500` to every request in November 2026, so the planner is used instead.
- The children's Railrunner fare comes from NS's older price list.
- Disruptions come in English where NS has a translation. Some advice texts are Dutch only.
- Data: NS (Nederlandse Spoorwegen).

**SBB (Switzerland)** adds Swiss trips to `fares`. It uses the [opentransportdata.swiss API Manager](https://api-manager.opentransportdata.swiss):
1. Register, then request **OJP 2.0** and **OJP Fare** ("Access with this plan"), both for one app.
2. Copy the two tokens into `OTD_OJP_TOKEN` and `OTD_OJPFARE_TOKEN`.

How it works and what to expect:
- OJP 2.0 finds the stations and the next trains. OJP Fare prices each train through NOVA, SBB's fare
  system, with or without the Half-fare travelcard (`HTA`).
- NOVA gives the best fare for each train, which is a saver ticket where one is left (valid on that train only).
- **OJP Fare is a beta fed by NOVA's integration (test) system, not production.** Four fares were checked
  against sbb.ch in November 2026 and all matched to the centime. Answers still say prices aren't binding.
- Only trips within Switzerland, only future trains. Children aren't priced.
- Discounted day passes NOVA sometimes swaps in are left out, as the service's cookbook says.
- Two workarounds for the service as it stands. A full-fare traveller is sent with an empty
  `EntitlementProducts` (without it the service answers `500`). Lines show as `IC8`, since OJP's `TrainNumber`
  is often internal.

**Italy (ViaggiaTreno)** is off unless you set `RAIL_MCP_VIAGGIATRENO=1`. Neither Trenitalia nor Trenord publishes
an open API. ViaggiaTreno, Trenitalia's live train-status site, reads public JSON endpoints, and this server
reads them the same way.
- **Its terms allow downloading its content only for personal, informational use.** Copying or
  redistributing it needs Trenitalia's written consent. Switch it on only for yourself.
- The endpoints are unofficial and can change without notice.
- The site serves plain HTTP, so answers aren't protected in transit.
- No key is needed. Requests are a few per question, with an ordinary browser's headers.

What it adds:
- **Boards at Italian stations:** each train matched by number and planned time gains its live delay,
  actual platform, cancellation and status. Trenord is included, which Transitous has no live data for.
  - ViaggiaTreno doesn't forecast: a train that hasn't left shows no delay, rather than a false "on time".
  - Planned platforms in Roman numerals (Torino's "XVI") count as the same platform as "16".
- **`train_details` for an Italian train:** `live_italy` carries the current delay, where the train was
  last seen, and each stop's planned and actual arrival and departure.
- **`disruptions` for IT:** Trenitalia's national infomobility notices, in Italian.

**DB (Germany)** adds DB's own word to departure boards at German stations, and `disruptions` for Germany.
It uses DB InfraGO's OpenBoards, free at the [DB API Marketplace](https://developers.deutschebahn.com/db-api-marketplace/apis/):
1. Register, then create an application (no certificate or redirect URL needed). Copy its Client ID and
   Client Secret into `DB_CLIENT_ID` and `DB_API_KEY`.
2. Subscribe the application to **OpenBoards**, plan **Free** (10 requests a second). Without the
   subscription DB answers `403 Not registered to plan`.

What it adds:
- Each train on a German board that matches DB's own (same number, planned within two minutes) gains:
  - DB's delay reasons and service deviations (`reasons_de`, `service_de`: DB gives these in German only);
  - notes (`notes`, or `notes_de` when German only);
  - cancellations Transitous doesn't know yet, and DB's live time and platform;
  - a replacement bus;
  - `travels_with` for a coupled train, with each portion's destination and where it splits.
- DB's disruption notices come once per board (`db_disruptions`), referenced from the trains.
- Replacement services only DB has join the board. Coupled trains' second numbers don't become rows.
- OpenBoards' terms are those of DB's web station board: no warranty, and commercial reproduction needs
  DB's written consent. This server is meant for personal use. Data: DB InfraGO AG.

**SNCF (France)** adds French trips to `fares`, with no key: on unless `RAIL_MCP_SNCF_FARES=off`. It reads
SNCF Voyageurs' open fare tables, [Tarifs TGV INOUI et OUIGO](https://ressources.data.sncf.com/explore/dataset/tarifs-tgv-inoui-ouigo/)
and [Tarifs Intercités](https://ressources.data.sncf.com/explore/dataset/tarifs-intercites/).
- For each route, class and fare type (standard, with an Avantage railcard, pupils and students, the
  regulated fare), the range from the cheapest price SNCF sells to the dearest. **Not the price of a given
  train:** TGV INOUI and OUIGO prices move with demand and with how early you book. Intercités show seats
  and couchettes.
- Regional TER fares aren't in SNCF's open data.
- SNCF lists each TGV INOUI and Intercités route under one direction only (none of its 4,443 TGV INOUI
  routes appears both ways), so routes are looked up both ways.
- SNCF prices many routes between the same cities alike (Paris Nord, Est and Gare de Lyon to Lille), so
  answers group the station pairs that share a fare list. A pair in the table doesn't mean a direct train.
- Stations go by SNCF's names. A city ("Paris") takes in all its stations, and "Gare du Nord", "CDG" and near
  spellings work. Failing that, Transitous's name for the place is tried. When Transitous's best matches put
  the two places in different countries ("Orange" is also a US station to it), SNCF's names settle it.
- The tables (about 3.6 MB) are read when first needed and again daily; SNCF changes them about once a
  year. They take about 6 MB of memory.
- There's no `disruptions` for France: SNCF's live data and alerts already reach Transitous.
- Data: SNCF Voyageurs, under the ODbL.

Requests to operators' own APIs carry an ordinary desktop browser's headers (`identity.py`); Transitous
is the exception, as its policy asks.

## Running it

Python 3.12 or newer.

### In Claude Code (stdio)

```bash
claude mcp add trains -e RAIL_MCP_CONTACT=https://example.com/you -- uvx --from git+https://github.com/dalarso/rail-mcp rail-mcp --stdio
```

### As a remote connector (HTTP)

`rail-mcp` serves `POST /mcp` (Streamable HTTP with plain JSON answers, no sessions, both the 2026-07-28
and 2025-era protocol) and `GET /health`.

Without authentication it listens on loopback only. To publish it, put it behind a Cloudflare Access
application with Managed OAuth (so claude.ai can sign in) and set the three `ACCESS_*` variables. The server then checks Access's signed JWT
(`Cf-Access-Jwt-Assertion`) on every request: signature against the team's keys, the app's AUD, the
issuer, the time and the allowed e-mail. It also refuses any request carrying an `Origin` header, and
with `RAIL_MCP_HOST` set it answers that host name only.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `RAIL_MCP_CONTACT` | this repository's URL | Contact in the User-Agent sent to Transitous: your URL or e-mail. |
| `RAIL_MCP_PLANS_PER_DAY` | `300` | Journey searches allowed in any 24 hours (1 to 700). |
| `RAIL_MCP_LANGUAGE` | `en` | Preferred language for alerts and names, where feeds have translations. |
| `RAIL_MCP_LISTEN`, `RAIL_MCP_PORT` | `127.0.0.1`, `8080` | Where the HTTP server listens. Not loopback requires Access. |
| `RAIL_MCP_HOST` | none | The public host name. When set, `/mcp` answers it only. |
| `ACCESS_TEAM_DOMAIN`, `ACCESS_AUD`, `ACCESS_EMAIL` | none | Cloudflare Access team (`<team>.cloudflareaccess.com`), the app's AUD tag, and the one e-mail allowed. All three or none. |
| `TRANSITOUS_URL` | `https://api.transitous.org` | The MOTIS 2 API to use (a self-hosted MOTIS works too). |
| `NS_API_KEY` | none | Your NS API portal key (Ns-App product). Turns on `fares` and `disruptions` for the Netherlands. |
| `DB_CLIENT_ID`, `DB_API_KEY` | none | Your DB API Marketplace application's Client ID and Client Secret, subscribed to OpenBoards. Turns on DB's details on German boards and `disruptions` for Germany. Both or neither. |
| `OTD_OJP_TOKEN`, `OTD_OJPFARE_TOKEN` | none | Your opentransportdata.swiss tokens for OJP 2.0 and OJP Fare. Turns on Swiss `fares`. Both or neither. |
| `RAIL_MCP_VIAGGIATRENO` | off | `1` turns on Italy's live data from ViaggiaTreno. Its terms allow personal, informational use only. |
| `RAIL_MCP_SNCF_FARES` | on | `off` turns off French fares from SNCF's open data. |

## Development

```bash
PYTHONPATH=src python -m unittest discover -s tests
```

The tests need only `aiohttp`, `cryptography` and `tzdata`, and never call Transitous.

## License

MIT. The data belongs to its publishers. See Transitous's sources for each feed's licence.

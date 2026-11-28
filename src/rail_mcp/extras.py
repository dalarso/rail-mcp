"""The `disruptions` tool: one name, each country answered by its operator's own API (NS for NL, DB for
DE), offered only for the countries whose keys are set."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .tools import Tool, ToolError

COUNTRIES = {
    "NL": "the Netherlands (NS): network-wide, or one station",
    "DE": "Germany (DB): one station, with the trains there that are late, cancelled or flagged in the next hours",
}


def disruptions_tool(handlers: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]]) -> Tool:
    countries = sorted(handlers)

    async def run(a: dict[str, Any]) -> dict[str, Any]:
        country = str(a.get("country") or (countries[0] if len(countries) == 1 else "")).strip().upper()
        if country not in handlers:
            raise ToolError(
                f"Say the country: {', '.join(countries)}. Elsewhere, departures and plan_journey carry the operators' alerts."
            )
        if country == "DE" and a.get("include_planned"):
            raise ToolError("include_planned is for NL only. For Germany, give a station (and hours).")
        if country == "NL" and a.get("hours") is not None:
            raise ToolError("hours is for DE only.")
        return await handlers[country]({k: v for k, v in a.items() if k != "country"})

    props: dict[str, Any] = {
        "country": {
            "type": "string",
            "enum": countries,
            "description": "; ".join(f"{c}: {COUNTRIES[c]}" for c in countries) + ".",
        },
        "station": {
            "type": "string",
            "description": "A station name. Optional for NL (only what affects that station); required for DE.",
        },
    }
    if "NL" in handlers:
        props["include_planned"] = {"type": "boolean", "description": "NL: also engineering works that haven't started yet."}
    if "DE" in handlers:
        props["hours"] = {"type": "integer", "minimum": 1, "maximum": 4, "description": "DE: how far ahead to look, default 2."}
    return Tool(
        "disruptions",
        "Rail disruptions",
        "Disruptions, major incidents and engineering works from the operators' own systems, so far for "
        + " and ".join(COUNTRIES[c].split(":")[0] for c in countries)
        + ". Elsewhere the alerts on departures and plan_journey cover it.",
        run,
        props,
        ("country",) if len(countries) > 1 else (),
    )

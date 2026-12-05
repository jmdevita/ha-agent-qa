"""parcel-ha's plugin for ha-agent-qa: the fake Parcel API's tools, the test
dashboard, and what the agent needs to know about Parcel data."""

from __future__ import annotations

import json

from ha_agent_qa import Plugin, check, tool

NOTES = """Parcel data comes from a fake Parcel API you control with set_deliveries and \
load_scenario. Both refresh Home Assistant for you.

Dates in set_deliveries may use relative tokens so they stay valid on any day: \
"{{now-3d|%d.%m.%Y %H:%M}}", "{{now+2h|%Y-%m-%dT%H:%M:%SZ}}" (units m, h, d; \
strftime format after the bar). A delivery looks like: {"carrier_code": "dhl", \
"description": "...", "status_code": 2, "tracking_number": "...", \
"date_expected": "<ISO>", "date_expected_end": "<ISO or null>", \
"events": [{"event": "...", "date": "<carrier text>", "location": "..."}]}. \
Events are newest first. status_code: 0 delivered, 1 frozen, 2 in transit, \
3 pickup, 4 out for delivery, 6 failed attempt, 7 exception, 8 info received.

In view_card, expanding a parcel row shows its latest event, that event's date and \
the expected time."""


def _cell(text) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


class ParcelPlugin(Plugin):
    card_tag = "parcelapp-card"

    def dashboard(self) -> dict:
        return {"views": [{"title": "Parcels", "path": "parcels", "cards": [
            {"type": "custom:parcelapp-card", "title": "Parcels"},
            {"type": "custom:parcelapp-card", "title": "Parcels (incl. delivered)", "delivered": "7_days"},
        ]}]}

    def prompt_notes(self) -> str:
        return NOTES

    # Refresh: settled once HA has asked the fake API for deliveries again.

    async def before_refresh(self, ctx) -> int:
        return len(await ctx.fetch("GET", f"{ctx.url('fake')}/_admin/requests"))

    async def is_settled(self, ctx, marker: int) -> bool:
        requests = await ctx.fetch("GET", f"{ctx.url('fake')}/_admin/requests")
        return any(r["path"].startswith("/external/deliveries/") for r in requests[marker:])

    # Tools

    @tool
    async def list_scenarios(self, ctx):
        """Names of the prepared delivery scenarios."""
        return await ctx.fetch("GET", f"{ctx.url('fake')}/_admin/scenarios")

    @tool
    async def load_scenario(self, ctx, name: str):
        """Replace all deliveries with a prepared scenario and refresh Home Assistant.

        Args:
            name: a name from list_scenarios
        """
        result = await ctx.fetch("POST", f"{ctx.url('fake')}/_admin/scenario/{name}")
        await ctx.refresh()
        return result

    @tool
    async def set_deliveries(self, ctx, deliveries: list[dict]):
        """Replace all deliveries with this list and refresh Home Assistant. Returns the list as the fake API serves it, with date tokens filled in.

        Args:
            deliveries: delivery objects in the Parcel API's shape
        """
        result = await ctx.fetch("POST", f"{ctx.url('fake')}/_admin/deliveries", deliveries)
        await ctx.refresh()
        served = await ctx.fetch("GET", f"{ctx.url('fake')}/_admin/deliveries")
        return {**result, "as_served": served["deliveries"]}

    # Checks

    @check
    async def sensors_available(self, ctx):
        """No parcel sensor is unavailable at the end of the run."""
        bad = [s["entity_id"] for s in await ctx.sensors() if s["state"] == "unavailable"]
        assert not bad, f"unavailable: {', '.join(bad)}"

    # PR comment

    def comment_sections(self, records):
        sets = []
        for rec in records:
            result = rec.get("result")
            if not isinstance(result, dict) or "error" in result:
                continue
            if rec.get("tool") == "set_deliveries":
                try:
                    sets.append(json.loads(rec["args"])["deliveries"])
                except (KeyError, TypeError, json.JSONDecodeError):
                    continue
            elif rec.get("tool") == "load_scenario":
                sets.append([{"description": f"(prepared scenario `{result.get('scenario')}`)"}])
        if not sets:
            return []
        out = []
        for i, deliveries in enumerate(sets, 1):
            out += [f"**Set {i}**\n", "| Parcel | Status | Expected | Latest event date |", "|---|---|---|---|"]
            for d in deliveries:
                events = d.get("events") or []
                event_date = events[0].get("date") if events and isinstance(events[0], dict) else ""
                expected = d.get("date_expected") or ""
                if d.get("date_expected_end"):
                    expected = f"{expected} → {d['date_expected_end']}"
                out.append(f"| {_cell(d.get('description'))} | {_cell(d.get('status_code', ''))} | "
                           f"`{_cell(expected)}` | `{_cell(event_date)}` |")
            out.append("")
        out.append("`{{now-3d|…}}` dates are relative to the time of the run.")
        return [(f"Test data the agent used ({len(sets)} sets)", "\n".join(out))]

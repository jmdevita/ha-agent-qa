"""Set up the onboarded HA for testing: core settings, the integration's config
entry, its entities, and a dashboard of its own."""

from __future__ import annotations

from .plugin import plugin_dashboard
from .session import Session


async def bootstrap(ctx: Session) -> None:
    cfg, ha = ctx.cfg, ctx.ha
    await ha.wait_running()
    await ha.ws("config/core/update", time_zone=cfg.time_zone, unit_system=cfg.unit_system,
                country=cfg.country, currency=cfg.currency)

    entries = await ha.rest("GET", f"/api/config/config_entries/entry?domain={cfg.domain}")
    if not entries:
        await ctx.plugin.add_entry(ctx)
        print(f"Added the {cfg.domain} config entry")

    # Entities that are off by default are turned on so tests can see them.
    disabled = [e for e in await ctx.entities() if e.get("disabled_by") == "integration"]
    for entity in disabled:
        await ha.ws("config/entity_registry/update", entity_id=entity["entity_id"], disabled_by=None)
    for entry_id in {e["config_entry_id"] for e in disabled if e.get("config_entry_id")}:
        await ha.rest("POST", f"/api/config/config_entries/entry/{entry_id}/reload")
    if disabled:
        print(f"Enabled {len(disabled)} entities that are off by default")

    # A dashboard of its own: HA's default overview is generated and may change.
    dashboard = plugin_dashboard(ctx.plugin, await ctx.entities())
    if dashboard:
        existing = await ha.ws("lovelace/dashboards/list")
        if not any(d["url_path"] == cfg.dashboard_path for d in existing):
            await ha.ws("lovelace/dashboards/create", url_path=cfg.dashboard_path, title=f"QA {cfg.domain}",
                        mode="storage", require_admin=False, show_in_sidebar=True, icon="mdi:test-tube")
        await ha.ws("lovelace/config/save", url_path=cfg.dashboard_path, config=dashboard)
        print(f"Dashboard: {ctx.dashboard_url()}  (user {ctx.state['username']}, password in {cfg.state_file})")

    await ctx.plugin.on_bootstrap(ctx)

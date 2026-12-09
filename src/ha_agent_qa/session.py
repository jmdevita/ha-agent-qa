"""The context (``ctx``) handed to tools, checks and plugin hooks, plus the
generic tools and checks every integration gets."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Literal

import aiohttp

from . import safety, stack
from .config import Config
from .ha import HA, CommandError
from .plugin import Plugin, check, tool
from . import report as reports
from .report import FINISH_PARAMETERS, PLAN_PARAMETERS

MAX_CHANGE = 120_000  # characters of brief + diff shown to the model; roughly 30k tokens

EXPAND_ONE_JS = """(tag) => {
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.tagName === tag && el.shadowRoot) {
        const row = el.shadowRoot.querySelector('[aria-expanded="false"]');
        if (row) { row.click(); return true; }
      }
      if (el.shadowRoot && walk(el.shadowRoot)) return true;
    }
    return false;
  };
  return walk(document);
}"""

CARD_TEXT_JS = """(tag) => {
  // What a person sees on each card. innerText stops at shadow roots, and
  // Home Assistant's built-in cards nest them (ha-markdown, entity rows), so
  // walk the rendered tree instead: shadow roots, slots, visible text only.
  const SKIP = new Set(['STYLE', 'SCRIPT', 'TEMPLATE', 'svg', 'SVG', 'LINK', 'META']);
  const INLINE = new Set(['inline', 'contents']);
  const textOf = (node, out) => {
    if (node.nodeType === Node.TEXT_NODE) { out.push(node.nodeValue); return; }
    if (node.nodeType === Node.DOCUMENT_FRAGMENT_NODE) { node.childNodes.forEach((c) => textOf(c, out)); return; }
    if (node.nodeType !== Node.ELEMENT_NODE || SKIP.has(node.tagName)) return;
    const style = getComputedStyle(node);
    if (style.display === 'none' || style.visibility === 'hidden') return;
    if (node.tagName === 'SLOT') {
      const assigned = node.assignedNodes({flatten: true});
      (assigned.length ? assigned : [...node.childNodes]).forEach((c) => textOf(c, out));
      return;
    }
    if (node.tagName === 'BR') { out.push('\\n'); return; }  // markdown soft breaks render as <br>
    const block = !INLINE.has(style.display);
    if (block) out.push('\\n');
    // With a shadow root, the light children show only through its slots.
    (node.shadowRoot ? node.shadowRoot.childNodes : node.childNodes).forEach((c) => textOf(c, out));
    if (block) out.push('\\n');
  };
  const found = [];
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.tagName === tag) { found.push(el); if (tag === 'HA-CARD') continue; }
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  return found.map((el) => {
    const out = [];
    textOf(el, out);
    return out.join('').replace(/[ \\t\\u00a0]+/g, ' ').replace(/\\s*\\n\\s*/g, '\\n').trim();
  });
}"""


LOCALE_JS = """() => {
  const hass = document.querySelector('home-assistant')?.hass;
  if (!hass?.locale) return null;
  return {locale: hass.locale, languages: Object.keys(hass.translationMetadata?.translations || {})};
}"""

# One line of the HA log: date, time, level, (thread), [logger], message.
LOG_ENTRY = re.compile(r"^\d{4}-\d{2}-\d{2} \S+ (DEBUG|INFO|WARNING|ERROR|CRITICAL) \([^)]*\) \[([^\]]+)\]")
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def filter_diff(diff: str, watch: list[str]) -> str:
    """Keep the files of a unified diff that are under one of the watched paths."""
    prefixes = [w.rstrip("/") for w in watch]
    kept = []
    for chunk in re.split(r"(?m)^(?=diff --git )", diff):
        match = re.match(r"diff --git a/(\S+) b/(\S+)", chunk)
        if match and any(p == w or p.startswith(w + "/") for p in match.groups() for w in prefixes):
            kept.append(chunk)
    return "".join(kept)


class Session:
    """Everything a tool needs: the config, the plugin, an HA client, an HTTP
    session for the repo's fakes, and (on first use) a browser page."""

    def __init__(self, cfg: Config, plugin: Plugin, out: Path | None = None, *, base: str = "main",
                 brief: str | None = None, diff: str | None = None, headed: bool = False):
        self.cfg = cfg
        self.plugin = plugin
        self.state = stack.load_state(cfg)
        self.out = out
        self.base = base
        self.brief = brief
        self.diff = diff
        self.headed = headed
        self.started = time.time()
        self.console: list[str] = []
        self.shots = 0
        self.shot_hashes: dict[str, str] = {}  # screenshot content hash -> first file with it
        self.final: dict | None = None  # the report, once finish accepts it
        self.ledger: list[dict] = []  # planned behaviours and their recorded results
        self.step = 0  # the agent's current step, for the ledger
        self.expected: list[list] = []  # [first, end) log lines where errors were forced on purpose
        self.data: dict | None = None  # the test data in place, as the plugin last declared it
        self.scrubber = safety.Scrubber(safety.secret_values(cfg, self.state), cfg.scrub, plugin.scrub)
        self._pw = self._browser = self._page = None

    def expect_errors(self, on: bool = True):
        """Say that errors the integration logs from now on are expected (on) or
        no longer (off). A plugin tool that makes an API fail on purpose calls
        this, so ha_log_errors reports those errors without failing the run."""
        mark = len(stack.ha_logs(self.cfg, since=self.started).splitlines())
        open_ = bool(self.expected) and self.expected[-1][1] is None
        if on and not open_:
            self.expected.append([mark, None])
        elif not on and open_:
            self.expected[-1][1] = mark

    def data_source(self, name: str, *, made_by_agent: bool = False):
        """Say what test data is now in place. A plugin tool that loads data calls
        this: a prepared scenario by name, or data the agent wrote itself. Each
        recorded result keeps the source in place at the time, and the report marks
        results that rest on data the agent made."""
        self.data = {"source": name, "made_by_agent": made_by_agent}

    def is_expected(self, line: int) -> bool:
        """Whether a log line falls in a window set with expect_errors."""
        return any(first <= line and (end is None or line < end) for first, end in self.expected)

    async def __aenter__(self):
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        self.ha = HA(self.http, self.state["ha_url"], self.state["token"])
        return self

    async def __aexit__(self, *exc):
        await self.ha.close()
        await self.http.close()
        if self._browser:
            await self._browser.close()
            await self._pw.stop()

    # Helpers for plugins ----------------------------------------------------

    def url(self, name: str) -> str:
        """Host URL of a repo service, from ``[services.urls]`` in qa.toml."""
        return self.cfg.urls[name].rstrip("/")

    async def fetch(self, method: str, url: str, body=None):
        """JSON request to one of the repo's own services (its fake upstream)."""
        async with self.http.request(method, url, json=body) as resp:
            data = await resp.json(content_type=None)
            if resp.status >= 400:
                raise RuntimeError(f"{method} {url} -> {resp.status}: {str(data)[:300]}")
            return data

    async def entities(self) -> list[dict]:
        """Entity registry entries that belong to the integration."""
        registry = await self.ha.ws("config/entity_registry/list")
        return [e for e in registry if e["platform"] == self.cfg.domain]

    async def sensors(self) -> list[dict]:
        """Current state and attributes of the integration's entities."""
        ids = {e["entity_id"] for e in await self.entities()}
        return [{"entity_id": s["entity_id"], "state": s["state"], "attributes": s["attributes"]}
                for s in await self.ha.rest("GET", "/api/states") if s["entity_id"] in ids]

    async def refresh(self) -> dict:
        """Ask the integration to update and wait until it has settled."""
        ids = [e["entity_id"] for e in await self.entities() if not e.get("disabled_by")]
        if not ids:
            raise RuntimeError(f"no enabled {self.cfg.domain} entities; is the integration set up?")
        marker = await self.plugin.before_refresh(self)
        # The first refresh after a restart can be answered from cache, so ask again if needed.
        for attempt in range(1, 4):
            await self.ha.rest("POST", "/api/services/homeassistant/update_entity", {"entity_id": ids})
            previous = None
            for _ in range(8):
                await asyncio.sleep(1)
                settled = await self.plugin.is_settled(self, marker)
                if settled is None:  # no plugin rule: settled when states stop changing
                    snapshot = json.dumps(await self.sensors(), sort_keys=True, default=str)
                    settled = snapshot == previous
                    previous = snapshot
                if settled:
                    await asyncio.sleep(1)  # let state writes land
                    return {"refreshed": True, "attempts": attempt}
        raise RuntimeError("the integration did not settle after 3 refresh attempts")

    async def page(self):
        if self._page is None:
            from playwright.async_api import async_playwright

            self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.launch(headless=not self.headed)
            context = await self._browser.new_context(viewport={"width": 1100, "height": 1000})
            url = self.state["ha_url"]
            tokens = {"hassUrl": url, "clientId": f"{url}/", "access_token": self.state["token"],
                      "refresh_token": "", "token_type": "Bearer", "expires_in": 10**9, "expires": 10**13}
            await context.add_init_script(f"localStorage.setItem('hassTokens', {json.dumps(json.dumps(tokens))});")
            self._page = await context.new_page()
            self._page.on("console", lambda m: m.type == "error" and self.console.append(m.text))
            self._page.on("pageerror", lambda e: self.console.append(f"pageerror: {e}"))
        return self._page

    async def page_locale(self) -> dict:
        """Load Home Assistant in the browser and return the locale the
        frontend actually uses, plus the languages it has translations for."""
        page = await self.page()
        await page.goto(self.dashboard_url() or self.state["ha_url"], wait_until="networkidle")
        await page.wait_for_function(LOCALE_JS, timeout=20_000)
        return await page.evaluate(LOCALE_JS)

    def save_ledger(self) -> None:
        """Keep the ledger on disk as it changes, so a run that dies keeps it."""
        if self.out:
            (self.out / "results.json").write_text(self.scrubber.secrets_only(json.dumps(self.ledger, indent=2)))

    def dashboard_url(self) -> str | None:
        dashboard = self.plugin.dashboard()
        if not dashboard:
            return None
        view = (dashboard.get("views") or [{}])[0].get("path", 0)
        return f"{self.state['ha_url']}/{self.cfg.dashboard_path}/{view}"


def service_fields(description: dict) -> str:
    """One line naming a service's fields as Home Assistant describes them
    (from the integration's services.yaml), required ones marked."""
    fields = dict((description or {}).get("fields") or {})
    for name, field in list(fields.items()):  # a collapsed section holds fields of its own
        if isinstance(field, dict) and isinstance(field.get("fields"), dict):
            del fields[name]
            fields.update(field["fields"])
    if not fields:
        return "none are described, so read the service's schema in the change"
    names = [f"{name} (required)" if isinstance(f, dict) and f.get("required") else name for name, f in fields.items()]
    return ", ".join(sorted(names, key=lambda n: (not n.endswith("(required)"), n)))


class CoreTools:
    """The generic tools. Methods take ``ctx`` like plugin tools do."""

    @tool
    async def read_change(self, ctx: Session):
        """The brief (PR description or what to focus on), if given, and the diff of the change under test."""
        if ctx.diff is not None:  # given as a file (CI): the code under test is not a git checkout
            diff, title = filter_diff(ctx.diff, ctx.cfg.watch), "Diff"
        else:
            proc = subprocess.run(["git", "diff", f"{ctx.base}...HEAD", "--", *ctx.cfg.watch],
                                  cwd=ctx.cfg.code_root, capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(f"git diff failed: {proc.stderr.strip()[:300]}")
            diff, title = proc.stdout, f"Diff {ctx.base}...HEAD"
        text = f"# Brief\n{ctx.brief or '(no brief given)'}\n\n# {title}\n{diff}"
        return text[:MAX_CHANGE] + ("\n[diff truncated]" if len(text) > MAX_CHANGE else "")

    @tool
    async def set_profile(self, ctx: Session, language: str | None = None,
                          date_format: Literal["language", "system", "DMY", "MDY", "YMD"] | None = None,
                          time_format: Literal["language", "system", "12", "24"] | None = None,
                          time_zone: Literal["local", "server"] | None = None):
        """Set the test user's profile (Profile > General). Omitted fields keep their value. Returns the locale the browser page actually uses afterwards, which is what view_card shows.

        Args:
            language: a language Home Assistant's frontend has a translation for, e.g. en, en-GB, de, fr, pt-BR. Others (en-AU, en-US) are refused, because the frontend would fall back to en
            date_format: language follows the language's convention
            time_format: 12 or 24 hour clock, or follow the language
            time_zone: show times in the browser's zone (local) or Home Assistant's (server)
        """
        if language:
            languages = (await ctx.page_locale())["languages"]
            if languages and language not in languages:
                close = [lang for lang in languages if lang.split("-")[0] == language.split("-")[0]]
                raise ValueError(f"Home Assistant's frontend has no {language!r} translation, so the page would "
                                 f"fall back to another language. Use one it has: {', '.join(close or languages)}")
        current = (await ctx.ha.ws("frontend/get_user_data", key="language")).get("value") or {}
        value = {"language": "en", "number_format": "language", "time_format": "language",
                 "date_format": "language", "time_zone": "local", "first_weekday": "language", **current}
        for key, new in (("language", language), ("date_format", date_format),
                         ("time_format", time_format), ("time_zone", time_zone)):
            if new:
                value[key] = new
        await ctx.ha.ws("frontend/set_user_data", key="language", value=value)
        # Check the page, not just what was saved: view_card shows what the frontend uses.
        locale = (await ctx.page_locale())["locale"]
        differ = {k: (value[k], locale.get(k)) for k in ("language", "date_format", "time_format", "time_zone")
                  if locale.get(k) != value[k]}
        if differ:
            raise RuntimeError("the profile was saved, but the page uses something else: " +
                               ", ".join(f"{k} {page!r} instead of {want!r}" for k, (want, page) in differ.items()))
        return {"profile": value, "page_locale": locale}

    @tool
    async def set_timezone(self, ctx: Session, zone: str):
        """Set Home Assistant's time zone. The container's own clock zone stays as it is.

        Args:
            zone: IANA name, e.g. Australia/Sydney
        """
        await ctx.ha.ws("config/core/update", time_zone=zone)
        return {"time_zone": zone, "container_tz": ctx.state.get("container_tz")}

    @tool
    async def get_sensors(self, ctx: Session):
        """Current state and attributes of every entity of the integration."""
        return await ctx.sensors()

    @tool
    async def view_card(self, ctx: Session, label: str = "card", expand: bool = True):
        """Open the test dashboard in a browser and return the text of each card, plus browser console errors. Also saves a screenshot.

        Args:
            label: short name for the screenshot
            expand: open every collapsed row of the card first (default true)
        """
        url = ctx.dashboard_url()
        if not url:
            raise RuntimeError("this integration has no test dashboard")
        tag = (ctx.plugin.card_tag or "ha-card").upper()
        page = await ctx.page()
        ctx.console.clear()
        await page.goto(url, wait_until="networkidle")
        await page.wait_for_timeout(1500)
        if expand and ctx.plugin.card_tag:
            # Rows open one at a time; re-query after each click because the card re-renders.
            for _ in range(30):
                if not await page.evaluate(EXPAND_ONE_JS, tag):
                    break
                await page.wait_for_timeout(150)
        texts = await page.evaluate(CARD_TEXT_JS, tag)
        result = {"cards": texts, "console_errors": list(ctx.console)}
        if ctx.out:
            ctx.shots += 1
            name = f"{ctx.shots:02d}-{re.sub(r'[^A-Za-z0-9]+', '-', label)[:40]}.png"
            await page.screenshot(path=ctx.out / name, full_page=True)
            result["screenshot"] = name
            digest = hashlib.sha1((ctx.out / name).read_bytes()).hexdigest()
            if digest in ctx.shot_hashes:
                # Same pixels as before: whatever changed since did not reach the page.
                result["same_as"] = ctx.shot_hashes[digest]
                result["note"] = (f"this screenshot is identical to {ctx.shot_hashes[digest]}; nothing you "
                                  "changed since then is visible on the dashboard")
            else:
                ctx.shot_hashes[digest] = name
        if not texts:
            result["note"] = f"no {tag.lower()} found on the page"
        return result

    @tool
    async def set_log_level(self, ctx: Session, level: Literal["debug", "info", "warning", "error"]):
        """Set the log level of the integration's own logger. Home Assistant logs only warnings and errors by default, so set debug or info before making the integration log what you want to read with read_log.

        Args:
            level: the lowest level to log from now on
        """
        name = f"custom_components.{ctx.cfg.domain}"
        await ctx.ha.rest("POST", "/api/services/logger/set_level", {name: level})
        return {"logger": name, "level": level}

    @tool
    async def read_log(self, ctx: Session, contains: str | None = None,
                       level: Literal["debug", "info", "warning", "error"] = "debug",
                       integration_only: bool = True, max_entries: int = 100):
        """Home Assistant log entries from this run, newest last, with tracebacks. Secrets are removed.

        Args:
            contains: only entries containing this text (case-insensitive)
            level: the lowest level to include
            integration_only: only entries from the integration's loggers (default true)
            max_entries: at most this many, the newest (default 100)
        """
        log = ANSI.sub("", stack.ha_logs(ctx.cfg, since=ctx.started))
        lowest = LEVELS.index(level.upper())
        prefix = f"custom_components.{ctx.cfg.domain}"
        entries, current = [], None
        for line in log.splitlines():
            match = LOG_ENTRY.match(line)
            if match:
                keep = LEVELS.index(match.group(1)) >= lowest and (
                    not integration_only or match.group(2).startswith(prefix))
                current = [line] if keep else None
                if keep:
                    entries.append(current)
            elif current is not None:
                current.append(line)  # traceback or a multi-line message
        texts = ["\n".join(e)[:3000] for e in entries]
        if contains:
            texts = [t for t in texts if contains.lower() in t.lower()]
        shown = texts[-max(1, min(int(max_entries), 500)):]  # models send absurd values (1e15)
        return {"entries": len(texts), "shown": len(shown),
                # The container's clock zone is set far from HA's on purpose (to catch host-clock bugs).
                "timestamps": f"in the container's clock zone ({ctx.state.get('container_tz') or 'unknown'}), "
                              "which differs from Home Assistant's time zone on purpose; that is not a bug",
                "log": ctx.scrubber.secrets_only("\n".join(shown)) or "(no matching entries)"}

    @tool
    async def refresh_and_settle(self, ctx: Session):
        """Make the integration fetch fresh data now and wait until its entities have settled."""
        return await ctx.refresh()

    @tool
    async def call_service(self, ctx: Session, domain: str, service: str, data: dict | None = None,
                           return_response: bool = False):
        """Call a Home Assistant service, e.g. one the integration registers, or homeassistant.update_entity. Returns its response data when return_response is true. If Home Assistant refuses the call, the error gives its reason and, for invalid data, the service's fields: correct the data from that instead of trying variations.

        Args:
            domain: the service's domain, e.g. the integration's domain
            service: the service name
            data: the service data, including entity_id or device_id targets (get_devices lists the integration's device ids)
            return_response: for services that return data; they must be called this way
        """
        services = {d["domain"]: d["services"] for d in await ctx.ha.rest("GET", "/api/services")}
        if domain not in services:
            raise ValueError(f"no service domain {domain!r}. Domains: {', '.join(sorted(services))}")
        if service not in services[domain]:
            raise ValueError(f"no service {domain}.{service}. Services in {domain}: "
                             f"{', '.join(sorted(services[domain]))}")
        # Over the websocket, as the frontend calls it: a refusal comes back with HA's reason
        # (the key that failed validation, the integration's own error). REST only says "400".
        try:
            result = await ctx.ha.ws("call_service", domain=domain, service=service, service_data=data or {},
                                     return_response=return_response)
        except CommandError as err:
            # The fields help when the data was wrong, not when the service itself failed.
            fields = (f". Fields of {domain}.{service}: {service_fields(services[domain][service])}"
                      if err.code == "invalid_format" else "")
            raise RuntimeError(f"{domain}.{service} was refused ({err.code}): {err.reason}{fields}") from err
        return {"called": f"{domain}.{service}", **({"response": (result or {}).get("response")}
                                                   if return_response else {})}

    @tool
    async def get_devices(self, ctx: Session):
        """The integration's devices: device_id, name, model and config entry. Use the device_id where a service asks for one."""
        entries = await ctx.ha.rest("GET", f"/api/config/config_entries/entry?domain={ctx.cfg.domain}")
        ids = {e["entry_id"] for e in entries}
        return [{"device_id": d["id"], "name": d.get("name_by_user") or d.get("name"), "model": d.get("model"),
                 "config_entry": next(e for e in d.get("config_entries") or [] if e in ids)}
                for d in await ctx.ha.ws("config/device_registry/list")
                if ids & set(d.get("config_entries") or [])]

    @tool
    async def add_automation(self, ctx: Session, automation: dict):
        """Create (or replace) an automation and load it, e.g. to fire on one of the integration's device triggers. Returns its entity_id; capture_events then shows when it ran (automation_triggered).

        Args:
            automation: the automation as in automations.yaml: id (optional), alias, triggers, conditions, actions
        """
        config = dict(automation)
        config.setdefault("id", f"qa_{int(time.time() * 1000)}")
        config.setdefault("alias", f"QA {config['id']}")
        await ctx.ha.rest("POST", f"/api/config/automation/config/{config['id']}", config)
        for _ in range(20):  # HA reloads automations after saving; wait for the entity
            await asyncio.sleep(0.5)
            for state in await ctx.ha.rest("GET", "/api/states"):
                if state["entity_id"].startswith("automation.") and state["attributes"].get("id") == config["id"]:
                    return {"id": config["id"], "entity_id": state["entity_id"], "state": state["state"]}
        raise RuntimeError(f"automation {config['id']} was saved but did not load; check its triggers and "
                           "actions with read_log(integration_only=false)")

    @tool
    async def capture_events(self, ctx: Session, since_seconds: float = 60, event_type: str | None = None,
                             include_state_changed: bool = False):
        """Home Assistant bus events fired recently (newest last, at most 100).

        Args:
            since_seconds: how far back to look
            event_type: only events of this type
            include_state_changed: state_changed events are left out unless true
        """
        events = ctx.ha.events_since(time.time() - since_seconds)
        if event_type:
            events = [e for e in events if e["event_type"] == event_type]
        elif not include_state_changed:
            events = [e for e in events if e["event_type"] != "state_changed"]
        return [{"event_type": e["event_type"], "time_fired": e["time_fired"], "data": e["data"]}
                for e in events[-100:]]

    @tool
    async def restart_ha(self, ctx: Session):
        """Restart Home Assistant and wait until it is running again. Use it to test restore and startup behaviour."""
        try:
            await ctx.ha.rest("POST", "/api/services/homeassistant/restart", {})
        except (RuntimeError, aiohttp.ClientError):
            pass  # the connection often drops as HA goes down
        await asyncio.sleep(8)
        await ctx.ha.wait_running()
        config = await ctx.ha.rest("GET", "/api/config")
        return {"state": config.get("state"), "version": config.get("version")}

    @tool
    async def reload_entry(self, ctx: Session):
        """Reload the integration's config entries, as Settings > Reload does."""
        entries = await ctx.ha.rest("GET", f"/api/config/config_entries/entry?domain={ctx.cfg.domain}")
        for entry in entries:
            await ctx.ha.rest("POST", f"/api/config/config_entries/entry/{entry['entry_id']}/reload")
        await asyncio.sleep(2)
        after = await ctx.ha.rest("GET", f"/api/config/config_entries/entry?domain={ctx.cfg.domain}")
        return [{"title": e.get("title"), "state": e.get("state")} for e in after]

    @tool(parameters=PLAN_PARAMETERS)
    async def plan(self, ctx: Session, behaviours=None, **_):
        """Write down the behaviours you will test and what each should do, before you test them. Call it right after read_change; call it again to add behaviours you think of later. What you expect cannot be changed once planned."""
        reports.add_planned(ctx.ledger, behaviours)
        ctx.save_ledger()
        return {"planned": [{"id": e["id"], "behaviour": e["behaviour"]} for e in ctx.ledger]}

    @tool
    async def record_result(self, ctx: Session, id: str, result: Literal["PASS", "FAIL", "UNSURE"], observed: str,
                            setup: str | None = None, repro: str | None = None, evidence: str | None = None):
        """Record the result of one planned behaviour as soon as you have tested it, before you move on to the next. FAIL when what you observed differs from what you planned to expect.

        Args:
            id: the behaviour's id from plan, e.g. B3
            result: PASS, FAIL or UNSURE
            observed: the exact strings you saw. For UNSURE, the values that disagree or why it cannot be decided
            setup: the data, time zone and profile in place
            repro: for FAIL, the exact data that reproduces it
            evidence: file name of the view_card screenshot that shows it, if there is one
        """
        entry = reports.record(ctx.ledger, id, result, observed, setup, repro, evidence, ctx.step, data=ctx.data)
        ctx.save_ledger()
        return {"recorded": entry["id"], "expected": entry["expected"], "observed": entry["observed"],
                "result": entry["result"], "still_to_test": [e["id"] for e in ctx.ledger if not e["result"]]}

    @tool(parameters=FINISH_PARAMETERS)
    async def finish(self, ctx: Session, summary=None, findings=None, not_tested=None, **_):
        """End the session. Results come from what you recorded with record_result; give only the summary, other findings and what you could not test."""
        ctx.final = reports.from_ledger(ctx.ledger, summary, findings, not_tested)
        return "report received"


ANSI = re.compile(r"\x1b\[[0-9;]*m")


class CoreChecks:
    """Checks the core runs after every agent session."""

    @check
    async def ha_log_errors(self, ctx: Session):
        """The integration logged no errors during the run, apart from those while a failure was forced on purpose."""
        log = ANSI.sub("", stack.ha_logs(ctx.cfg, since=ctx.started))
        found = safety.scan_log(log, ctx.cfg.domain)
        errors = list(zip(found["integration"], found["integration_lines"]))
        real = [e for e, line in errors if not ctx.is_expected(line)]
        expected = len(errors) - len(real)
        note = f"{expected} error(s) logged while a failure was forced on purpose were not counted."
        if real:
            first = ctx.scrubber.public(real[0])
            return f"{len(real)} error(s) from the integration. First:\n{first}" + (f"\n{note}" if expected else "")
        if expected:
            return {"passed": True, "detail": note}

    @check
    async def ha_log_secrets(self, ctx: Session):
        """No token, password or declared secret appears in the Home Assistant log."""
        log = stack.ha_logs(ctx.cfg)
        hits = safety.find_secrets(log, ctx.scrubber.secrets)
        if hits:
            kinds = sorted({h["kind"] for h in hits})
            return f"{len(hits)} log line(s) hold a secret ({', '.join(kinds)}); first at log line {hits[0]['line']}"

    @check
    async def egress_locked(self, ctx: Session):
        """Home Assistant cannot reach hosts outside the allowlist."""
        if not ctx.cfg.lockdown:
            return "egress lockdown is turned off in qa.toml"
        probe = ("import socket,sys\n"
                 "try:\n socket.create_connection(('1.1.1.1',443),timeout=4); print('open')\n"
                 "except OSError: print('blocked')")
        result = stack.ha_exec(ctx.cfg, "python3", "-c", probe)
        if "blocked" not in result.stdout:
            return f"the container reached 1.1.1.1:443 ({result.stdout.strip() or result.stderr.strip()[:200]})"

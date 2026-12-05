# Adding ha-agent-qa to an integration repo

This guide is written for an agent (or a person) who has been asked to set up ha-agent-qa in a Home Assistant custom integration's repo. Follow it top to bottom. Each stage ends with a check; do not start the next stage until the check passes.

You are building one folder, `tests/agent-qa/`, in the integration's repo. Nothing is copied from this repo: the core is installed as a command.

```text
tests/agent-qa/
  qa.toml              what the core needs to know about the integration
  qa_plugin.py         tools, checks and dashboard specific to the integration
  compose.fake.yml     the fake upstream (the service the integration talks to)
  fake_<name>/         the fake's code
  scenarios/           prepared data sets for the fake
  .work/               created by the core; ignores itself in git
```

A complete, working example is [`examples/parcel/tests/agent-qa/`](../examples/parcel/tests/agent-qa/). Read all of it before you write anything; most of what you need is a variation on it.

Terms used below:

- **Core**: this repo, the `ha-agent-qa` command.
- **Upstream**: whatever the integration fetches its data from (a cloud API, a device, a broker).
- **Fake**: a small server you write that stands in for the upstream and lets the test set its data.
- **Plugin**: `qa_plugin.py`, a Python class the core loads from the integration's repo.
- **Agent**: the model that `ha-agent-qa run` lets test a change. It can only call tools; it cannot run commands or edit code.
- **Check**: an assertion the core runs after the agent, with no model involved.

## 0. Rules for whoever follows this guide

- Work on a branch of the integration's repo. Do not change the integration's own code unless section 3.2 says there is no other way, and then keep the change minimal and say so in your report.
- Never put a real credential, a real account's data, a real order, address, name or tracking number into the fake, a scenario or `qa.toml`. Everything is invented.
- The stack is local and throwaway. `ha-agent-qa down` removes it. Run it before you finish unless you were asked to leave it up.
- `tests/agent-qa/` is not collected by pytest (no file is named `test_*.py`, and the hyphen stops it being imported as a package). If the repo lints `tests/`, exclude `tests/agent-qa/`, or the linter reports `ha_agent_qa` as an unresolved import.

## 1. Prerequisites

- Docker, running.
- [uv](https://docs.astral.sh/uv/).
- An OpenAI-compatible chat endpoint whose model supports tool calling. It is needed only from stage 7 on. Three environment variables configure it:

| Variable | Meaning |
|---|---|
| `AGENT_BASE_URL` | Required. For example `http://<host>:11434/v1` |
| `AGENT_MODEL` | Required. The model's name at that endpoint |
| `AGENT_API_KEY` | Optional bearer key |
| `AGENT_VISION=1` | Optional. Sends `view_card` screenshots to the model; vision models only |

### Installing the core

**Until `v0.1.0` is tagged and pushed** (the state when this guide was written), install from a local checkout of this repo. Editable mode means changes to the core take effect without reinstalling:

```bash
uv tool install --editable /path/to/ha-agent-qa
```

That gives a plain `ha-agent-qa` command. Without installing, prefix every command instead with `uvx --from /path/to/ha-agent-qa` (add `--reinstall` if the core changed and you still see old behaviour).

**After release:**

```bash
uv tool install git+https://github.com/jmdevita/ha-agent-qa@v0.1.0
```

Once, on each machine, download the browser that `view_card` uses:

```bash
ha-agent-qa install-browser
```

Every command is run from the integration's repo root, or with `--repo DIR`.

## 2. Survey the integration

Read these and write the answers down before you design anything.

1. **`custom_components/<domain>/manifest.json`**
   - `domain`: goes into `qa.toml`.
   - `requirements`: packages Home Assistant installs at startup. If one does not ship with Home Assistant, the container needs `pypi.org` and `files.pythonhosted.org` in `[egress] allow`.
   - `dependencies`: other Home Assistant integrations it needs (for example `mqtt`). These must be set up before the config entry is added.
   - `iot_class`: `*_polling` means the integration asks for data; `*_push` means data arrives by itself. This decides how "refresh" works (section 3.4).
2. **`config_flow.py`**: list every step a user goes through and the fields of each. One form, or several? OAuth? Does a step call the upstream to validate what was entered?
3. **How it reaches the upstream**: find every base URL and host name. Is the address a constant, an environment variable, or a field the user enters? List every path it requests; that list is the fake's job description.
4. **What it shows**: does the integration ship its own dashboard card (a JavaScript custom element, registered by the integration)? If not, do its README or examples use built-in cards?
5. **Entities and events**: which entities exist, which are disabled by default, and whether it fires events on Home Assistant's bus (device triggers usually mean it does).
6. **The default branch name.** `run` compares against `main` unless told otherwise with `--base`.

## 3. Decisions

Make these five decisions from the survey. Each one changes what you write.

### 3.1 Config flow: one step or several

`bootstrap` adds the config entry by calling the plugin's `add_entry`. The default does exactly this: start the flow, and if it is not finished, submit `[integration] entry` from `qa.toml` once. If the flow is then still not finished, it fails with `config flow did not finish`.

- **One form** (Parcel): put the answers in `qa.toml` and write no code.

  ```toml
  [integration]
  entry = { api_key = "fake-key", account_token = "" }
  ```

- **Several steps**: override `add_entry` in the plugin and submit each step yourself. Each response says which step comes next (`step_id`) and whether the flow is done (`type`).

  ```python
  async def add_entry(self, ctx):
      flow = await ctx.ha.rest("POST", "/api/config/config_entries/flow", {"handler": self.config.domain})
      for answers in (
          {"connection_mode": "proxy"},
          {"proxy_url": "http://fake-etsy:8000", "proxy_api_key": "fake-key", "hmac_secret": "fake-secret"},
      ):
          if flow.get("type") == "create_entry":
              break
          flow = await ctx.ha.rest("POST", f"/api/config/config_entries/flow/{flow['flow_id']}", answers)
      if flow.get("type") != "create_entry":
          raise RuntimeError(f"config flow stopped at step {flow.get('step_id')}: {flow.get('errors')}")
  ```

- **OAuth with a browser redirect**: this cannot be driven through the API. Look for another route through the flow (an API-key or proxy mode). If there is none, the integration needs a change before it can be tested this way; stop and report that.

### 3.2 Pointing the integration at the fake

Home Assistant runs on a network with no route out, so the integration must be given the fake's address. Inside that network the fake is reachable by its compose service name, for example `http://fake-parcel:8090`. In order of preference:

1. **A field in the config flow** (a host, a base URL, a proxy URL). Submit the fake's address as the answer. No code change.
2. **An environment variable the integration already reads.** Set it under `[ha.env]`. Parcel does this:

   ```toml
   [ha.env]
   PARCELAPP_API_BASE = "http://fake-parcel:8090"
   ```

3. **A small code change**: make the hardcoded base URL overridable by an environment variable, defaulting to the real one. This changes the integration, so do it only when 1 and 2 are impossible, keep it to a few lines, and report it.

Do not add the real upstream to `[egress] allow` to get around this. A test run must never reach a real account.

### 3.3 Dashboard

| The integration has | Write | Result |
|---|---|---|
| Its own card | `card_tag = "<the card's element name>"` and a `dashboard()` that uses `custom:<name>` | `view_card` returns the card's text, and first opens every collapsed row |
| No card, but entities worth seeing | a `dashboard()` of built-in cards (`entities`, `glance`, `markdown`, ...) and no `card_tag` | `view_card` returns the text of every card on the dashboard |
| Nothing visual to test | no `dashboard()` | The agent gets no `view_card` tool and works from `get_sensors` |

Limits to know:

- Row expansion clicks `[aria-expanded="false"]` elements inside the card's shadow root. A card that collapses rows differently needs its own `@tool`.
- If there is no `dashboard()`, the core removes any tool named `view_card`, including one the plugin defines. Give a plugin's own browser tool a different name.
- A card that is distributed separately from the integration (its own repo) is not installed by the core. Not verified: it could be placed under `www/` through `[ha] config_dir` and registered as a dashboard resource from the `on_bootstrap` hook.

### 3.4 Polling or push

The generic tool `refresh_and_settle`, and `ctx.refresh()` in your own tools, do this: call Home Assistant's `homeassistant.update_entity` service for the integration's enabled entities, then wait until the data has "settled", up to three attempts.

- **Polling integrations**: this works as is. Make "settled" exact by overriding two methods, as Parcel does: `before_refresh` records how many requests the fake has seen, and `is_settled` returns true once a new request for the data has arrived. Without them, the core treats the data as settled when two readings of the entity states, one second apart, are identical; that can return before a slow update lands.
- **Push integrations** (MQTT, webhooks, local push): `update_entity` does nothing useful. Your tools push the new data themselves and then wait. Leave `is_settled` at the default, or have it compare entity state with what you pushed.

**The plugin can import only the standard library and what the core installs**: `aiohttp`, `playwright` and `ha-testcontainer`. There is no MQTT client. To publish a message from a tool, either call Home Assistant's own service:

```python
await ctx.ha.rest("POST", "/api/services/mqtt/publish", {"topic": "bedjet/status", "payload": "..."})
```

or give your simulator container a small HTTP admin endpoint and call it with `ctx.fetch`. For an MQTT integration, the compose file runs the broker (and usually a device simulator), and Home Assistant's `mqtt` integration must be configured before your entry is added: through seed files in `[ha] config_dir`, or at the start of your `add_entry`. None of the MQTT route has been run yet; treat it as a design, and verify each step.

Keep the plugin in one file. It is loaded by path, so `import` of a sibling file in `tests/agent-qa/` fails unless the plugin adds its own folder to `sys.path`.

### 3.5 Egress allowlist

Default: `allow = []`. Add a host only when Home Assistant itself must reach it for the test to work, typically `pypi.org` and `files.pythonhosted.org` for a requirement that does not ship with Home Assistant. Entries are `host` or `host:port` (default 443). Each host's address is looked up once, at `up`.

Your own compose services keep their normal network too, so a fake can reach the internet if it must. Home Assistant cannot.

## 4. Build order

### Stage 1: the fake

Write the fake first and test it alone, without Home Assistant.

A good fake:

- **Serves exactly the paths the integration requests**, in the upstream's response shape, including the error shape. Reject what the real one rejects (a missing key gets a 401), so the integration's auth code is exercised.
- **Has admin endpoints under a prefix the real API does not use** (Parcel uses `/_admin`):
  - replace all data (`POST /_admin/deliveries`);
  - read back the data as served (`GET /_admin/deliveries`);
  - list prepared scenarios and load one (`GET /_admin/scenarios`, `POST /_admin/scenario/<name>`);
  - list the requests the integration made (`GET /_admin/requests`): `is_settled` needs it, and it lets a check prove what was sent;
  - make every call fail with a chosen status (`POST /_admin/fail`), to test error handling.
- **Understands relative date tokens**, so scenarios stay valid on any day. Parcel's fake replaces `{{now-3d|%d.%m.%Y %H:%M}}` (units `m`, `h`, `d`; a strftime format after the bar) when data is loaded.
- **Starts with a default scenario loaded**, so `bootstrap` finds data.
- **Uses only the standard library**, so it runs in a stock `python:3.13-slim` image with no build step.
- **Holds no real data.**

Copy [`fake_parcel/server.py`](../examples/parcel/tests/agent-qa/fake_parcel/server.py) and change the API section; the admin section, the token rendering and the request log carry over.

The compose file:

```yaml
services:
  fake-parcel:                       # this name is the host name Home Assistant uses
    image: python:3.13-slim
    command: ["python", "/app/fake_parcel/server.py"]
    ports:
      - "127.0.0.1:${FAKE_PARCEL_PORT:-18090}:8090"   # for the plugin, which runs on the host
    volumes:
      - ./fake_parcel:/app/fake_parcel:ro             # relative to the compose file
      - ./scenarios:/app/scenarios:ro
```

Publish on `127.0.0.1` only. Pick a host port that other stacks on the machine do not use.

**Check:** run the fake directly with `python3`, load a scenario through the admin endpoint, request the data the way the integration would, and confirm the request appears in the request list.

### Stage 2: `qa.toml`

Start from [the Parcel one](../examples/parcel/tests/agent-qa/qa.toml). Paths are relative to the repo root. `${VAR}` and `${VAR:-default}` are filled from the host environment in `[ha.env]` and `[services.urls]` only.

| Section | Key | Meaning |
|---|---|---|
| `[integration]` | `domain` | Required |
| | `path` | Default `custom_components/<domain>`. Must contain `manifest.json` |
| | `entry` | Answers for a one-step config flow (section 3.1) |
| `[ha]` | `version` | Image tag, default `stable`. `HA_AGENT_QA_HA_VERSION` overrides |
| | `port` | Home Assistant on `127.0.0.1`, default `8124`. `HA_AGENT_QA_PORT` overrides. Two stacks on one machine need different ports |
| | `time_zone`, `country`, `currency`, `unit_system` | Applied at `bootstrap`. Defaults `UTC`, `US`, `USD`, `metric` |
| | `container_tz` | Default `auto`: the container's clock zone is set far from `time_zone`, so code that reads the host clock shows a wrong date. Leave it |
| | `config_dir` | Optional folder copied into Home Assistant's `/config`. A `configuration.yaml` in it replaces the core's, so include `default_config:` and a `logger:` entry that sets `custom_components.<domain>: debug` |
| `[ha.env]` | any | Environment variables for the Home Assistant container |
| `[services]` | `compose` | The compose file |
| `[services.urls]` | any name | Host-side URLs for the plugin, read with `ctx.url("<name>")` |
| `[egress]` | `lockdown`, `allow` | Section 3.5. Leave `lockdown` on |
| `[plugin]` | `module` | Path to the plugin file. Omit the whole section to use the defaults with no plugin |
| | `class` | Only if the file has several `Plugin` subclasses |
| `[agent]` | `watch` | Paths of the diff the agent is shown. Default: the integration's folder. Add `README.md` if behaviour is documented there |
| | `max_steps` | Default 40 |
| | `notes`, `scenarios` | Section 5 |
| `[safety]` | `secret_env` | Names of host environment variables whose values must never be published |
| | `scrub` | Extra regular expressions removed from the PR comment |

### Stage 3: `up` and `bootstrap`

```bash
ha-agent-qa up
```

```bash
ha-agent-qa bootstrap
```

`up` creates the network, starts the compose services and Home Assistant (with the integration's folder mounted read-only), completes onboarding and saves a token in `tests/agent-qa/.work/state.json`. `bootstrap` sets the zone and units, adds the config entry, enables entities that are disabled by default, and creates the dashboard if the plugin has one. Both can be run again safely: `up` does nothing if the stack is running, and `bootstrap` adds the entry only if there is none and re-saves the dashboard.

What needs what:

| You changed | Do |
|---|---|
| `qa.toml` `[ha]`, `[ha.env]`, `[egress]`, the compose file, the fake's code | `down`, then `up` and `bootstrap` |
| The integration's Python code | Restart Home Assistant (`down`/`up`, or the `restart_ha` tool) |
| `dashboard()` | `bootstrap` |
| Plugin tools, checks, notes | Nothing; the plugin is loaded on every command |

**Check:** `bootstrap` prints `Added the <domain> config entry`. Then confirm the integration's entities exist and hold the default scenario's data. The token and URL are in `state.json`; ask Home Assistant's API for `/api/states` and look for your entities, or open the printed dashboard URL and log in as user `qa` with the password from `state.json`. Also confirm the fake's request list shows the integration's calls.

### Stage 4: the plugin

```python
from ha_agent_qa import Plugin, check, tool


class EtsyPlugin(Plugin):
    def prompt_notes(self) -> str:
        return NOTES

    async def before_refresh(self, ctx):
        return len(await ctx.fetch("GET", f"{ctx.url('fake')}/_admin/requests"))

    async def is_settled(self, ctx, marker) -> bool:
        requests = await ctx.fetch("GET", f"{ctx.url('fake')}/_admin/requests")
        return any("/receipts" in r["path"] for r in requests[marker:])

    @tool
    async def load_scenario(self, ctx, name: str):
        """Replace the shop's data with a prepared scenario and refresh Home Assistant.

        Args:
            name: a name from list_scenarios
        """
        result = await ctx.fetch("POST", f"{ctx.url('fake')}/_admin/scenario/{name}")
        await ctx.refresh()
        return result

    @check
    async def sensors_available(self, ctx):
        """No sensor of the integration is unavailable at the end of the run."""
        bad = [s["entity_id"] for s in await ctx.sensors() if s["state"] == "unavailable"]
        assert not bad, f"unavailable: {', '.join(bad)}"
```

**Tools** (`@tool`):

- An `async` method `(self, ctx, ...)`. The model sees the method name, the docstring's first paragraph as the description, and a Google-style `Args:` section as the parameter descriptions.
- Supported type hints: `str`, `int`, `float`, `bool`, `list[...]`, `dict`, `Literal[...]`, `X | None`. A parameter with a default, or typed `| None`, is optional.
- Return a string or anything JSON can hold. The model sees at most 30,000 characters of one result.
- An exception is not fatal: the model receives `{"error": "..."}` and carries on. Raise with a message the model can act on.
- A plugin tool with the same name as a generic tool replaces it.
- Write the tools a tester would want: list scenarios, load a scenario, replace the data with data of the agent's own, make the upstream fail. Have data-changing tools call `ctx.refresh()` themselves, and say so in the docstring, so the agent does not have to remember.

The generic tools every integration already has: `read_change`, `set_profile` (the test user's language, date and time format), `set_timezone`, `get_sensors`, `view_card`, `refresh_and_settle`, `capture_events`, `restart_ha`, `reload_entry`, `finish`. Do not rewrite them.

**Checks** (`@check`):

- An `async` method `(self, ctx)`. The docstring is the row's label in the PR comment; write it as the statement that should be true.
- Pass by returning nothing. Fail with `assert` or by returning a message. Any other exception is reported as `error`, meaning the check is broken, not that it failed.
- Checks run once, after the agent, against whatever state the agent left. Check invariants that hold for any data: no entity `unavailable`, no entity state that is a raw placeholder, the fake saw no request without credentials.
- Three checks always run: `ha_log_errors` (the integration logged an error, or an error's traceback runs through it, during the run), `ha_log_secrets`, and `egress_locked`.

**`ctx`**, the object passed to every tool, check and hook:

| | |
|---|---|
| `ctx.ha.rest(method, path, body)` | Home Assistant's REST API, authenticated |
| `ctx.ha.ws(type, **payload)` | Home Assistant's WebSocket API |
| `ctx.url(name)` | A URL from `[services.urls]` |
| `ctx.fetch(method, url, body)` | A JSON request to one of your services; raises on status 400 and above |
| `ctx.entities()` | The integration's entity registry entries |
| `ctx.sensors()` | Entity id, state and attributes of each of the integration's entities |
| `ctx.refresh()` | Section 3.4. Raises if the integration has no enabled entities |
| `ctx.cfg`, `ctx.state` | The loaded `qa.toml`, and the stack's state |

**Other overrides:** `comment_sections(records)` adds collapsed sections to the PR comment (Parcel lists the test data the agent used); `scrub(text)` removes integration-specific private data from anything published; `on_up`, `on_bootstrap`, `on_run_start`, `on_run_end`, `on_down` are hooks.

**Check:** there is no command that calls one tool. Verify the plugin in two steps. First, `ha-agent-qa bootstrap` again: it loads the plugin, so an import or syntax error shows here. Second, call each admin endpoint your tools use with `curl` against the fake's host port and confirm Home Assistant's entities follow after a refresh. The tools themselves are proven in stage 6.

### Stage 5: the dashboard

If section 3.3 gave you a dashboard, return its Lovelace config from `dashboard()`. The first view needs a `path`:

```python
def dashboard(self) -> dict:
    return {"views": [{"title": "Shop", "path": "shop", "cards": [
        {"type": "entities", "entities": ["sensor.my_shop_pending_orders"]},
    ]}]}
```

**Check:** run `bootstrap`, open the printed dashboard URL, and confirm every card renders with data and none shows "Entity not found" or "Custom element doesn't exist".

### Stage 6: the first run

Section 5 first: write `[agent] scenarios` and `prompt_notes`. Then make a real change to test. The best first run is a recent, already-merged pull request whose behaviour you know: check out its branch (or recreate its diff on a branch), and save its title and description as the brief.

```bash
ha-agent-qa run --brief brief.md --base main
```

`--base` is the branch the change is compared against; the agent sees `git diff <base>...HEAD`, limited to the `watch` paths. The command prints one line per tool call, then `RUN_DIR=<path>`. The run folder holds `report.md`, `transcript.jsonl`, `checks.json`, `meta.json` and the screenshots. `--headed` shows the browser. `run` exits 0 whatever the checks say unless you add `--strict-checks`.

**Check**, by reading the run folder, not the summary line:

- `transcript.jsonl`: every tool was called at least once and none returned `{"error": ...}` every time. A tool that always errors is a bug in the plugin or the core, not in the change.
- `report.md`: the "Observed" column quotes strings that appear in the transcript's tool results. Rows marked PASS were observed, not assumed. The behaviours tested match the brief.
- `checks.json`: every status is `pass`. An `error` status means a check is broken.
- The agent finished before the step limit. If the report says `No report`, it ran out of steps: shorten tool results, improve `prompt_notes`, or raise `max_steps`.

The pass/fail counts are the model's own claims, taken from the last cell of each table row in its report. Only the checks are deterministic.

### Stage 7: comment and leak-check

```bash
ha-agent-qa comment tests/agent-qa/.work/runs/<timestamp> > comment.md
```

```bash
ha-agent-qa leak-check tests/agent-qa/.work/runs/<timestamp> comment.md
```

`comment` prints the PR comment; nothing is posted. `leak-check` fails if the test token or password, the model's URL or key, a `secret_env` value, or a token-shaped string is in any of the files. Run both with the same `AGENT_*` variables set as for `run`, so their values are known and searched for.

**Check:** read `comment.md` as a stranger would. It must contain no real name, address, account id, host name or key. Add a `[safety] scrub` pattern or a `scrub()` override for anything integration-specific that got through. `leak-check` prints `No secrets found`.

Then remove the stack:

```bash
ha-agent-qa down
```

### Stage 8: CI

Do this only when asked; it changes repository settings and needs the maintainer.

1. Copy [`examples/parcel/.github/workflows/agent-qa.yml`](../examples/parcel/.github/workflows/agent-qa.yml) to `.github/workflows/agent-qa.yml` and change the `paths` filter to the integration's folder. Pin `uses:` and `core_ref` to the same release tag or commit.
2. The maintainer creates a GitHub Environment named `agent-qa` with required reviewers, and in it the secrets `AGENT_BASE_URL` and `AGENT_API_KEY` and the variable `AGENT_MODEL`.
3. The maintainer allows `pull_request_target` for the repo.

Things that will surprise you:

- CI takes `tests/agent-qa/` from the pull request's **base branch**. A pull request that adds or changes `tests/agent-qa/` is not tested with its own version; the folder must be merged first.
- The core's repo must be public and the tag must exist before a public repo can call the workflow.
- The workflow had not been run on GitHub when this guide was written. See "CI" in the [README](../README.md) for the trust model before changing anything in it.

## 5. Writing `scenarios` and `prompt_notes`

The agent's instructions are built from four parts, in this order: the core's fixed prompt (read the change, test each behaviour, try three locale combinations when dates or numbers are involved, report in a table), the plugin's `prompt_notes()`, `[agent] notes`, and `[agent] scenarios`.

**`prompt_notes()`** is what a new tester would need to be told about the fake and the data. Keep it under a screen. Include:

- which tools set the data, and that they refresh Home Assistant;
- the shape of one data item, with every field the integration reads, and the meaning of coded values;
- the relative date token syntax;
- anything about the card or entities that is not obvious from their text.

Do not describe the change under test or expected results; the agent gets those from the brief and the diff.

**`[agent] scenarios`** is a list of situations worth covering whenever they apply to the change. The agent is told to cover them "where they apply", so they are prompts, not a fixed test list. Write situations, not steps:

```toml
scenarios = [
    "no orders at all",
    "an order placed today, yesterday and tomorrow in HA's time zone",
    "the upstream returns 429 and then recovers",
]
```

Good ones come from the integration's bug history: empty data, boundaries of "today", a value the upstream sometimes omits, more items than one page, an upstream error followed by recovery.

**Prepared scenario files** (`scenarios/*.json`) are different: they are data the agent can load by name. Provide `default` (ordinary data), `empty`, and one per area that is tedious to build by hand. Put a `description` in each file.

## 6. Common failures

| Symptom | Cause and fix |
|---|---|
| `tests/agent-qa/qa.toml not found` | Wrong directory. Run from the repo root or pass `--repo` |
| `no manifest.json in ...` | `[integration] path` or `domain` is wrong |
| `No stack state ... Run ha-agent-qa up first` | The stack is not up, or `down` was run |
| `docker network create failed` or a port is in use | Another stack uses the same port; change `[ha] port` or the fake's host port, then `down` and `up` |
| `[plugin] module not found` / `expected one Plugin subclass` | Path in `[plugin] module` is relative to the repo root; set `class` if the file has several subclasses |
| `config flow did not finish: {...}` | The printed flow shows the next `step_id` and any `errors`. A multi-step flow needs `add_entry` (3.1); an `errors` entry usually means the integration could not reach or authenticate with the fake |
| Config flow says it cannot connect | Home Assistant cannot reach the address. Use the compose service name and the container port (`http://fake-parcel:8090`), not `127.0.0.1` or the host port |
| Plugin gets connection refused | The plugin runs on the host: it needs the published host port in `[services.urls]`, not the service name |
| `no enabled <domain> entities` from a refresh | The entry was not added or created no entities; run `bootstrap` and read Home Assistant's log (`docker logs <domain>-qa-homeassistant`) |
| `the integration did not settle after 3 refresh attempts` | `is_settled` never returned true: the path it looks for is wrong, or the integration did not request data. For a push integration, see 3.4 |
| Home Assistant fails to install a requirement at startup | Add `pypi.org` and `files.pythonhosted.org` to `[egress] allow`, then `down` and `up` |
| `git diff failed` in `read_change` | `--base` names a branch that does not exist locally, or the code is not a git checkout (pass `--diff FILE`) |
| `model endpoint returned 4xx` | Wrong `AGENT_BASE_URL` (it must end in `/v1`), model name or key; or the model does not support tools |
| `view_card` returns `no <tag> found on the page` | `card_tag` does not match the element name, the card's JavaScript is not loaded, or the dashboard has no such card |
| `view_card` fails to launch a browser | Run `ha-agent-qa install-browser` |
| `ha_log_errors` fails after an error scenario | The integration logged at ERROR while the fake was failing. Decide whether that is a real finding (an expected upstream failure should usually be a warning) before changing anything |
| `egress_locked` fails | `[egress] lockdown` is off, or the container really can reach the internet. Do not turn the check off |
| Old behaviour after changing the integration's code | Home Assistant has the old code loaded; restart it |

## 7. Definition of done

- [ ] `tests/agent-qa/` holds `qa.toml`, the plugin, the compose file, the fake and at least the `default` and `empty` scenarios, and contains no real data or credentials.
- [ ] From a clean state, `up` then `bootstrap` succeed without manual steps, and the integration's entities show the default scenario's data.
- [ ] `[egress] allow` is empty, or each entry has a comment saying why it is needed.
- [ ] The plugin has tools to load a scenario and to set custom data, an exact `is_settled` (polling integrations), and at least one check of its own.
- [ ] One full `run` against a known change finished with a report; every tool worked at least once; all checks pass; you read the transcript and the report's observations match it.
- [ ] `comment` output reads cleanly and `leak-check` prints `No secrets found`.
- [ ] The repo's own test suite and linter still pass.
- [ ] `down` was run.
- [ ] Your report lists: the files added, any change made to the integration's code and why, every decision from section 3, anything you could not verify, and whether CI (stage 8) was set up.

## Appendix: notes for `etsy-shop-ha-integration`

From reading the repo (domain `etsyapp`); nothing here has been run.

- **Use proxy mode.** The config flow starts at a `connection_mode` step. `direct` leads to OAuth with a browser redirect and to requests against the constant `ETSY_API_BASE` (`https://openapi.etsy.com/v3/application` in `const.py`) and `https://api.etsy.com/v3/public/oauth/token`; neither can be pointed at a fake without a code change. `proxy` asks for `proxy_url`, `proxy_api_key` and `hmac_secret`, so the fake plays the proxy and the integration needs no change. Direct mode stays untested by this setup; say so in the report.
- **`add_entry` needs three submissions** (the example in 3.1 is this flow): start the flow, answer `connection_mode` with `proxy`, answer `proxy_config`. The `proxy_config` step calls `GET /api/v1/shops` on the fake and accepts a JSON list. If the list has exactly one shop, the flow creates the entry there; with several it shows a `proxy_shop_selection` step, so have the fake serve one shop. Use `http://`: the flow does not follow redirects.
- **The fake's API surface**, from `coordinator.py`, all under `/api/v1`: `/shops`, `/shops/{shop_id}`, `/shops/{shop_id}/listings/active`, `/shops/{shop_id}/transactions`, `/shops/{shop_id}/receipts`, `/shops/{shop_id}/receipts/{receipt_id}/payments`. Read each `_fetch_*_proxy` method for the query parameters and the response shape it expects before writing the fake.
- **HMAC.** Requests carry `Authorization: Bearer <key>`, `X-HA-Signature` and `X-HA-Timestamp`. The signature is base64 HMAC-SHA256 over `METHOD|PATH|TIMESTAMP|API_KEY|BODY` (`hmac_client.py`). The fake should verify it with the same test secret and answer 401 otherwise; that makes the signing code part of what is tested, and gives a check ("the fake rejected no request").
- **No custom card.** The repo's `examples/` and `docs/` use built-in cards. Build `dashboard()` from those with the integration's entities and leave `card_tag` unset, or start with no dashboard.
- **Polling.** The coordinator updates every 300 seconds, so tools must call `ctx.refresh()`; write `is_settled` against the fake's request list as in stage 4.
- **Events.** The integration has device triggers, so it fires bus events (for example on a new order). Tell the agent in `prompt_notes` which event types exist; it reads them with `capture_events`.
- **Requirements.** `requests` and `python-dateutil` are expected to ship with Home Assistant, so start with `allow = []` and add PyPI only if startup shows a failed install.
- **Branches.** The local checkout is on `beta` and has a `main`. Ask which one pull requests target and pass it as `--base`.
- **Scenario ideas:** no orders; one new order arriving between two refreshes; several pending orders; an order with variations; a shop in a currency other than `[ha] currency`; the proxy answering 401, 429 and 500 and then recovering.
- **Data.** Invent every shop name, buyer name, address and order id. Do not copy from the real proxy's database or logs.

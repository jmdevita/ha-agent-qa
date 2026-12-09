# Adding ha-agent-qa to an integration repo

For an agent (or a person) asked to set up ha-agent-qa in a Home Assistant custom integration's repo. Follow it top to bottom; each stage ends with a check, and the next stage waits until it passes. The [README](../README.md) is the reference for `qa.toml`, the plugin API and the commands. This guide covers what the README doesn't: how to decide and build the repo's part.

You are building one folder in the integration's repo. The core is installed as a command and never copied. A complete, working example is [`examples/parcel/tests/agent-qa/`](../examples/parcel/tests/agent-qa/): read all of it first.

```text
tests/agent-qa/
  qa.toml              what the core needs to know about the integration
  qa_plugin.py         tools, checks and dashboard specific to the integration
  compose.fake.yml     the fake upstream: a stand-in for the service the integration talks to
  fake_<name>/         the fake's code
  scenarios/           prepared data sets for the fake
```

## 0. Rules

- Work on a branch. Do not change the integration's code unless section 2.2 leaves no other way; then keep it minimal and report it.
- Everything in the fake, the scenarios and `qa.toml` is invented: no real credential, account, address, name or tracking number.
- Run `ha-agent-qa down` before you finish unless asked to leave the stack up.
- Install the core and its browser as in the README's [Quick start](../README.md#quick-start). To try unreleased changes, install from a local checkout instead: `uv tool install --editable /path/to/ha-agent-qa`.

## 1. Survey the integration

Write these answers down before designing anything.

1. **`manifest.json`**: the `domain`; `requirements` (a package that doesn't ship with Home Assistant needs `pypi.org` and `files.pythonhosted.org` in `[egress] allow`); `dependencies` (for example `mqtt`, which must be set up before the entry); `iot_class` (polling or push, see 2.4).
2. **`config_flow.py`**: every step and its fields. One form or several? OAuth? Does a step call the upstream to validate?
3. **How it reaches the upstream**: every base URL and host; whether each is a constant, an environment variable or a config-flow field; every path it requests. That list is the fake's job description.
4. **What it shows**: its own dashboard card (a custom element it registers), or built-in cards only.
5. **Entities and events**: which exist, which are disabled by default, and whether it fires bus events.
6. **The default branch name**, for `run --base`.

## 2. Decisions

### 2.1 Config flow

- **One form** (Parcel): put the answers in `[integration] entry` and write no code.
- **Several steps**: override `add_entry` and submit each step; each response gives the next `step_id` and whether the flow is done (`type == "create_entry"`).

  ```python
  async def add_entry(self, ctx):
      flow = await ctx.ha.rest("POST", "/api/config/config_entries/flow", {"handler": self.config.domain})
      for answers in ({"mode": "api_key"}, {"base_url": "http://fake-upstream:8000", "api_key": "fake-key"}):
          if flow.get("type") == "create_entry":
              break
          flow = await ctx.ha.rest("POST", f"/api/config/config_entries/flow/{flow['flow_id']}", answers)
      if flow.get("type") != "create_entry":
          raise RuntimeError(f"config flow stopped at step {flow.get('step_id')}: {flow.get('errors')}")
  ```

- **OAuth with a browser redirect** can't be driven through the API. Look for another route (an API-key or proxy mode); if there is none, stop and report that the integration needs a change first.

### 2.2 Pointing the integration at the fake

Home Assistant has no route out, so the integration must be given the fake's address: its compose service name and container port, for example `http://fake-parcel:8090`. In order of preference:

1. a config-flow field (host, base URL, proxy);
2. an environment variable the integration already reads, set under `[ha.env]`;
3. a few lines making the hardcoded base URL overridable by an environment variable, defaulting to the real one, then set under `[ha.env]`. Only when 1 and 2 are impossible; report it.

Parcel needs option 3: its base URLs are constants, so `const.py` reads `PARCELAPP_API_BASE` and `PARCELAPP_WEB_BASE` (falling back to the real hosts) and `services.py` builds its URLs from them. The example's `[ha.env]` does nothing without that change. Check for an override in the integration's default branch, not in an old branch or PR: a missing one shows up as a config flow that cannot connect.

Never add the real upstream to `[egress] allow` to get around this.

### 2.3 Dashboard

| The integration has | Write | Result |
|---|---|---|
| Its own card | `card_tag` and a `dashboard()` using `custom:<name>` | `view_card` opens collapsed rows and returns the card's text |
| No card, entities worth seeing | a `dashboard()` of built-in cards, no `card_tag` | `view_card` returns every card's text |
| Nothing visual | no `dashboard()` | no `view_card` tool; the agent uses `get_sensors` |

Row expansion clicks `[aria-expanded="false"]` inside the card's shadow root; on a card built differently the agent opens rows itself with `read_page` and `click`. The agent can also replace the dashboard's cards (`set_dashboard`) and operate any page, so the prepared dashboard only needs the cards worth seeing by default, not one per option. A card distributed separately from the integration is not installed by the core.

### 2.4 Polling or push

`refresh_and_settle` and `ctx.refresh()` call `homeassistant.update_entity`, then wait until the data has settled.

- **Polling**: override `before_refresh` and `is_settled` so "settled" means the fake saw a new request, as Parcel does. The default (entity states unchanged for a second) can return before a slow update lands.
- **Push** (MQTT, webhooks): your tools push the data, then wait. The plugin can import only the standard library, `aiohttp`, `playwright` and `ha-testcontainer`, so publish through Home Assistant's `mqtt.publish` service with `ctx.ha.rest`, or give the simulator an HTTP admin endpoint. The MQTT route has not been run yet; verify each step.

Keep the plugin in one file: it is loaded by path, so importing a sibling file fails.

### 2.5 Egress

Default `allow = []`. Add a host only when Home Assistant itself must reach it, and comment why.

## 3. Build order

### Stage 1: the fake

Write it first and test it without Home Assistant. Copy [`fake_parcel/server.py`](../examples/parcel/tests/agent-qa/fake_parcel/server.py) and replace its API section; the admin section, token rendering and request log carry over. A good fake:

- serves exactly the paths the integration requests, in the upstream's shapes, errors included (a missing key gets a 401);
- has admin endpoints under a prefix the real API doesn't use: replace the data, read it back as served, list and load scenarios, list the requests received (`is_settled` needs this), and make every call fail with a chosen status;
- understands relative date tokens such as `{{now-3d|%d.%m.%Y %H:%M}}`, so scenarios stay valid on any day;
- starts with a `default` scenario, uses only the standard library, and holds no real data.

In `compose.fake.yml`, the service name is the host name Home Assistant uses, and the port is published on `127.0.0.1` only, on a host port nothing else uses.

**Check:** run the fake with `python3`, load a scenario through the admin endpoint, request data as the integration would, and see the request in the request list.

### Stage 2: `qa.toml`, `up`, `bootstrap`

Start from [Parcel's `qa.toml`](../examples/parcel/tests/agent-qa/qa.toml); every key is in the README's [qa.toml](../README.md#qatoml) section. Then run `ha-agent-qa up` and `ha-agent-qa bootstrap`. Both are safe to repeat.

| You changed | Do |
|---|---|
| `[ha]`, `[ha.env]`, `[egress]`, the compose file, the fake | `down`, `up`, `bootstrap` |
| The integration's Python code | restart Home Assistant (`down`/`up`) |
| `dashboard()` | `bootstrap` |
| Plugin tools, checks, notes | nothing |

**Check:** `bootstrap` prints `Added the <domain> config entry`; the integration's entities hold the default scenario's data (`/api/states` with the token in `tests/agent-qa/.work/state.json`, or the printed dashboard as user `qa`); the fake's request list shows the integration's calls.

### Stage 3: the plugin and dashboard

Follow the README's [Plugin](../README.md#plugin) section. What makes a plugin good:

- **Tools a tester would want**: list scenarios, load one, set custom data, make the upstream fail. Data-changing tools call `ctx.refresh()` themselves and say so in the docstring. Raise errors with messages the model can act on.
- **Checks that hold for any data**: no entity `unavailable`, no raw placeholder as a state, no request to the fake without credentials. They run once, after the agent.
- **No rewrites of the generic tools.**

**Check:** run `bootstrap` again (it loads the plugin, so import errors show), call each admin endpoint your tools use with `curl`, and confirm the entities follow after a refresh. If there is a dashboard, open it: every card renders, with no "Entity not found" or "Custom element doesn't exist".

### Stage 4: the first run

Write `[agent] scenarios` and `prompt_notes` (section 4) first. The best first change is a recent merged pull request whose behaviour you know: recreate it on a branch and save its title and description as the brief.

```bash
ha-agent-qa run --brief brief.md --base main
```

**Check**, by reading the run folder rather than the summary line:

- `transcript.jsonl`: every tool worked at least once. A tool that always errors is a plugin or core bug.
- `report.md`: each result's "observed" quotes strings from the transcript's tool results, and the behaviours match the brief.
- `checks.json`: every status is `pass`; `error` means a check is broken.
- "Could not test" with "Planned, but no result was recorded" means the agent ran out of steps: shorten tool results, sharpen `prompt_notes`, or raise `max_steps`.

### Stage 5: comment and leak-check

Run `comment` and `leak-check` on the run folder, with the same `AGENT_*` variables set as for `run`.

**Check:** read `comment.md` as a stranger would. Nothing real (name, address, account id, host, key) appears; add a `[safety] scrub` pattern or a `scrub()` override for anything that does. `leak-check` prints `No secrets found`. Then `ha-agent-qa down`.

### Stage 6: CI

Only when asked. The README's [CI](../README.md#ci) section explains the design; the setup is three pieces, and the first two are the maintainer's, since they change repo settings and hold the model's key:

1. **Environment, secrets and variable** (maintainer): from a checkout of ha-agent-qa, `docs/ci/setup-repo.sh OWNER/REPO`. It creates the `agent-qa` Environment (the maintainer as required reviewer, the default branch only) and asks for `AGENT_BASE_URL`, `AGENT_API_KEY` and `AGENT_MODEL` without echoing them.
2. **Actions policy** (maintainer): in the repo's Settings > Actions > Policies, New policy > Import a ruleset, and pick [`ci/agent-qa-actions-policy.json`](ci/agent-qa-actions-policy.json). It allows `pull_request_target` for `.github/workflows/agent-qa.yml` only. GitHub has no API for this step.
3. **Caller workflow** (you): copy [Parcel's](../examples/parcel/.github/workflows/agent-qa.yml) to `.github/workflows/agent-qa.yml`, change the `paths` filter to the integration's folder, and pin `uses: …@<tag>` and `core_ref: <tag>` to the same release.

CI takes the workflow and `tests/agent-qa/` from the default branch, so nothing runs until they are merged there. The first real run is then a small PR off the default branch that touches the integration's code: it waits at "Waiting for review" until the maintainer approves it from the PR page.

## 4. `scenarios` and `prompt_notes`

The agent's instructions are the core's fixed prompt, then `prompt_notes()`, `[agent] notes` and `[agent] scenarios`.

- **`prompt_notes()`**: what a new tester needs about the fake and the data, under a screen. Include which tools set data (and that they refresh), the shape of one item with coded values explained, the date token syntax, and anything about the card that isn't obvious. Not the change under test.
- **`[agent] scenarios`**: situations, not steps, covered where they apply. The best come from the bug history: empty data, the edges of "today", a value the upstream sometimes omits, more items than one page, an error followed by recovery.
- **`scenarios/*.json`**: data the agent can load by name. Provide `default`, `empty`, and one per area that is tedious to build by hand, each with a `description`.

## 5. Common failures

| Symptom | Cause and fix |
|---|---|
| `qa.toml not found` | Run from the repo root or pass `--repo` |
| `no manifest.json in ...` | `[integration] path` or `domain` is wrong |
| A port is in use | Change `[ha] port` or the fake's host port, then `down` and `up` |
| `config flow did not finish: {...}` | It shows the next `step_id` and `errors`: a multi-step flow (2.1), or the integration can't reach the fake |
| Config flow can't connect | Use the service name and container port, not `127.0.0.1` |
| Plugin gets connection refused | The plugin runs on the host: `[services.urls]` needs the published host port |
| `no enabled <domain> entities` | The entry made no entities; read `docker logs <domain>-qa-homeassistant` |
| `did not settle after 3 refresh attempts` | `is_settled` looks for the wrong path, or the integration didn't request data; for push see 2.4 |
| A requirement fails to install | Add `pypi.org` and `files.pythonhosted.org` to `[egress] allow`, then `down` and `up` |
| `git diff failed` | `--base` names a branch that doesn't exist locally |
| `model endpoint returned 4xx` | `AGENT_BASE_URL` must end in `/v1`; check the model name, the key, and tool-calling support |
| `no <tag> found on the page` | `card_tag` doesn't match, or the card's JavaScript didn't load |
| `ha_log_errors` fails after an error scenario | Decide whether it's a real finding (an expected upstream failure is usually a warning) before changing anything |
| Old behaviour after a code change | Home Assistant still has the old code; restart it |

## 6. Definition of done

- [ ] `tests/agent-qa/` holds `qa.toml`, the plugin, the compose file, the fake, and at least `default` and `empty` scenarios, with no real data.
- [ ] From a clean state, `up` then `bootstrap` succeed with no manual steps.
- [ ] `[egress] allow` is empty, or each entry has a comment saying why.
- [ ] The plugin can load a scenario and set custom data, has an exact `is_settled` (polling), and at least one check of its own.
- [ ] One full `run` against a known change produced a report; every tool worked; all checks pass; the observations match the transcript.
- [ ] `comment` reads cleanly and `leak-check` passes.
- [ ] The repo's own tests and linter still pass (exclude `tests/agent-qa/` from linting if it reports `ha_agent_qa` as unresolved).
- [ ] `down` was run.
- [ ] Your report lists the files added, any change to the integration's code and why, each decision from section 2, what you could not verify, and whether CI was set up.

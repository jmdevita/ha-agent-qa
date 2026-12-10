# ha-agent-qa

Shared end-to-end and AI agent QA core for Home Assistant custom integrations.

It starts a real, throwaway Home Assistant with your integration and your fake upstream, lets a model test a change through a fixed set of tools (it cannot run shell commands or edit code), runs its own checks, and writes one advisory PR comment.

Each integration repo adds a small `tests/agent-qa/` folder: a `qa.toml`, a plugin, and its own fake upstream. Everything else lives here.

## Quick start

In the integration's repo:

```bash
uvx --from git+https://github.com/jmdevita/ha-agent-qa@v0.1.7 ha-agent-qa install-browser   # once
uvx --from git+https://github.com/jmdevita/ha-agent-qa@v0.1.7 ha-agent-qa up
uvx --from git+https://github.com/jmdevita/ha-agent-qa@v0.1.7 ha-agent-qa bootstrap

export AGENT_BASE_URL=http://<host>:11434/v1 AGENT_MODEL=<model>
uvx --from git+https://github.com/jmdevita/ha-agent-qa@v0.1.7 ha-agent-qa run --brief pr.md
uvx --from git+https://github.com/jmdevita/ha-agent-qa@v0.1.7 ha-agent-qa comment tests/agent-qa/.work/runs/<timestamp> > comment.md
uvx --from git+https://github.com/jmdevita/ha-agent-qa@v0.1.7 ha-agent-qa down
```

`uv tool install git+https://github.com/jmdevita/ha-agent-qa@v0.1.7` gives you a plain `ha-agent-qa` command instead.

Needs Docker and uv. Any OpenAI-compatible endpoint works; set `AGENT_API_KEY` if it wants a key and `AGENT_VISION=1` to send screenshots to a vision model. Thinking settings are the server's defaults unless you set `[agent.request]` in qa.toml or `AGENT_REQUEST` (a JSON object, e.g. `{"reasoning_effort": "high"}`); the model's reasoning, where the server returns it, and token usage are kept in `transcript.jsonl`.

| Command | What it does |
|---|---|
| `up` | Creates the network, starts your compose services and Home Assistant, onboards HA and saves a token |
| `bootstrap` | Sets HA's zone and units, adds the config entry, enables entities that are off by default, builds the test dashboard |
| `run --brief FILE [--base main]` | The agent session, then the harness checks. Writes `tests/agent-qa/.work/runs/<timestamp>/`. `--diff FILE` supplies the diff instead of `git diff` |
| `comment RUN_DIR [--notes FILE]` | Prints the PR comment for a run. `--notes` puts a reviewer's findings first |
| `evidence RUN_DIR OUT` | Copies the screenshots that results point at into one folder each, for uploading one by one (see [The report and the PR comment](#the-report-and-the-pr-comment)) |
| `leak-check PATH...` | Fails if a known secret or a token-shaped string is in the given files or folders |
| `down` | Removes the stack. Runs are kept |

All commands take `--repo DIR` (default: current directory), `--config FILE`, and `--code DIR` (see [CI](#ci)).

`tests/agent-qa/.work/` holds the state file (with the test user's token), HA's config and the runs. It ignores itself in git.

## What a repo adds

```text
tests/agent-qa/
  qa.toml            config (below)
  qa_plugin.py       Plugin subclass: tools, checks, dashboard
  compose.fake.yml   your fake upstream, broker, simulator, ...
  ...                whatever those need (fake server, scenarios, briefs)
```

[`examples/parcel/`](examples/parcel/) is the full set for parcel-ha: these three files, the fake Parcel server and scenarios that `compose.fake.yml` mounts, and the CI caller. It also needs one change in the integration itself: base URLs that `[ha.env]` can override (see section 2.2 of the [setup guide](docs/adding-to-your-integration.md)).

Step-by-step setup, written for an agent to follow: [docs/adding-to-your-integration.md](docs/adding-to-your-integration.md).

The folder sits under `tests/` because that is where a custom integration's tests usually live. pytest does not collect anything from it: none of its files are named `test_*.py`, and the hyphen keeps it from being imported as a package. If the repo lints `tests/`, exclude `tests/agent-qa/` or the linter will report `ha_agent_qa` as an unresolved import.

### qa.toml

Paths are relative to the repo root. `${VAR}` and `${VAR:-default}` are filled from the host environment in `[ha.env]` and `[services.urls]`.

```toml
[integration]
domain = "parcelapp"                       # required
path = "custom_components/parcelapp"       # default: custom_components/<domain>
entry = { api_key = "fake-key" }           # answers for a one-step config flow

[ha]
version = "stable"            # image tag; HA_AGENT_QA_HA_VERSION overrides
port = 8124                   # on 127.0.0.1; HA_AGENT_QA_PORT overrides
time_zone = "Australia/Sydney"
country = "AU"
currency = "AUD"
unit_system = "metric"
container_tz = "auto"         # see "Host clock" below
config_dir = "tests/agent-qa/ha-config"  # optional seeds copied into /config (configuration.yaml, .storage/, ...)

[ha.env]                      # environment variables for the HA container
PARCELAPP_API_BASE = "http://fake-parcel:8090"

[services]
compose = "tests/agent-qa/compose.fake.yml"           # optional
[services.urls]                            # host URLs your plugin uses, as ctx.url("fake")
fake = "http://127.0.0.1:18090"

[egress]
lockdown = true               # default
allow = ["pypi.org", "files.pythonhosted.org"]   # host or host:port (default 443)

[plugin]
module = "tests/agent-qa/qa_plugin.py"   # or a dotted module name
class = "ParcelPlugin"        # only needed if the module has several

[agent]
watch = ["custom_components/parcelapp", "README.md"]   # paths in the diff the agent reads
max_steps = 40
notes = """Extra instructions for the agent."""
scenarios = ["situations the agent should cover",
             { situation = "an ambiguous date like 04.11.2026", expect = "shown as 4 Nov, with a guess marker" }]

[agent.request]   # extra fields for every model request, e.g. thinking settings
reasoning_effort = "high"   # or chat_template_kwargs = { enable_thinking = true }

[safety]
secret_env = ["MY_API_KEY"]   # host env vars whose values must never be published
scrub = ['1Z[0-9A-Z]{16}']    # extra regexes removed from the PR comment
```

Your compose services are attached to the test network under their service names, so HA reaches `fake-parcel` as `http://fake-parcel:8090`. Publish a port on `127.0.0.1` for your plugin to control the fake from the host.

### Plugin

```python
from ha_agent_qa import Plugin, tool, check

class ParcelPlugin(Plugin):
    card_tag = "parcelapp-card"          # the custom card view_card reads and expands

    def dashboard(self, entities=None):  # Lovelace config; without one there is no view_card. At bootstrap
                                         # entities is the entity registry, for ids that depend on the data
        return {"views": [{"path": "parcels", "cards": [{"type": "custom:parcelapp-card"}]}]}

    @tool
    async def load_scenario(self, ctx, name: str):
        """Replace all deliveries with a prepared scenario and refresh Home Assistant.

        Args:
            name: a name from list_scenarios
        """
        result = await ctx.fetch("POST", f"{ctx.url('fake')}/_admin/scenario/{name}")
        await ctx.refresh()
        return result

    @check
    async def sensors_available(self, ctx):
        """No parcel sensor is unavailable at the end of the run."""
        bad = [s["entity_id"] for s in await ctx.sensors() if s["state"] == "unavailable"]
        assert not bad, f"unavailable: {', '.join(bad)}"
```

- **`@tool`** methods become tools for the agent. The JSON schema comes from the type hints (`str`, `int`, `float`, `bool`, `list[...]`, `dict`, `Literal[...]`, `X | None`) and the docstring (description, then a Google-style `Args:` section).
- **`@check`** methods run after the agent, without the model. Pass by returning nothing; fail with an `assert` or by returning a message; return `{"passed": True, "detail": "..."}` to pass with a note.
- **Override when needed:** `add_entry(ctx)` for multi-step config flows, `prompt_notes()`, `before_refresh(ctx)` / `is_settled(ctx, marker)` to say when a refresh has landed (default: entity states stop changing), `scrub(text)`, and the hooks `on_up`, `on_bootstrap`, `on_run_start`, `on_run_end`, `on_down`.
- **`ctx`** gives `ctx.ha.rest(...)`, `ctx.ha.ws(...)`, `ctx.fetch(method, url, body)`, `ctx.url(name)`, `ctx.entities()`, `ctx.sensors()`, `ctx.refresh()`, `ctx.cfg` and `ctx.state`. A tool that makes an API fail on purpose calls `ctx.expect_errors(True)` before and `ctx.expect_errors(False)` once it is cleared; the `ha_log_errors` check then reports errors logged in between without failing the run (see the Parcel example's `set_api_failure`).
- **Prepared data first.** The agent is told to test prepared data before making up its own, and to take a prepared item's stated expectation as given. A tool that loads data calls `ctx.data_source("scenario NAME")`, or `ctx.data_source("set_deliveries", made_by_agent=True)` for data the agent wrote; a FAIL on agent-made data is marked in the report, so readers can tell it from a failure on prepared data. In the Parcel example a scenario's delivery may carry `"qa_expect": "..."`: the fake API never serves it, and `load_scenario` returns it to the agent.

### Generic tools

`read_change`, `plan`, `set_profile`, `set_timezone`, `get_sensors`, `view_card`, `set_dashboard`, `open_page`, `read_page`, `click`, `type_text`, `press_key`, `ws_command`, `refresh_and_settle`, `capture_events`, `set_log_level`, `read_log`, `call_service`, `get_devices`, `add_automation`, `restart_ha`, `reload_entry`, `record_result`, `finish`.

`set_profile` checks the browser page afterwards and fails if the page does not use what was saved. It refuses a language the frontend has no translation for (such as `en-AU`), because the page would silently fall back to `en`. `view_card` says when a screenshot is identical to an earlier one, so a setting that never reached the page is not mistaken for a pass. `read_log` returns the integration's log entries from the run with secrets removed; `set_log_level` turns on its debug or info logging first. `call_service` calls any service (the integration's own included) over the websocket, as the frontend does, so a refused call comes back with Home Assistant's reason (the key that failed validation, or the integration's own error) and, when the data was invalid, the service's fields; `get_devices` lists the integration's device ids for services that take one; `add_automation` creates and loads an automation, for example on one of the integration's device triggers. The generated `configuration.yaml` includes `automations.yaml`, `scripts.yaml` and `scenes.yaml` as a fresh install does. `view_card` reads text through nested shadow roots, so built-in cards (markdown, entities, tiles) read as they look.

**Using the page.** The prepared dashboard cannot know which card options or controls a change adds, so the agent can build and operate pages itself:

- `set_dashboard` replaces the test dashboard's cards with ones the agent chooses (a card with an option the change adds, for example) and opens it. It keeps the view's path, so `view_card` still works, and it creates the dashboard when the plugin has none. Called without cards it puts the prepared dashboard back; every run starts from the prepared one.
- `open_page` loads any Home Assistant page and returns it as a tree of what is on it (text, buttons, text boxes), read through shadow roots, with a ref such as `e163` for each element that can be operated. `read_page` returns the same for the page as it is now, without reloading, optionally after a wait.
- `click`, `type_text` and `press_key` operate an element by its ref and return the page afterwards. Refs are only good for the latest reading. Each of these tools can save a screenshot, which counts as evidence like `view_card`'s.
- `ws_command` sends a websocket command, for those an integration registers for its card.

The sidebar is left out of page readings. They are cut at 12,000 characters.

### Harness checks

| Check | Fails when |
|---|---|
| `ha_log_errors` | The integration logged an error, or an error's traceback runs through it, during the run |
| `ha_log_secrets` | The test token, the test password, a `secret_env` value or a token-shaped string is in HA's log |
| `egress_locked` | The HA container can open a connection to an outside address |

`run` exits 0 whatever the checks say; add `--strict-checks` to exit 1 when one fails.

### The report and the PR comment

Results are collected in a ledger that the core owns, as the run goes, not written up at the end:

1. `plan`: after reading the change, the agent writes down each behaviour it will test and what it should do. What is expected cannot be changed afterwards.
2. `record_result`: as soon as a behaviour is tested, the agent records what it observed, `PASS`, `FAIL` or `UNSURE`, and optionally the `view_card` screenshot that shows it.
3. `finish`: a summary of two or three sentences, other findings, and what could not be tested.

The ledger is saved as `results.json` each time it changes, so a run that times out or is cut off keeps what it recorded and still gets a comment. A planned behaviour with no recorded result is listed under "Could not test", never as passed. Every model reply counts as one step against `max_steps`. Five replies before the limit the model is told to stop starting tests. At the limit it gets a reply with only `record_result` and `finish` on offer, to record what it was on and write its summary, and if it still has not called `finish`, one last reply with `finish` alone. A tool call that returns exactly what the same tool returned before comes back with a note saying so, so a model going in circles is told to move on. So does the eighth call of one tool since a result was last recorded (and every fourth after it): a model hunting for test data is told to record the behaviour as `UNSURE` and go on. At the end the ledger becomes `report.json`, laid out as `report.md`.

**Review.** After `finish`, the model is asked once more, with none of the run in front of it, whether each passed result's observation shows what was expected. A pass it answers "no" for moves to "Could not test" with the reason; one it answers "partly" for stays passed with a note of what the observation leaves out. Nothing is ever upgraded, and a review that cannot be had changes nothing. It is the same model reading two texts, so it catches an observation that is silent on part of the expectation, not one that the model also misreads the second time.

`comment` puts them into one template, the same for every integration, in this order:

| Part | Shown |
|---|---|
| Model, commit, HA version, steps | Always |
| Summary, the model's own, at most four sentences | Always, cut at 1,200 characters |
| Verdict, one line worked out by the core from the counts | Always |
| Harness checks, as a table | Collapsed; open when one fails |
| Passed, as a table | Collapsed |
| Could not test, as a table: results the agent was unsure of, planned behaviours with no result, and what it says it could not reach | Collapsed |
| Failed, as a table with reproduction data | Open |
| Other findings | Collapsed |

Empty parts are left out. The summary and the results are the model's own claims; only the harness checks are deterministic. The ledger is the only source of results: if nothing was recorded, the comment says why and shows the harness checks.

**Screenshots.** A result can name the screenshot that shows it. The core keeps the name only if that file exists in the run, so an invented name is dropped; where the model names several, the first one of the run is kept; it cannot tell whether the picture shows what the model says. In the tables the name is a link when `comment` is told where things were uploaded:

- `--artifact-url URL`: the whole run. Every screenshot name and the footer link here; a click downloads the run's zip.
- `--artifact-name NAME`: the run artifact's name. The footer then shows `gh run download RUN_ID -n NAME`; plain `gh run download RUN_ID` fails, because the single-screenshot artifacts are raw PNGs, not zips.
- `evidence RUN_DIR OUT` copies the screenshots that results point at (failed first, at most 8) into `OUT/slot1`, `OUT/slot2`, ..., one file each. Upload each slot as a file of its own and pass `--evidence-dir OUT --evidence-url 1=URL --evidence-url 2=URL ...`; those screenshots then link to the picture itself.
- `--run-url URL`: the CI run, linked in the footer.

The reusable workflow does all three. The picture is never shown inside the comment: GitHub comments cannot display a file from an artifact, and opening one needs a GitHub login.

## Safety

- **Egress.** The test network is a Docker `--internal` network: HA cannot reach the internet or your LAN. Each host in `[egress] allow` gets a forwarder that carries that host's name inside the network and passes the TCP stream through, so TLS still verifies. The host's address is resolved once, at `up`. Your own compose services keep their normal network as well, so a fake can reach out if it has to; HA cannot.
- **Secrets.** Known secret values and token-shaped strings are removed from the transcript and report as they are written, so the run directory is safe to upload as an artifact.
- **PII.** The PR comment also loses email addresses, IP addresses, MAC addresses, home-directory names, `key=value` credentials, your `scrub` patterns, and `@mentions` are broken so a model cannot ping people.
- **Advisory.** The agent's report is never a merge gate. Only the harness checks are deterministic.

### Host clock

By default the container's clock zone is set far from HA's zone (`Pacific/Honolulu` for zones at or east of UTC, `Pacific/Kiritimati` for the rest). Code that calls `date.today()` or `datetime.fromtimestamp()` instead of using HA's zone then produces a visibly wrong date. Set `container_tz` to a zone name to choose it yourself.

## CI

[`.github/workflows/agent-qa.yml`](.github/workflows/agent-qa.yml) is a reusable workflow (`workflow_call`). [`examples/parcel/.github/workflows/agent-qa.yml`](examples/parcel/.github/workflows/agent-qa.yml) is a caller.

**This repo has to be public before a public repo can use it.** GitHub does not let a public repo call a reusable workflow in a private one, and the runner could not install the package either. That is the supported path: make `ha-agent-qa` public, then call the workflow. Nothing in this repo is secret. If you need CI before then, copy the workflow file into the integration's repo as a template, replace `workflow_call` with your own trigger, and set a `CORE_TOKEN` secret with read access to this repo.

Setup in the integration's repo:

1. Create a GitHub Environment named `agent-qa` and give it required reviewers. This approval is the only gate, so the environment must not be left without reviewers. Limit its deployment branches to the default branch: a `pull_request_target` run is checked against the default branch, so this keeps the secrets away from any other branch's workflow.
2. In that environment (not at repo level, so they are released only after an approval), add the secrets `AGENT_BASE_URL` (the model's public OpenAI-compatible URL, ending in `/v1`) and `AGENT_API_KEY` (the key alone, without `Bearer`), and the variable `AGENT_MODEL`.
3. Allow the trigger. GitHub blocks `pull_request_target` in public repos by default. In the repo's Settings > Actions > Policies, choose New policy > Import a ruleset and pick [`docs/ci/agent-qa-actions-policy.json`](docs/ci/agent-qa-actions-policy.json). It allows `pull_request_target` for `.github/workflows/agent-qa.yml` only and no other event for that workflow.
4. Add the caller workflow, with a `paths` filter for the integration's folder. Pin it to a release tag or commit of this repo, never a branch, and pass the same value as `core_ref`.

Steps 1 and 2 are one command, run from a checkout of this repo with `gh` logged in as a repo admin. It asks for the secrets without echoing them, and is safe to run again:

```bash
docs/ci/setup-repo.sh OWNER/REPO
```

GitHub has no API for Actions policies, so step 3 stays a manual import.

How a run starts: every PR that touches the integration, and every push to one, starts a job that stops at "Waiting for review". A reviewer approves it from the PR page to test that commit; until then nothing runs and the job has no access to the model's URL or key. A newer push cancels the older job and waits again, so re-testing a fix is one approval. A job nobody approves stays pending and is marked failed after 30 days; it does not block merging unless you make it a required check. Draft PRs are skipped.

The runner reaches the model over the public internet, so the key is the only thing protecting it. A self-hosted endpoint needs something in front of it that enforces the key (many local model servers have no key check by default: turn on the server's API-key setting, or put a reverse proxy that checks the bearer token in front). Use a narrowly scoped key, and a spend or rate limit where the provider offers one. The key's value and the endpoint URL are removed from the transcript and the comment.

For a PR from a fork, `tests/agent-qa/` (qa.toml, the plugin, the fakes) is taken from the base branch (`--repo base`) and only the integration's code from the PR (`--code pr`). The PR's code runs inside the HA container, which cannot reach the model or anything else outside its allowlist; nothing from the PR runs on the runner, where the key is.

**This goes against GitHub's general advice, on purpose.** GitHub's guidance for `pull_request_target` is that PR code is only ever read, never executed, in a job that holds secrets. Here it is executed, but only inside the HA container, because the agent needs the model's key and a running copy of the PR's code at the same time. Three things keep that acceptable, and none of them should be removed alone:

- a reviewer approves each run, and should read the PR's diff first;
- the PR's code reaches the runner as plain files and a diff from GitHub's API, never as a git checkout, is mounted read-only into a container with no route out, and no step runs it on the runner;
- the model key is narrowly scoped and limited, so that a container escape would cost little.

After the run, a `leak-check` step searches the comment and every file of the run for the key, the endpoint URL, the test user's token and password, and token-shaped strings. If it finds one, the job fails and nothing is posted or uploaded.

Third-party actions in the workflow are pinned to full commit SHAs.

#### About `allow-unsafe-pr-checkout`

The usual way to get a PR's code is `actions/checkout`. Under `pull_request_target` it refuses to fetch a fork's PR unless the step sets `allow-unsafe-pr-checkout: true`. The flag changes nothing about the job: it adds no protection and removes none. GitHub introduced it so that fetching a stranger's code into a job with secrets cannot happen by accident, because the usual next step (installing or testing that code on the runner) hands the stranger those secrets.

This workflow does not use `actions/checkout` for the PR, so it does not set the flag. It downloads the PR's files and diff from GitHub's API, which also means git never processes untrusted content. That is a different route to the same place, not a safer place: a fork's files are still on a runner that holds the model's key. What keeps it safe is the rule the flag exists to enforce, and it applies here unchanged: **no step may execute anything from the PR on the runner.** The files are only mounted read-only into the Home Assistant container, and the diff is only text for the agent. If you ever add a step that installs, imports, builds or tests the PR's code on the runner, the key is exposed to every PR you approve.

The realistic risk as built: to reach the key, a PR's code would have to break out of the container on a GitHub-hosted runner. If it did, it would get the model key (scope it and cap its spend) and a token that can read the repo and write PR comments, not push code.

The workflow has not been run on GitHub yet.

## Limits in v0.1

- `view_card` expands rows by clicking `[aria-expanded="false"]` inside `card_tag`; on cards built differently the agent opens rows itself with `read_page` and `click`.
- Page readings come from the accessibility tree: a chart drawn on a canvas, or a control with no role or label, reads as little or nothing, and elements inside closed shadow roots are not reached.
- HA config seeds that already contain users are not supported: onboarding creates the test user.
- Integrations that need a custom certificate authority inside Home Assistant, HTTP/2 push or a login relay are not supported.

## Credits

The Home Assistant container is started, onboarded and given its access token by [ha-testcontainer](https://github.com/Lint-Free-Technology/ha-testcontainer) (MIT, Lint Free Technology). ha-agent-qa adds the locked-down network, the repo's fake services, the agent, the checks and the PR comment around it. For scripted pytest tests with screenshot comparison, use ha-testcontainer's own pytest plugin; the two work side by side.

## Development

```bash
uv run pytest
```

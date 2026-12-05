# ha-agent-qa

Shared end-to-end and AI agent QA core for Home Assistant custom integrations.

It starts a real, throwaway Home Assistant with your integration and your fake upstream, lets a model test a change through a fixed set of tools (it cannot run shell commands or edit code), runs its own checks, and writes one advisory PR comment.

Each integration repo adds a small `e2e/` folder: a `qa.toml`, a plugin, and its own fake upstream. Everything else lives here.

## Quick start

In the integration's repo:

```bash
uvx --from git+https://github.com/jmdevita/ha-agent-qa@v0.1.0 ha-agent-qa install-browser   # once
uvx --from git+https://github.com/jmdevita/ha-agent-qa@v0.1.0 ha-agent-qa up
uvx --from git+https://github.com/jmdevita/ha-agent-qa@v0.1.0 ha-agent-qa bootstrap

export AGENT_BASE_URL=http://<host>:11434/v1 AGENT_MODEL=<model>
uvx --from git+https://github.com/jmdevita/ha-agent-qa@v0.1.0 ha-agent-qa run --brief pr.md
uvx --from git+https://github.com/jmdevita/ha-agent-qa@v0.1.0 ha-agent-qa comment e2e/.qa/runs/<timestamp> > comment.md
uvx --from git+https://github.com/jmdevita/ha-agent-qa@v0.1.0 ha-agent-qa down
```

`uv tool install git+https://github.com/jmdevita/ha-agent-qa@v0.1.0` gives you a plain `ha-agent-qa` command instead.

Needs Docker and uv. Any OpenAI-compatible endpoint works; set `AGENT_API_KEY` if it wants a key and `AGENT_VISION=1` to send screenshots to a vision model.

| Command | What it does |
|---|---|
| `up` | Creates the network, starts your compose services and Home Assistant, onboards HA and saves a token |
| `bootstrap` | Sets HA's zone and units, adds the config entry, enables entities that are off by default, builds the test dashboard |
| `run --brief FILE [--base main]` | The agent session, then the harness checks. Writes `e2e/.qa/runs/<timestamp>/` |
| `comment RUN_DIR [--notes FILE]` | Prints the PR comment for a run. `--notes` puts a reviewer's findings first |
| `down` | Removes the stack. Runs are kept |

All commands take `--repo DIR` (default: current directory), `--config FILE`, and `--code DIR` (see [CI](#ci)).

`e2e/.qa/` holds the state file (with the test user's token), HA's config and the runs. It ignores itself in git.

## What a repo adds

```text
e2e/
  qa.toml            config (below)
  qa_plugin.py       Plugin subclass: tools, checks, dashboard
  compose.fake.yml   your fake upstream, broker, simulator, ...
  ...                whatever those need (fake server, scenarios, briefs)
```

[`examples/parcel/`](examples/parcel/) is the full set for parcel-ha.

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
config_dir = "e2e/ha-config"  # optional seeds copied into /config (configuration.yaml, .storage/, ...)

[ha.env]                      # environment variables for the HA container
PARCELAPP_API_BASE = "http://fake-parcel:8090"

[services]
compose = "e2e/compose.fake.yml"           # optional
[services.urls]                            # host URLs your plugin uses, as ctx.url("fake")
fake = "http://127.0.0.1:18090"

[egress]
lockdown = true               # default
allow = ["pypi.org", "files.pythonhosted.org"]   # host or host:port (default 443)

[plugin]
module = "e2e/qa_plugin.py"   # or a dotted module name
class = "ParcelPlugin"        # only needed if the module has several

[agent]
watch = ["custom_components/parcelapp", "README.md"]   # paths in the diff the agent reads
max_steps = 40
notes = """Extra instructions for the agent."""
scenarios = ["situations the agent should cover"]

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

    def dashboard(self):                 # Lovelace config; without one there is no view_card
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
- **`@check`** methods run after the agent, without the model. Pass by returning nothing; fail with an `assert` or by returning a message.
- **Override when needed:** `add_entry(ctx)` for multi-step config flows, `prompt_notes()`, `before_refresh(ctx)` / `is_settled(ctx, marker)` to say when a refresh has landed (default: entity states stop changing), `comment_sections(records)` for extra comment sections, `scrub(text)`, and the hooks `on_up`, `on_bootstrap`, `on_run_start`, `on_run_end`, `on_down`.
- **`ctx`** gives `ctx.ha.rest(...)`, `ctx.ha.ws(...)`, `ctx.fetch(method, url, body)`, `ctx.url(name)`, `ctx.entities()`, `ctx.sensors()`, `ctx.refresh()`, `ctx.cfg` and `ctx.state`.

### Generic tools

`read_change`, `set_profile`, `set_timezone`, `get_sensors`, `view_card`, `refresh_and_settle`, `capture_events`, `restart_ha`, `reload_entry`, `finish`.

### Harness checks

| Check | Fails when |
|---|---|
| `ha_log_errors` | The integration logged an error, or an error's traceback runs through it, during the run |
| `ha_log_secrets` | The test token, the test password, a `secret_env` value or a token-shaped string is in HA's log |
| `egress_locked` | The HA container can open a connection to an outside address |

`run` exits 0 whatever the checks say; add `--strict-checks` to exit 1 when one fails.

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

1. Create a GitHub Environment named `agent-qa` and give it required reviewers. This approval is the only gate, so the environment must not be left without reviewers.
2. In that environment (not at repo level, so they are released only after an approval), add the secrets `AGENT_BASE_URL` (the model's public OpenAI-compatible URL) and `AGENT_API_KEY`, and the variable `AGENT_MODEL`.
3. Allow the trigger. GitHub blocks `pull_request_target` in public repos by default, so add an Actions policy for the repo that explicitly allows it (see GitHub's "Governing execution of GitHub Actions workflows").
4. Add the caller workflow, with a `paths` filter for the integration's folder. Pin it to a release tag or commit of this repo, never a branch, and pass the same value as `core_ref`.

How a run starts: every PR that touches the integration, and every push to one, starts a job that stops at "Waiting for review". A reviewer approves it from the PR page to test that commit; until then nothing runs and the job has no access to the model's URL or key. A newer push cancels the older job and waits again, so re-testing a fix is one approval. A job nobody approves stays pending and is marked failed after 30 days; it does not block merging unless you make it a required check. Draft PRs are skipped.

The runner reaches the model over the public internet, so the key is the only thing protecting it. A self-hosted endpoint needs something in front of it that enforces the key (llama-swap has no key check by default: put a reverse proxy that checks the bearer token in front, or use its API-key setting if your version has one). Use a narrowly scoped key, and a spend or rate limit where the provider offers one. The key's value and the endpoint URL are removed from the transcript and the comment.

For a PR from a fork, `e2e/` (qa.toml, the plugin, the fakes) is taken from the base branch (`--repo base`) and only the integration's code from the PR (`--code pr`). The PR's code runs inside the HA container, which cannot reach the model or anything else outside its allowlist; nothing from the PR runs on the runner, where the key is.

**This goes against GitHub's general advice, on purpose.** GitHub's guidance for `pull_request_target` is that PR code is only ever read, never executed, in a job that holds secrets. Here it is executed, but only inside the HA container, because the agent needs the model's key and a running copy of the PR's code at the same time. Three things keep that acceptable, and none of them should be removed alone:

- a reviewer approves each run, and should read the PR's diff first;
- the PR's code is mounted read-only into a container with no route out, and no step runs it on the runner (the checkout step sets `allow-unsafe-pr-checkout: true` for that reason);
- the model key is narrowly scoped and limited, so that a container escape would cost little.

Third-party actions in the workflow are pinned to full commit SHAs.

The workflow has not been run on GitHub yet.

## Limits in v0.1

- `view_card` expands rows by clicking `[aria-expanded="false"]` inside `card_tag`; cards built differently need their own `@tool`.
- HA config seeds that already contain users are not supported: onboarding creates the test user.
- No Alexa Media Player features (CA injection, HTTP/2 push, login relay).

## Development

```bash
uv run pytest
```

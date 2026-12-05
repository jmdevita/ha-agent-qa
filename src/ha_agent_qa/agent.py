"""The exploratory test agent: an OpenAI-compatible model drives the stack
through tools, then the core runs its own checks.

Environment:
    AGENT_BASE_URL   OpenAI-compatible endpoint, e.g. http://host:11434/v1 (required)
    AGENT_MODEL      model name (required)
    AGENT_API_KEY    optional bearer key
    AGENT_VISION=1   send view_card screenshots to the model (vision models only)

Output, in tests/agent-qa/.work/runs/<timestamp>/: report.md, transcript.jsonl, checks.json,
meta.json and the screenshots.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

import aiohttp

from .config import Config
from .plugin import Plugin, collect, tool_schema
from .session import CoreChecks, CoreTools, Session

MAX_RESULT = 30_000  # characters of one tool result shown to the model

SYSTEM = """You are a QA engineer testing a change to "{name}", a Home Assistant custom \
integration (domain {domain}).

You test a real, throwaway Home Assistant. You cannot edit code or run shell commands, \
only the tools given.

How to work:
1. Call read_change to see what changed and why. List the behaviours the change claims \
or implies, including edge cases.
2. For each behaviour: put the test data in place with the tools, set the HA time zone \
and the user's language/date/time format as needed, then check what the entities \
report (get_sensors){card_step}. Compare against what the change says should happen.
3. When dates, times or numbers are involved, try at least three locale/format \
combinations, for example en-AU DMY 24h, en-US MDY 12h, and YMD.
4. Note anything wrong even if it is not related to the change: blank or raw values, \
placeholders, console errors, entities and the card disagreeing.
5. Call finish with a markdown report: a summary; a table of behaviours tested with \
the columns Setup, Expected, Observed, Result, where Result is PASS, FAIL or UNSURE; \
bugs with exact reproduction data; and anything you could not test. Be concrete and \
quote the exact strings you saw. Do not claim something passed unless you observed it."""


def system_prompt(cfg: Config, plugin: Plugin) -> str:
    manifest = json.loads((cfg.integration_path / "manifest.json").read_text())
    card_step = " and what the dashboard shows (view_card)" if plugin.dashboard() else ""
    parts = [SYSTEM.format(name=manifest.get("name", cfg.domain), domain=cfg.domain, card_step=card_step)]
    for notes in (plugin.prompt_notes(), cfg.notes):
        if notes.strip():
            parts.append(notes.strip())
    if cfg.scenarios:
        parts.append("Situations to cover where they apply to the change:\n" +
                     "\n".join(f"- {s}" for s in cfg.scenarios))
    return "\n\n".join(parts)


async def run_checks(ctx: Session, plugin: Plugin) -> list[dict]:
    results = []
    for owner in (CoreChecks(), plugin):
        for name, fn in collect(owner, "_qa_check").items():
            entry = {"name": name, "description": " ".join((fn.__doc__ or "").split())}
            try:
                outcome = await fn(ctx)
                failed = isinstance(outcome, str) or outcome is False
                entry.update(status="fail" if failed else "pass",
                             detail=outcome if isinstance(outcome, str) else "")
            except AssertionError as err:
                entry.update(status="fail", detail=str(err) or "assertion failed")
            except Exception as err:  # a broken check is not a failed check
                entry.update(status="error", detail=f"{type(err).__name__}: {err}")
            results.append(entry)
    return results


async def run(cfg: Config, plugin: Plugin, *, base: str, brief: str | None, max_steps: int | None,
              headed: bool = False, diff: str | None = None, commit: str | None = None) -> Path:
    base_url, model = os.environ["AGENT_BASE_URL"].rstrip("/"), os.environ["AGENT_MODEL"]
    api_key = os.environ.get("AGENT_API_KEY")
    vision = os.environ.get("AGENT_VISION") == "1"
    max_steps = max_steps or cfg.max_steps
    out = cfg.workdir / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True)

    core = CoreTools()
    tools = {name: (fn, tool_schema(name, fn)) for owner in (core, plugin)
             for name, fn in collect(owner, "_qa_tool").items()}
    if not plugin.dashboard():
        tools.pop("view_card")
    schemas = [{"type": "function", "function": schema} for _, schema in tools.values()]
    messages: list[dict] = [{"role": "system", "content": system_prompt(cfg, plugin)},
                            {"role": "user", "content": "Test the change. Start with read_change."}]
    report = None
    step = 0

    async with Session(cfg, plugin, out, base=base, brief=brief, diff=diff, headed=headed) as ctx:
        log = (out / "transcript.jsonl").open("w")

        def record(entry: dict) -> None:
            # Known secrets never reach the run directory, which CI uploads as an artifact.
            log.write(ctx.scrubber.secrets_only(json.dumps(entry, default=str)[:50_000]) + "\n")
            log.flush()

        ctx.ha.start_event_capture()
        ha_version = (await ctx.ha.rest("GET", "/api/config")).get("version")
        await plugin.on_run_start(ctx)
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        timeout = aiohttp.ClientTimeout(total=900)

        for step in range(max_steps):
            if step == max_steps - 3:
                messages.append({"role": "user", "content": "Few steps left: call finish with your report now."})
            async with ctx.http.post(f"{base_url}/chat/completions", headers=headers, timeout=timeout,
                                     json={"model": model, "messages": messages, "tools": schemas,
                                           "temperature": 0.2}) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"model endpoint returned {resp.status}: {(await resp.text())[:300]}")
                reply = (await resp.json())["choices"][0]["message"]
            msg = {"role": "assistant", "content": reply.get("content") or ""}
            if reply.get("tool_calls"):
                msg["tool_calls"] = reply["tool_calls"]
            messages.append(msg)
            record({"step": step, "assistant": msg})
            if not reply.get("tool_calls"):
                messages.append({"role": "user",
                                 "content": "Use the tools to keep testing, or call finish with your report."})
                continue
            images = []
            for call in reply["tool_calls"]:
                name, raw = call["function"]["name"], call["function"].get("arguments") or "{}"
                params = None
                try:
                    params = json.loads(raw)
                    if name not in tools:
                        raise KeyError(f"unknown tool {name}")
                    result = await tools[name][0](ctx, **params)
                except Exception as err:  # tool errors go back to the model
                    result = {"error": f"{type(err).__name__}: {err}"}
                print(f"[{step}] {name} {raw[:120]}", flush=True)
                record({"step": step, "tool": name, "args": raw, "result": result})
                if name == "finish" and isinstance(params, dict) and params.get("report"):
                    report = params["report"]
                content = result if isinstance(result, str) else json.dumps(result, default=str)
                messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": content[:MAX_RESULT]})
                if vision and name == "view_card" and isinstance(result, dict) and "screenshot" in result:
                    data = base64.b64encode((out / result["screenshot"]).read_bytes()).decode()
                    images.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}})
            if images:
                messages.append({"role": "user", "content": [{"type": "text", "text": "Screenshots:"}, *images]})
            if report:
                break

        checks = await run_checks(ctx, plugin)
        await plugin.on_run_end(ctx)
        log.close()
        commit = (commit or "")[:7] or subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=cfg.code_root,
                                                      capture_output=True, text=True).stdout.strip()
        (out / "checks.json").write_text(json.dumps(checks, indent=2))
        (out / "meta.json").write_text(json.dumps({
            "model": model, "commit": commit, "base": base, "ha_version": ha_version, "domain": cfg.domain,
            "steps": step + 1, "vision": vision, "container_tz": ctx.state.get("container_tz"),
        }, indent=2))
        (out / "report.md").write_text(ctx.scrubber.secrets_only(
            report or "# No report\nThe agent did not call finish within the step limit.\n"))
    return out

"""The exploratory test agent: an OpenAI-compatible model drives the stack
through tools, then the core runs its own checks.

Environment:
    AGENT_BASE_URL   OpenAI-compatible endpoint, e.g. http://host:11434/v1 (required)
    AGENT_MODEL      model name (required)
    AGENT_API_KEY    optional bearer key
    AGENT_VISION=1   send view_card screenshots to the model (vision models only)
    AGENT_MAX_TOKENS most tokens in one reply, reasoning included (default 16000). A reply
                     cut off here is told to stop deliberating and call finish
    AGENT_TIMEOUT    seconds to wait for one reply (default 900)

A reply that fails or times out ends the session, not the run: the checks still
run and the report says why there is none.

Output, in tests/agent-qa/.work/runs/<timestamp>/: results.json (the ledger, written as
the run goes), report.json (the report in parts),
report.md (the same, laid out), transcript.jsonl, checks.json, meta.json and the
screenshots.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

import aiohttp

from .config import Config
from . import report as reports
from .plugin import Plugin, collect, tool_schema
from .session import CoreChecks, CoreTools, Session

MAX_RESULT = 30_000  # characters of one tool result shown to the model

SYSTEM = """You are a QA engineer testing a change to "{name}", a Home Assistant custom \
integration (domain {domain}).

You test a real, throwaway Home Assistant. You cannot edit code or run shell commands, \
only the tools given.

How to work:
1. Call read_change to see what changed and why. Then call plan with the behaviours \
the change claims or implies, including edge cases, and what each should do. Say what \
you expect concretely (the date, the string, the state), so it can be compared.
2. For each behaviour: put the test data in place with the tools, set the HA time zone \
and the user's language/date/time format as needed, then check what the entities \
report (get_sensors){card_step}. Then call record_result for that behaviour straight \
away, before starting the next one. PASS only if what you observed matches what you \
planned to expect. FAIL if it differs, with the exact data that reproduces it. UNSURE \
if you cannot decide, with the values that disagree.{evidence_step} A behaviour that works but \
looks wrong in some small way is PASS, and goes in finish's findings.
3. When dates, times or numbers are involved, try at least three locale/format \
combinations, for example en-AU DMY 24h, en-US MDY 12h, and YMD.
4. Note anything wrong even if it is not related to the change: blank or raw values, \
placeholders, console errors, entities and the card disagreeing.
5. Call finish with a summary of at most four sentences, findings for anything else \
that is wrong, and what you could not test with the reason. The results are the ones you recorded. Do \
not record something as passed unless you observed it."""


FINISH_NOW = "Few steps left: record any result you have not recorded yet, then call finish."
WRAP_UP = ("Testing has ended: the step limit is reached. No more testing tools are available. If you \
observed a behaviour and have not recorded it, call record_result for it now. Then call finish with \
your summary; anything you did not get to belongs in not_tested with the reason.")
CLOSING = ("record_result", "finish")  # what the model may still call once testing has ended
CLOSING_TURNS = 3
CUT_OFF = ("Your reply was cut off while you were still deliberating. Do not work it out again. Call \
record_result for the behaviour you were on: UNSURE, with the values that disagree, if you \
could not settle it. Then carry on, or call finish.")
BOOKKEEPING = {"plan", "record_result", "finish"}  # ledger and report replies are not counted as steps


def system_prompt(cfg: Config, plugin: Plugin) -> str:
    manifest = json.loads((cfg.integration_path / "manifest.json").read_text())
    card = bool(plugin.dashboard())
    card_step = " and what the dashboard shows (view_card)" if card else ""
    evidence_step = (" For every FAIL and UNSURE, and for a PASS where you have one, give as evidence the "
                     "file name of the view_card screenshot that shows it.") if card else ""
    parts = [SYSTEM.format(name=manifest.get("name", cfg.domain), domain=cfg.domain, card_step=card_step,
                           evidence_step=evidence_step)]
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
        timeout = aiohttp.ClientTimeout(total=float(os.environ.get("AGENT_TIMEOUT") or 900))
        max_tokens = int(os.environ.get("AGENT_MAX_TOKENS") or 16000)
        failure = None

        used, step, warned, closing = 0, -1, False, 0
        while True:
            if not closing and (used >= max_steps or step + 1 >= max_steps * 3):
                # Out of testing steps. The report is not a testing step: the model still gets to
                # record what it was on and write its summary, with only those two tools on offer.
                closing = 1
                schemas = [s for s in schemas if s["function"]["name"] in CLOSING]
                messages.append({"role": "user", "content": WRAP_UP})
                print(f"[{step + 1}] step limit reached; asking for the report", flush=True)
            elif closing:
                if closing >= CLOSING_TURNS:
                    break
                closing += 1
            step += 1
            ctx.step = step
            if not closing and used >= max_steps - 3 and not warned:
                warned = True
                messages.append({"role": "user", "content": FINISH_NOW})
            try:
                async with ctx.http.post(f"{base_url}/chat/completions", headers=headers, timeout=timeout,
                                         json={"model": model, "messages": messages, "tools": schemas,
                                               "temperature": 0.2, "max_tokens": max_tokens}) as resp:
                    if resp.status >= 400:
                        raise RuntimeError(f"model endpoint returned {resp.status}: {(await resp.text())[:300]}")
                    choice = (await resp.json())["choices"][0]
            except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError, LookupError, ValueError) as err:
                # The work so far is in the transcript; keep it and still run the checks.
                failure = f"the model request failed at step {step} ({type(err).__name__}: {err})".replace(" ()", "")
                record({"step": step, "error": failure})
                print(f"[{step}] {failure}", flush=True)
                break
            reply = choice["message"]
            msg = {"role": "assistant", "content": reply.get("content") or ""}
            if reply.get("tool_calls"):
                msg["tool_calls"] = reply["tool_calls"]
            messages.append(msg)
            record({"step": step, "assistant": msg})
            if not reply.get("tool_calls"):
                used += 1
                cut = choice.get("finish_reason") == "length"
                if cut:
                    print(f"[{step}] reply cut off at {max_tokens} tokens", flush=True)
                messages.append({"role": "user", "content": CUT_OFF if cut else
                                 "Call finish with your report." if closing else
                                 "Use the tools to keep testing, or call finish with your report."})
                continue
            images = []
            if any(call["function"]["name"] not in BOOKKEEPING for call in reply["tool_calls"]):
                used += 1
            for call in reply["tool_calls"]:
                name, raw = call["function"]["name"], call["function"].get("arguments") or "{}"
                params = None
                try:
                    params = json.loads(raw)
                    if name not in tools:
                        raise KeyError(f"unknown tool {name}")
                    if closing and name not in CLOSING:
                        raise RuntimeError("testing has ended; only record_result and finish are available")
                    result = await tools[name][0](ctx, **params)
                except Exception as err:  # tool errors go back to the model
                    result = {"error": f"{type(err).__name__}: {err}"}
                print(f"[{step}] {name} {raw[:120]}", flush=True)
                record({"step": step, "tool": name, "args": raw, "result": result})
                content = result if isinstance(result, str) else json.dumps(result, default=str)
                messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": content[:MAX_RESULT]})
                if vision and name == "view_card" and isinstance(result, dict) and "screenshot" in result:
                    data = base64.b64encode((out / result["screenshot"]).read_bytes()).decode()
                    images.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}})
            if images:
                messages.append({"role": "user", "content": [{"type": "text", "text": "Screenshots:"}, *images]})
            if ctx.final:
                break

        if not failure and not ctx.final:
            failure = "the agent reached the step limit and did not call finish when asked for its report"
        if not ctx.final and any(e["result"] for e in ctx.ledger):  # keep what was recorded
            ctx.final = reports.from_ledger(ctx.ledger, f"No summary: {failure}. The results below were "
                                                        "recorded during the run, before it ended.")
        checks = await run_checks(ctx, plugin)
        await plugin.on_run_end(ctx)
        log.close()
        commit = (commit or "")[:7] or subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=cfg.code_root,
                                                      capture_output=True, text=True).stdout.strip()
        (out / "checks.json").write_text(json.dumps(checks, indent=2))
        (out / "meta.json").write_text(json.dumps({
            "model": model, "commit": commit, "base": base, "ha_version": ha_version, "domain": cfg.domain,
            "steps": used, "max_steps": max_steps, "vision": vision, "container_tz": ctx.state.get("container_tz"),
        }, indent=2))
        if ctx.final and "text" not in ctx.final:
            reports.check_evidence(ctx.final, reports.screenshots(out, reports.load_transcript(out)))
            (out / "report.json").write_text(ctx.scrubber.secrets_only(json.dumps(ctx.final, indent=2)))
            text = reports.render(ctx.final)
        elif ctx.final:  # the model sent free text instead of the parts
            text = ctx.final["text"]
        else:
            text = f"# No report\nNothing was recorded: {failure}.\n"
        (out / "report.md").write_text(ctx.scrubber.secrets_only(text))
    return out

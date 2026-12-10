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
    AGENT_REQUEST    JSON object of extra fields for every model request, e.g.
                     {"reasoning_effort": "high"}; merged over qa.toml's [agent.request]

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
the change claims or implies, including edge cases, and what each should do. Plan only \
what the change touches: a behaviour it leaves alone is not yours to test. Say what \
you expect concretely (the date, the string, the state), so it can be compared. Use the \
prepared test data first: where the tools offer prepared items that state what to \
expect, test those and take their expectations as given. Make up your own data only for \
what the prepared data does not cover. If three calls have not turned up data that sets a \
behaviour up, record it UNSURE, saying what data is missing, and move on: steps spent \
hunting are steps other behaviours do not get. An expectation must follow from the change, the \
notes below or a prepared item; if it rests on your own reading of a term they do not \
define, a result that differs is UNSURE, not FAIL.
2. For each behaviour: put the test data in place with the tools, set the HA time zone \
and the user's language/date/time format as needed, then check what the entities \
report (get_sensors){card_step}. Then call record_result for that behaviour straight \
away, before starting the next one. PASS only if what you observed matches what you \
planned to expect. FAIL if it differs, with the exact data that reproduces it. UNSURE \
if you cannot decide, with the values that disagree.{evidence_step} A behaviour that works but \
looks wrong in some small way is PASS, and goes in finish's findings.
3. When dates, times or numbers are involved, try at least three locale/format \
combinations, for example en-GB DMY 24h, en MDY 12h, and YMD. set_profile reports the \
locale the page really uses; if view_card says a screenshot is identical to an earlier one, \
your change did not reach the page, so do not count it as a pass.
4. Note anything wrong even if it is not related to the change: blank or raw values, \
placeholders, console errors, entities and the card disagreeing. A tool call that was \
refused is not by itself a finding about the integration: read the reason it gives and \
correct your call. If you still cannot find input it accepts, say so under not tested, \
with what you tried, and do not report the service as broken.
5. When the change adds or alters something a user sees or operates (a card option, a \
text box, a button, a dialog), test it as a user would, on the page. set_dashboard shows \
a card with the options the change adds; open_page and read_page return the page as a \
tree of elements with refs; click, type_text and press_key operate them. Checking the \
service or command behind a control does not show that the control works.
6. Call finish with a summary of at most four sentences, findings for anything else \
that is wrong, and what you could not test with the reason. The results are the ones you recorded. Do \
not record something as passed unless you observed it."""


FINISH_SOON = 5  # replies before the limit at which the model is told to wind down
FINISH_NOW = (f"Only {FINISH_SOON} replies are left. Stop starting new tests. Record every behaviour you have \
observed but not recorded (UNSURE if you could not settle it), then call finish. A run that ends without \
finish has no summary.")
WRAP_UP = ("Testing has ended: the step limit is reached. Only record_result and finish are available. In this \
reply, call record_result for any behaviour you observed but have not recorded, then call finish with your \
summary; anything you did not get to belongs in not_tested with the reason.")
LAST_CALL = ("This is your very last reply and only finish is available. Call finish now with your summary, "
             "findings and what you could not test.")
CLOSING = ("record_result", "finish")  # what the model may still call in the wrap-up turn
FAILING = ("{tool} has now failed {count} times in a row. Read the error instead of trying variations: "
           "if what you need does not exist, test something else or record the behaviour as UNSURE.")
REPEATED = ("This result is identical to the one {tool} returned at step {step}. Calling it again will not "
            "change it: try something else, or record the behaviour as UNSURE and move on.")
STUCK_AFTER = 8  # calls of one tool without a recorded result before the model is told to move on
STUCK = ("You have called {tool} {count} times since you last recorded a result. If you are still looking for "
         "data or a way to set this behaviour up, stop: record it UNSURE, saying what is missing, and go on to "
         "the next behaviour in your plan. The steps left are for the behaviours you have not tested yet.")
CUT_OFF = ("Your reply was cut off while you were still deliberating. Do not work it out again. Call \
record_result for the behaviour you were on: UNSURE, with the values that disagree, if you \
could not settle it. Then carry on, or call finish.")


def system_prompt(cfg: Config, plugin: Plugin) -> str:
    manifest = json.loads((cfg.integration_path / "manifest.json").read_text())
    card = bool(plugin.dashboard())
    card_step = " and what the dashboard shows (view_card)" if card else ""
    evidence_step = (" For every FAIL and UNSURE, and for a PASS where you have one, give as evidence the "
                     "file name of the screenshot that shows it.") if card else ""
    parts = [SYSTEM.format(name=manifest.get("name", cfg.domain), domain=cfg.domain, card_step=card_step,
                           evidence_step=evidence_step)]
    for notes in (plugin.prompt_notes(), cfg.notes):
        if notes.strip():
            parts.append(notes.strip())
    if cfg.scenarios:
        parts.append("Situations this integration is prone to get wrong. Plan one only if the change touches "
                     "what it exercises; leave the others out of the plan altogether, and do not list them as "
                     "not tested:\n" +
                     "\n".join(f"- {s}" for s in cfg.scenarios))
    return "\n\n".join(parts)


def request_fields(cfg: Config) -> dict:
    """Extra fields for every model request: qa.toml's [agent.request], then
    AGENT_REQUEST (a JSON object) over it. They may override temperature and
    max_tokens, but not the model, messages or tools."""
    fields = dict(cfg.request)
    raw = os.environ.get("AGENT_REQUEST", "").strip()
    if raw:
        extra = json.loads(raw)
        if not isinstance(extra, dict):
            raise ValueError("AGENT_REQUEST must be a JSON object")
        fields.update(extra)
    for key in ("model", "messages", "tools"):
        fields.pop(key, None)
    return fields


def local_commit(cfg: Config) -> str:
    """HEAD of the code under test, marked when the integration's folder has
    changes that are not committed, since those are what was tested."""
    git = lambda *a: subprocess.run(["git", *a], cwd=cfg.code_root, capture_output=True, text=True).stdout.strip()
    head = git("rev-parse", "--short", "HEAD")
    dirty = git("status", "--porcelain", "--", str(cfg.integration_path))
    return f"{head} + uncommitted" if head and dirty else head


async def run_checks(ctx: Session, plugin: Plugin) -> list[dict]:
    results = []
    for owner in (CoreChecks(), plugin):
        for name, fn in collect(owner, "_qa_check").items():
            entry = {"name": name, "description": " ".join((fn.__doc__ or "").split())}
            try:
                outcome = await fn(ctx)
                if isinstance(outcome, dict):  # {"passed": bool, "detail": str}
                    entry.update(status="pass" if outcome.get("passed", True) else "fail",
                                 detail=str(outcome.get("detail", "")))
                else:
                    failed = isinstance(outcome, str) or outcome is False
                    entry.update(status="fail" if failed else "pass",
                                 detail=outcome if isinstance(outcome, str) else "")
            except AssertionError as err:
                entry.update(status="fail", detail=str(err) or "assertion failed")
            except Exception as err:  # a broken check is not a failed check
                entry.update(status="error", detail=f"{type(err).__name__}: {err}")
            results.append(entry)
    return results


def stuck_note(unrecorded: dict[str, int], name: str) -> str | None:
    """Count a tool call and, when one tool has been called many times without a
    result being recorded, return what to tell the model. Recording a result
    starts the count again; the note repeats every few calls after the first."""
    if name in ("record_result", "plan", "finish"):
        if name == "record_result":
            unrecorded.clear()
        return None
    count = unrecorded[name] = unrecorded.get(name, 0) + 1
    if count >= STUCK_AFTER and (count - STUCK_AFTER) % 4 == 0:
        return STUCK.format(tool=name, count=count)
    return None


async def review(ctx: Session, url: str, headers: dict, timeout, fields: dict) -> dict:
    """Ask the model, with none of the run in front of it, whether each passed
    result's observation shows what was expected, and move a pass it answers
    "no" for to UNSURE. The model that tested tends to pass what it set out to
    see; read cold, the two texts side by side show when they disagree. A
    review that cannot be had changes nothing."""
    items = reports.review_items(ctx.final)
    if not items:
        return {"checked": 0, "downgraded": []}
    schema = {"type": "function", "function": {"name": "review", "description": "Give the verdicts.",
                                               "parameters": reports.REVIEW_PARAMETERS}}
    messages = [{"role": "system", "content": reports.REVIEW},
                {"role": "user", "content": json.dumps(items, indent=1)}]
    try:
        async with ctx.http.post(url, headers=headers, timeout=timeout,
                                 json={**fields, "messages": messages, "tools": [schema]}) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"model endpoint returned {resp.status}")
            reply = (await resp.json())["choices"][0]["message"]
        calls = reply.get("tool_calls") or []
        raw = calls[0]["function"]["arguments"] if calls else reply.get("content") or ""
        verdicts = (json.loads(raw) if isinstance(raw, str) else raw)["verdicts"]
    except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError, LookupError, ValueError, TypeError) as err:
        return {"checked": 0, "downgraded": [], "skipped": f"{type(err).__name__}: {err}"[:200]}
    return {"checked": len(items), "downgraded": reports.apply_review(ctx.final, verdicts), "verdicts": verdicts}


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
        await ctx.restore_dashboard()  # cards an earlier run chose do not carry over
        ha_version = (await ctx.ha.rest("GET", "/api/config")).get("version")
        await plugin.on_run_start(ctx)
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        timeout = aiohttp.ClientTimeout(total=float(os.environ.get("AGENT_TIMEOUT") or 900))
        max_tokens = int(os.environ.get("AGENT_MAX_TOKENS") or 16000)
        extra = request_fields(cfg)
        if extra:
            print(f"Extra request fields: {', '.join(sorted(extra))}", flush=True)
        failure = None

        # Every model reply is a step. After max_steps comes a wrap-up reply in which only
        # record_result and finish are offered, so what the model was on still gets recorded;
        # if that reply does not call finish, one last reply offers finish alone.
        allowed: tuple[str, ...] = ()
        seen: dict[str, int] = {}  # tool name + result -> the step that first returned it
        failures: dict[str, int] = {}  # tool name -> errors in a row
        unrecorded: dict[str, int] = {}  # tool name -> calls since a result was last recorded
        for step in range(max_steps + 2):
            ctx.step = step
            closing = step >= max_steps
            if step == max_steps:
                allowed = CLOSING
                messages.append({"role": "user", "content": WRAP_UP})
                print(f"[{step}] step limit reached; asking for the report", flush=True)
            elif step == max_steps + 1:
                allowed = ("finish",)
                messages.append({"role": "user", "content": LAST_CALL})
                print(f"[{step}] no finish yet; last call", flush=True)
            elif step == max_steps - FINISH_SOON:
                messages.append({"role": "user", "content": FINISH_NOW})
            if allowed:
                schemas = [sc for sc in schemas if sc["function"]["name"] in allowed]
            try:
                async with ctx.http.post(f"{base_url}/chat/completions", headers=headers, timeout=timeout,
                                         json={"temperature": 0.2, "max_tokens": max_tokens, **extra,
                                               "model": model, "messages": messages, "tools": schemas}) as resp:
                    if resp.status >= 400:
                        raise RuntimeError(f"model endpoint returned {resp.status}: {(await resp.text())[:300]}")
                    body = await resp.json()
                    choice = body["choices"][0]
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
            entry = {"step": step, "assistant": msg}
            # The model's thinking, where the server returns it; kept for the transcript, not sent back.
            reasoning = reply.get("reasoning_content") or reply.get("reasoning")
            if reasoning:
                entry["reasoning"] = reasoning[:20_000]  # a longer line would be cut and unreadable
            if body.get("usage"):
                entry["usage"] = body["usage"]
            record(entry)
            if not reply.get("tool_calls"):
                cut = choice.get("finish_reason") == "length"
                if cut:
                    print(f"[{step}] reply cut off at {max_tokens} tokens", flush=True)
                messages.append({"role": "user", "content": CUT_OFF if cut else
                                 "Call finish with your report." if closing else
                                 "Use the tools to keep testing, or call finish with your report."})
                continue
            images = []
            for call in reply["tool_calls"]:
                name, raw = call["function"]["name"], call["function"].get("arguments") or "{}"
                params = None
                try:
                    params = json.loads(raw)
                    if name not in tools:
                        raise KeyError(f"unknown tool {name}")
                    if closing and name not in allowed:
                        raise RuntimeError(f"testing has ended; only {' and '.join(allowed)} available")
                    result = await tools[name][0](ctx, **params)
                except Exception as err:  # tool errors go back to the model
                    result = {"error": f"{type(err).__name__}: {err}"}
                print(f"[{step}] {name} {raw[:120]}", flush=True)
                record({"step": step, "tool": name, "args": raw, "result": result})
                content = result if isinstance(result, str) else json.dumps(result, default=str)
                if isinstance(result, dict) and "error" in result and set(result) == {"error"}:
                    failures[name] = failures.get(name, 0) + 1
                    if failures[name] >= 3:  # different errors each time escape the repeat check below
                        content += "\n\n" + FAILING.format(tool=name, count=failures[name])
                else:
                    failures[name] = 0
                note = stuck_note(unrecorded, name)
                if note:
                    content += "\n\n" + note
                    record({"step": step, "stuck_on": name, "calls": unrecorded[name]})
                key = f"{name}\n{content}"
                if key in seen and seen[key] != step:  # same answer as before: the model is going in circles
                    content += "\n\n" + REPEATED.format(tool=name, step=seen[key])
                    record({"step": step, "repeat_of": seen[key], "repeated_tool": name})
                seen.setdefault(key, step)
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
        if not ctx.final and ctx.ledger:  # keep what was planned and recorded
            ctx.final = reports.from_ledger(ctx.ledger, f"No summary: {failure}. The results below were "
                                                        "recorded during the run, before it ended.")
        reviewed = None
        if ctx.final and not failure:
            reviewed = await review(ctx, f"{base_url}/chat/completions", headers, timeout,
                                    {"temperature": 0, "max_tokens": max_tokens, **extra, "model": model})
            record({"review": reviewed})
            if reviewed.get("downgraded"):
                print(f"Review: moved {', '.join(reviewed['downgraded'])} from passed to could not test", flush=True)
        checks = await run_checks(ctx, plugin)
        await plugin.on_run_end(ctx)
        log.close()
        commit = (commit or "")[:7] or local_commit(cfg)
        (out / "checks.json").write_text(json.dumps(checks, indent=2))
        (out / "meta.json").write_text(json.dumps({
            "model": model, "commit": commit, "base": base, "ha_version": ha_version, "domain": cfg.domain,
            "steps": step + 1, "max_steps": max_steps, "vision": vision, "container_tz": ctx.state.get("container_tz"),
            "request": extra, "review": reviewed,
        }, indent=2))
        if ctx.final:
            reports.check_evidence(ctx.final, reports.screenshots(out, reports.load_transcript(out)))
            (out / "report.json").write_text(ctx.scrubber.secrets_only(json.dumps(ctx.final, indent=2)))
            text = reports.render(ctx.final)
        else:
            text = f"# No report\nNothing was recorded: {failure}.\n"
        (out / "report.md").write_text(ctx.scrubber.secrets_only(text))
    return out

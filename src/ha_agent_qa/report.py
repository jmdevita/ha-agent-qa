"""The agent's final report as data.

Results are collected in a ledger that the core owns, as the run goes:

* ``plan`` writes down each behaviour and what it should do, before it is
  tested. What is expected cannot be changed afterwards.
* ``record_result`` records one behaviour's result as soon as it is tested.
* ``finish`` adds the summary, other findings and what could not be tested.

So each verdict is made while its evidence is fresh, the expectation is fixed
before the observation, and a run that is cut off keeps what it recorded. The
core lays out ``report.md`` and the PR comment from the ledger, so every
integration's comment has the same shape and a result can only be PASS, FAIL
or UNSURE.

A model that skips the ledger and hands ``finish`` its results, or free text
in ``report``, is still accepted.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

RESULTS = ("PASS", "FAIL", "UNSURE")
_RESULT = re.compile("|".join(RESULTS))

_TEXT = {"type": "string"}

#: JSON schema of ``plan``'s arguments, shown to the model.
PLAN_PARAMETERS = {
    "type": "object",
    "properties": {
        "behaviours": {
            "type": "array",
            "description": "The behaviours to test, one entry each.",
            "items": {
                "type": "object",
                "properties": {
                    "behaviour": {**_TEXT, "description": "What will be tested, in a few words"},
                    "expected": {**_TEXT, "description": "What the change says should happen, concretely "
                                                         "enough to compare with what you will observe"},
                },
                "required": ["behaviour", "expected"],
            },
        },
    },
    "required": ["behaviours"],
}

#: JSON schema of ``finish``'s arguments, shown to the model.
FINISH_PARAMETERS = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "At most four sentences: does the change do what it claims, and should anything "
                           "found hold up the merge. No lists, no restating of the setup.",
        },
        "findings": {
            "type": "array",
            "description": "Anything wrong that is not a failed behaviour: cosmetic problems, raw or blank "
                           "values, problems that are not part of the change.",
            "items": {
                "type": "object",
                "properties": {
                    "title": _TEXT,
                    "detail": {**_TEXT, "description": "What was seen and what was expected instead"},
                    "repro": _TEXT,
                },
                "required": ["title"],
            },
        },
        "not_tested": {
            "type": "array",
            "description": "Behaviours of the change that could not be tested.",
            "items": {
                "type": "object",
                "properties": {"behaviour": _TEXT, "reason": {**_TEXT, "description": "Why it could not be tested"}},
                "required": ["behaviour", "reason"],
            },
        },
    },
    "required": ["summary"],
}


def add_planned(ledger: list[dict], behaviours) -> list[dict]:
    """Add behaviours to the ledger, each with what is expected of it."""
    added = []
    for item in behaviours if isinstance(behaviours, list) else []:
        if not isinstance(item, dict) or not _text(item.get("behaviour")) or not _text(item.get("expected")):
            continue
        entry = {"id": f"B{len(ledger) + 1}", "behaviour": _text(item["behaviour"]), "expected": _text(item["expected"]),
                 "setup": "", "observed": "", "result": "", "repro": "", "evidence": "", "step": None}
        ledger.append(entry)
        added.append(entry)
    if not added:
        raise ValueError("plan needs `behaviours`, each with `behaviour` and `expected`")
    return added


def record(ledger: list[dict], id, result, observed, setup=None, repro=None, evidence=None, step=None) -> dict:
    """Record one planned behaviour's result. It may be recorded again after
    a retest; what was expected stays as planned."""
    entry = next((e for e in ledger if e["id"].lower() == _text(id).lower()), None)
    if entry is None:
        known = ", ".join(e["id"] for e in ledger) or "none: call plan first"
        raise ValueError(f"no planned behaviour {id!r} (planned: {known})")
    found = _RESULT.fullmatch(_text(result).upper())
    if not found:
        raise ValueError("result must be PASS, FAIL or UNSURE")
    if not _text(observed):
        raise ValueError("observed is required: the exact strings you saw, or for UNSURE why it cannot be decided")
    entry.update(result=found.group(0), observed=_text(observed), setup=_text(setup), repro=_text(repro),
                 evidence=_text(evidence), step=step)
    return entry


def from_ledger(ledger: list[dict], summary=None, findings=None, not_tested=None) -> dict:
    """The final report from the ledger. Planned behaviours with no recorded
    result are listed as not tested, never as passed."""
    extra = [i for i in (not_tested if isinstance(not_tested, list) else [])]
    said = json.dumps(extra, default=str)  # the model's own reason for a planned item replaces ours
    skipped = [{"behaviour": e["behaviour"], "reason": "Planned, but no result was recorded"}
               for e in ledger if not e["result"] and not re.search(rf"\b{re.escape(str(e['id']))}\b", said)]
    return normalize(summary, [e for e in ledger if e["result"]], findings, extra + skipped)


def _untested(item) -> dict:
    """One "could not test" entry as {behaviour, reason}. A model that sends a
    plain sentence usually puts the reason after a dash or in brackets at the
    end; split it there so the reason gets its own column."""
    if isinstance(item, dict):
        return {"behaviour": _text(item.get("behaviour")), "reason": _text(item.get("reason"))}
    text = _text(item)
    for pattern in (r"^(.+?)\s+[—–]\s+(.+)$", r"^(.+?)\s+-\s+(.+)$", r"^(.+?)\s*\(([^()]+)\)\.?$", r"^(.+?):\s+(.+)$"):
        found = re.match(pattern, text, flags=re.S)
        if found:
            return {"behaviour": found.group(1).strip(), "reason": found.group(2).strip().rstrip(".")}
    return {"behaviour": text, "reason": ""}


def _text(value) -> str:
    return str(value).strip() if value is not None else ""


def normalize(summary=None, results=None, findings=None, not_tested=None, report=None) -> dict:
    """Check and tidy ``finish``'s arguments. Raises ValueError, which goes
    back to the model, when there is nothing usable.

    Returns ``{"summary", "results", "findings", "not_tested"}``, or
    ``{"text": ...}`` for a free-text report.
    """
    rows = []
    for item in results if isinstance(results, list) else []:
        if not isinstance(item, dict):
            continue
        found = _RESULT.search(_text(item.get("result")).upper())
        rows.append({
            "behaviour": _text(item.get("behaviour")) or _text(item.get("setup")) or "(unnamed)",
            "setup": _text(item.get("setup")),
            "expected": _text(item.get("expected")),
            "observed": _text(item.get("observed")),
            # A result the core cannot read is not a pass.
            "result": found.group(0) if found else "UNSURE",
            "repro": _text(item.get("repro")),
            "evidence": _text(item.get("evidence")),
            "step": item.get("step") if isinstance(item.get("step"), int) else None,
        })
    if not rows:
        if _text(report):
            return {"text": _text(report)}
        raise ValueError("no results recorded: call plan, then record_result for each behaviour you "
                         "tested, then finish")
    if not _text(summary):
        raise ValueError("finish needs a `summary` of at most four sentences")

    notes = []
    for item in findings if isinstance(findings, list) else []:
        if isinstance(item, dict):
            entry = {"title": _text(item.get("title")), "detail": _text(item.get("detail")),
                     "repro": _text(item.get("repro"))}
        else:
            entry = {"title": _text(item), "detail": "", "repro": ""}
        if entry["title"] or entry["detail"]:
            notes.append(entry)
    skipped = []
    for item in not_tested if isinstance(not_tested, list) else []:
        entry = _untested(item)
        if entry["behaviour"]:
            skipped.append(entry)
    return {"summary": _text(summary), "results": rows, "findings": notes, "not_tested": skipped}


def load_transcript(run: Path) -> list[dict]:
    path = run / "transcript.jsonl"
    records = []
    for line in path.read_text().splitlines() if path.exists() else []:
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a record cut at the size limit
    return records


def screenshots(run: Path, records: list[dict]) -> dict[str, dict]:
    """The screenshots that exist in the run, by file name, each with the step
    of the view_card call that took it and the card text it returned."""
    found = {}
    for rec in records:
        result = rec.get("result")
        if rec.get("tool") != "view_card" or not isinstance(result, dict):
            continue
        name = result.get("screenshot")
        if isinstance(name, str) and (run / name).is_file():
            found[name] = {"step": rec.get("step"), "cards": result.get("cards") or []}
    return found


def check_evidence(data: dict, shots: dict[str, dict]) -> None:
    """Keep a result's evidence only if it names a screenshot of this run, so
    an invented file name never becomes a pointer. The core can tell that the
    file exists, not that it shows what the model says it shows."""
    for row in data["results"]:
        name = Path(row.get("evidence") or "").name  # the model may add a folder
        if name and name not in shots and f"{name}.png" in shots:
            name += ".png"
        row["evidence"] = name if name in shots else ""


def counts(data: dict) -> dict[str, int]:
    return {r: sum(1 for row in data["results"] if row["result"] == r) for r in RESULTS}


def by_result(data: dict, result: str) -> list[dict]:
    return [row for row in data["results"] if row["result"] == result]


def cell(text) -> str:
    """Text for one table cell or one line."""
    return " ".join(str(text if text is not None else "").split()).replace("|", "\\|")


def code(text: str) -> str:
    """Reproduction data: inline when it is one short line, else a block."""
    text = text.strip()
    if "\n" not in text and len(text) <= 300:
        return "`" + text.replace("`", "'") + "`"
    return "\n```text\n" + text.replace("```", "'''") + "\n```"


def evidence_order(data: dict) -> list[str]:
    """The screenshots results point at, most important first: those behind
    failed results, then unsure, then passed."""
    names = []
    for result in ("FAIL", "UNSURE", "PASS"):
        for row in by_result(data, result):
            if row.get("evidence") and row["evidence"] not in names:
                names.append(row["evidence"])
    return names


def shot(name: str, links: dict | None) -> str:
    """A screenshot's file name, as a link when there is somewhere to link to:
    the screenshot's own URL if it has one, else the run's artifact (key None)."""
    if not name:
        return ""
    url = (links or {}).get(name) or (links or {}).get(None)
    return f"[`{name}`]({url})" if url else f"`{name}`"


def results_table(rows: list[dict], links: dict | None = None, repro: bool = False) -> list[str]:
    """Passed or failed results as a table. The Screenshot column appears only
    when a result has one."""
    shown = any(r.get("evidence") for r in rows)
    keys = ["behaviour"] + (["setup"] if any(r["setup"] for r in rows) else []) + ["expected", "observed"]
    head = ["#", *(k.capitalize() for k in keys)] + (["Repro"] if repro else []) + (["Screenshot"] if shown else [])
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for i, r in enumerate(rows, 1):
        cells = [str(i), *(cell(r[k]) for k in keys)]
        if repro:
            cells.append("`" + cell(r["repro"]).replace("`", "'") + "`" if r["repro"] else "")
        if shown:
            cells.append(shot(r.get("evidence"), links))
        out.append("| " + " | ".join(cells) + " |")
    return out + [""]


def untested(data: dict) -> list[dict]:
    """What could not be tested: results the agent was unsure of, planned
    behaviours never recorded, and what the agent says it could not reach."""
    rows = [{"behaviour": r["behaviour"], "reason": r["observed"] or "Could not be decided",
             "evidence": r.get("evidence", "")} for r in by_result(data, "UNSURE")]
    for note in data["not_tested"]:
        note = _untested(note)  # a plain string in a report written by an earlier version
        rows.append({**note, "reason": note["reason"] or "No reason given", "evidence": ""})
    return rows


def untested_table(rows: list[dict], links: dict | None = None) -> list[str]:
    shown = any(r["evidence"] for r in rows)
    head = ["#", "Behaviour", "Why"] + (["Screenshot"] if shown else [])
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for i, r in enumerate(rows, 1):
        cells = [str(i), cell(r["behaviour"]), cell(r["reason"])] + ([shot(r["evidence"], links)] if shown else [])
        out.append("| " + " | ".join(cells) + " |")
    return out + [""]


def verdict(data: dict, checks: list[dict] | None = None) -> str:
    """One line, worked out by the core from the counts: it never says more
    than the results and checks do."""
    failed = len(by_result(data, "FAIL"))
    passed = len(by_result(data, "PASS"))
    skipped = len(untested(data))
    broken = [c for c in checks or [] if c["status"] != "pass"]
    s = lambda n: "" if n == 1 else "s"
    if failed:
        head = f"❌ {failed} behaviour{s(failed)} failed"
    elif broken:
        head = f"❌ {len(broken)} harness check{s(len(broken))} failed"
    elif skipped:
        head = f"⚠️ Nothing failed, but {skipped} behaviour{s(skipped)} could not be tested"
    else:
        head = f"✅ All {passed} behaviour{s(passed)} tested passed"
    parts = [f"{passed} passed"] + ([] if failed else ["0 failed"]) + (
        [f"{skipped} could not be tested"] if skipped and failed or not skipped else [])
    if checks:
        parts.append(f"harness checks {len(checks) - len(broken)}/{len(checks)}")
    return f"**Verdict:** {head} · " + " · ".join(parts)


def finding_lines(findings: list[dict]) -> list[str]:
    out = []
    for f in findings:
        title = cell(f["title"]).rstrip(".")
        line = f"- **{title}.**" if title else "-"
        if f["detail"]:
            line += f" {cell(f['detail'])}"
        if f["repro"]:
            line += f" Repro: {code(f['repro'])}"
        out.append(line)
    return out + [""]


def render(data: dict) -> str:
    """The whole report as markdown, for ``report.md`` in the run directory."""
    out = ["# Agent QA report", "", "## Summary", "", data["summary"], "", verdict(data), ""]
    for result, title in (("PASS", "Passed"), ("FAIL", "Failed")):
        rows = by_result(data, result)
        if rows and result == "FAIL":
            skipped = untested(data)
            if skipped:
                out += [f"## Could not test ({len(skipped)})", "", *untested_table(skipped)]
        if rows:
            out += [f"## {title} ({len(rows)})", "", *results_table(rows, repro=result == "FAIL")]
    if not by_result(data, "FAIL") and untested(data):
        out += [f"## Could not test ({len(untested(data))})", "", *untested_table(untested(data))]
    if data["findings"]:
        out += [f"## Other findings ({len(data['findings'])})", "", *finding_lines(data["findings"])]
    return "\n".join(out)

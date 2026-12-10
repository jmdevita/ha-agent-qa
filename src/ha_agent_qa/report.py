"""The agent's final report as data.

Results are collected in a ledger that the core owns, as the run goes:

* ``plan`` writes down each behaviour and what it should do, before it is
  tested. What is expected cannot be changed afterwards.
* ``record_result`` records one behaviour's result as soon as it is tested.
* ``finish`` adds the summary, other findings and what could not be tested.

So each verdict is made while its evidence is fresh, the expectation is fixed
before the observation, and a run that is cut off keeps what it recorded. The
ledger is the only source of results: the core lays out ``report.md`` and the
PR comment from it, so every integration's comment has the same shape and a
result can only be PASS, FAIL or UNSURE.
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
                           "values, problems that are not part of the change. Only what you saw in this run "
                           "and believe is wrong: leave out what works as intended and what you did not check.",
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
            "description": "Behaviours the change claims that you did not plan or record and could not "
                           "test. Leave out anything you recorded as UNSURE (it is already listed with your "
                           "reason) and anything the change does not touch.",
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


def record(ledger: list[dict], id, result, observed, setup=None, repro=None, evidence=None, step=None,
           data: dict | None = None) -> dict:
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
                 evidence=_text(evidence), step=step, data=data)
    return entry


def from_ledger(ledger: list[dict], summary=None, findings=None, not_tested=None) -> dict:
    """The final report from the ledger. Planned behaviours with no recorded
    result are listed as not tested, never as passed.

    Returns ``{"summary", "results", "findings", "not_tested"}``. Raises
    ValueError, which goes back to the model, when the summary is missing.
    """
    results = [e for e in ledger if e["result"]]
    if not _text(summary):
        raise ValueError("finish needs a `summary` of at most four sentences")
    notes = []
    for item in findings if isinstance(findings, list) else []:
        item = item if isinstance(item, dict) else {"title": item}
        entry = {"title": _text(item.get("title")), "detail": _text(item.get("detail")), "repro": _text(item.get("repro"))}
        if entry["title"] or entry["detail"]:
            notes.append(entry)
    skipped = []
    for item in not_tested if isinstance(not_tested, list) else []:
        item = item if isinstance(item, dict) else {"behaviour": item}
        if _text(item.get("behaviour")):
            skipped.append({"behaviour": _text(item["behaviour"]), "reason": _text(item.get("reason"))})
    skipped = [n for n in skipped if not _restates(n, [e for e in results if e["result"] == "UNSURE"])]
    said = json.dumps(skipped)  # a planned behaviour the model already explained is not listed twice
    skipped += [{"behaviour": e["behaviour"], "reason": "Planned, but no result was recorded"}
                for e in ledger if not e["result"] and not re.search(rf"\b{re.escape(e['id'])}\b", said)]
    return {"summary": _text(summary), "results": results, "findings": notes, "not_tested": skipped}


_STOP = {"the", "and", "for", "with", "that", "this", "are", "was", "not", "but", "its", "from", "into", "can",
         "could", "all", "any", "also", "when", "while", "then", "than", "part"}
_COVERED = 0.75  # share of a note's words found in the UNSURE behaviours for it to count as a repeat


def _words(text: str) -> set[str]:
    """The words of a behaviour that carry its subject, roughly stemmed so
    that "clears" and "clearing", "message" and "messages" compare equal."""
    out = set()
    for word in re.findall(r"[a-z0-9_]+", text.lower()):
        for suffix in ("ing", "ed", "es", "s"):
            if word.endswith(suffix) and len(word) - len(suffix) >= 3:
                word = word[: -len(suffix)]
                break
        if len(word) >= 3 and word not in _STOP:
            out.add(word)
    return out


def _restates(note: dict, unsure: list[dict]) -> bool:
    """Whether a not_tested note only repeats behaviours already recorded as
    UNSURE, which the report lists as untested with the reason given then.
    It does when it names one by id, or when its words are those of the
    UNSURE behaviours: one note often sums up several of them."""
    if not unsure:
        return False
    if any(re.search(rf"\b{re.escape(e['id'])}\b", note["behaviour"], re.I) for e in unsure):
        return True
    words = _words(note["behaviour"])
    known = set().union(*(_words(e["behaviour"]) for e in unsure))
    return bool(words) and len(words & known) / len(words) >= _COVERED


def _text(value) -> str:
    return str(value).strip() if value is not None else ""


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
    of the tool call that took it and, for view_card, the card text it returned."""
    found = {}
    for rec in records:
        result = rec.get("result")
        if not rec.get("tool") or not isinstance(result, dict):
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
        row["evidence"] = next((n for n in _shot_names(row.get("evidence")) if n in shots), "")


def _shot_names(evidence) -> list[str]:
    """The file names in what the model gave as evidence. It may name several
    (the first one of this run is kept), add a folder, or leave off .png."""
    names = []
    for part in re.split(r"[,;\s]+", str(evidence or "")):
        name = Path(part.strip("`'\"()[]")).name
        if name:
            names += [name] if name.lower().endswith(".png") else [name, f"{name}.png"]
    return names


#: JSON schema of the review's answer.
REVIEW_PARAMETERS = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "description": "One entry for every item given.",
            "items": {
                "type": "object",
                "properties": {
                    "id": _TEXT,
                    "met": {"type": "string", "enum": ["yes", "partly", "no"]},
                    "why": {**_TEXT, "description": "One sentence, quoting the words that decide it"},
                },
                "required": ["id", "met", "why"],
            },
        },
    },
    "required": ["verdicts"],
}

REVIEW = """A tester recorded each item below as PASS. For each one you get what was expected and what the \
tester wrote down as observed. Decide from those two texts alone, without guessing what the software does:

- "yes": the observation shows that what was expected happened.
- "partly": it shows some of what was expected and is silent on the rest.
- "no": the observation describes something other than what was expected, or says it did not happen, or \
was not tested. Example: expected "offers the matching carriers as choices", observed "left an empty search \
box, typing filters the list" is "no", because a search box is not the choices that were expected.

Call review with a verdict for every item."""


def review_items(data: dict) -> list[dict]:
    """What a review needs of each passed result."""
    return [{"id": r["id"], "behaviour": r["behaviour"], "expected": r["expected"], "observed": r["observed"]}
            for r in by_result(data, "PASS")]


def apply_review(data: dict, verdicts) -> list[str]:
    """Turn a PASS into UNSURE where the review found that the observation does
    not show what was expected, and note on a PASS what the observation leaves
    out where it shows only part. Nothing is ever upgraded. Returns the ids
    moved to UNSURE."""
    rows = {r["id"]: r for r in by_result(data, "PASS")}
    changed = []
    for verdict in verdicts if isinstance(verdicts, list) else []:
        row = rows.get(_text(verdict.get("id"))) if isinstance(verdict, dict) else None
        met = str(verdict.get("met")).strip().lower() if row else ""
        if met not in ("no", "partly"):
            continue
        row["review"] = _text(verdict.get("why")) or "no reason given"
        if met == "no":
            row["result"] = "UNSURE"
            changed.append(row["id"])
    if changed:
        many = len(changed) != 1
        data["summary"] = (f"{data['summary']} A review of the recorded results moved {len(changed)} "
                           f"pass{'es' if many else ''} to could not test, because what was observed does not "
                           f"show what was expected.").strip()
    return changed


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


def agent_made(row: dict) -> bool:
    return bool((row.get("data") or {}).get("made_by_agent"))


def data_label(row: dict) -> str:
    data = row.get("data") or {}
    if not data:
        return ""
    return "made by the agent" if data.get("made_by_agent") else f"prepared: {data.get('source', '')}".rstrip(": ")


def made_note(fails: list[dict]) -> list[str]:
    """Above the failed results: how many rest on data the agent made, whose
    expected values are the agent's own reading."""
    made = sum(1 for r in fails if agent_made(r))
    if not made:
        return []
    which = "it rests" if len(fails) == 1 else ("all rest" if made == len(fails) else f"{made} of these rest")
    return [f"⚠️ {which.capitalize()} on test data the agent made itself, so what it expected is its own reading "
            "of the change: check that before treating it as a bug.", ""]


def results_table(rows: list[dict], links: dict | None = None, repro: bool = False) -> list[str]:
    """Passed or failed results as a table. The Screenshot column appears only
    when a result has one, the Data column only when a result rests on data
    the agent made."""
    shown = any(r.get("evidence") for r in rows)
    sourced = any(agent_made(r) for r in rows)
    noted = any(r.get("review") for r in rows if r["result"] == "PASS")
    keys = ["behaviour"] + (["setup"] if any(r["setup"] for r in rows) else []) + ["expected", "observed"]
    head = (["#", *(k.capitalize() for k in keys)] + (["Review"] if noted else []) + (["Data"] if sourced else [])
            + (["Repro"] if repro else []) + (["Screenshot"] if shown else []))
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for i, r in enumerate(rows, 1):
        cells = [str(i), *(cell(r[k]) for k in keys)]
        if noted:
            cells.append(f"⚠️ Only partly shown: {cell(r['review'])}" if r.get("review") else "")
        if sourced:
            cells.append(("⚠️ " if agent_made(r) else "") + cell(data_label(r)))
        if repro:
            cells.append("`" + cell(r["repro"]).replace("`", "'") + "`" if r["repro"] else "")
        if shown:
            cells.append(shot(r.get("evidence"), links))
        out.append("| " + " | ".join(cells) + " |")
    return out + [""]


def untested(data: dict) -> list[dict]:
    """What could not be tested: results the agent was unsure of, planned
    behaviours never recorded, and what the agent says it could not reach."""
    rows = [{"behaviour": r["behaviour"], "reason": _unsure_reason(r),
             "evidence": r.get("evidence", "")} for r in by_result(data, "UNSURE")]
    for note in data["not_tested"]:
        rows.append({**note, "reason": note["reason"] or "No reason given", "evidence": ""})
    return rows


def _unsure_reason(row: dict) -> str:
    if row.get("review"):
        return (f"Recorded as passed, but the observation does not show what was expected ({row['review']}) "
                f"Expected: {row['expected']} Observed: {row['observed']}")
    return row["observed"] or "Could not be decided"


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
    if not data["results"]:
        head = "⚠️ Nothing was tested"
    elif failed:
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
            out += [f"## {title} ({len(rows)})", "", *(made_note(rows) if result == "FAIL" else []), *results_table(rows, repro=result == "FAIL")]
    if not by_result(data, "FAIL") and untested(data):
        out += [f"## Could not test ({len(untested(data))})", "", *untested_table(untested(data))]
    if data["findings"]:
        out += [f"## Other findings ({len(data['findings'])})", "", *finding_lines(data["findings"])]
    return "\n".join(out)

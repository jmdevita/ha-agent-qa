"""Turn a run directory into one PR comment in markdown.

The comment follows one template for every integration, in this order:

1. a line naming the model, commit, Home Assistant version and steps;
2. the model's summary, at most a few sentences;
3. a verdict line the core works out from the counts;
4. the harness checks, collapsed (open when one fails);
5. Passed, collapsed, as a table;
6. Could not test, collapsed, as a table: results the agent was unsure of,
   planned behaviours with no result, and what it says it could not reach;
7. Failed, open, as a table with reproduction data;
8. other findings, collapsed.

Under Failed and Could not test, a result with a screenshot also quotes the
card's text from that moment, so it reads without opening the picture.

Empty sections are left out. A screenshot named by a result is a link when the
caller says where it was uploaded. The comment starts with a marker line so a
later run edits the same comment. Every part goes through the public scrubber.

A run where nothing was recorded has no report.json; the comment then says
why and shows the harness checks.

Nothing here posts anything.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import report as reports
from .config import Config
from .plugin import Plugin
from .report import load_transcript
from .safety import Scrubber

MAX_CHARS = 60_000  # GitHub's comment limit is 65,536
MAX_SUMMARY = 1200  # characters of the model's summary shown at the top
MAX_QUOTE = 1500  # characters of card text quoted under one failed or unsure result
ICON = {"pass": "✅", "fail": "❌", "error": "⚠️"}


def card_views(records: list[dict]) -> list[dict]:
    """Each successful view_card call, with the browser console errors it saw."""
    views = []
    for rec in records:
        result = rec.get("result")
        if rec.get("tool") == "view_card" and isinstance(result, dict) and "error" not in result:
            views.append({"errors": result.get("console_errors") or []})
    return views


def cell(text) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def _details(title: str, body: list[str], open_: bool = False) -> list[str]:
    return [f"<details{' open' if open_ else ''}><summary>{title}</summary>\n", *body, "\n</details>\n"]


def _checks_section(checks: list[dict], failed: list[dict]) -> list[str]:
    rows = ["| Check | Result | Detail |", "|---|---|---|"]
    for c in checks:
        rows.append(f"| {cell(c.get('description') or c['name'])} | {ICON.get(c['status'], '?')} {c['status']} | "
                    f"{cell(c.get('detail', ''))[:600]} |")
    return _details(f"<b>Harness checks</b> {len(checks) - len(failed)}/{len(checks)}", rows, open_=bool(failed))


def _card_quotes(rows: list[dict], shots: dict[str, dict], links: dict) -> list[str]:
    """Under a table, the card's text at the time of each row's screenshot, so a
    failed or unsure result can be read without opening the picture. Numbered
    as in the table."""
    out = []
    for i, row in enumerate(rows, 1):
        name = row.get("evidence") or ""
        text = "\n\n".join(str(c) for c in (shots.get(name) or {}).get("cards") or []).strip()
        if not text:
            continue
        if len(text) > MAX_QUOTE:
            text = text[:MAX_QUOTE].rsplit("\n", 1)[0] + "\n…"
        out += [f"**#{i}**, what the card showed ({reports.shot(name, links)}):", "",
                "```text", text.replace("```", "'''"), "```", ""]
    return out


def _template(data: dict, checks: list[dict], failed: list[dict], errors: int, notes: str | None,
              links: dict, shots: dict[str, dict]) -> list[str]:
    """The comment's body for a report given in parts: summary, verdict,
    harness checks, then passed, could not test and failed, each as a table.
    Failed is open; the rest is collapsed; empty sections are left out. Failed
    and unsure rows with a screenshot also quote the card's text."""
    summary = " ".join(data["summary"].split())
    if len(summary) > MAX_SUMMARY:
        summary = summary[:MAX_SUMMARY].rsplit(" ", 1)[0] + " …"
    line = reports.verdict(data, checks)
    if errors:
        line += f" · {errors} console error{'s' if errors != 1 else ''}"
    out = [summary, "", line, ""]
    if notes:
        out += ["### Checked by a reviewer\n", notes.strip(), ""]
    if checks:
        out += _checks_section(checks, failed)
    passed, fails, skipped = reports.by_result(data, "PASS"), reports.by_result(data, "FAIL"), reports.untested(data)
    if passed:
        out += _details(f"<b>✅ Passed ({len(passed)})</b>", reports.results_table(passed, links))
    if skipped:
        out += _details(f"<b>❓ Could not test ({len(skipped)})</b>",
                        reports.untested_table(skipped, links) + _card_quotes(skipped, shots, links))
    if fails:
        out += _details(f"<b>❌ Failed ({len(fails)})</b>",
                        reports.made_note(fails) + reports.results_table(fails, links, repro=True)
                        + _card_quotes(fails, shots, links), open_=True)
    if data["findings"]:
        out += _details(f"<b>🔎 Other findings ({len(data['findings'])})</b>", reports.finding_lines(data["findings"]))
    return out


def build(run: Path, cfg: Config, plugin: Plugin, scrubber: Scrubber, notes: str | None = None, *,
          artifact_url: str | None = None, run_url: str | None = None,
          screenshot_urls: dict[str, str] | None = None, artifact_name: str | None = None) -> str:
    """``artifact_url`` is where the whole run was uploaded, ``run_url`` the CI
    run, and ``screenshot_urls`` maps a screenshot's file name to where that
    one file was uploaded. A screenshot links to its own URL, else to the
    artifact, else it is plain text."""
    meta = json.loads((run / "meta.json").read_text()) if (run / "meta.json").exists() else {}
    checks = json.loads((run / "checks.json").read_text()) if (run / "checks.json").exists() else []
    data = json.loads((run / "report.json").read_text()) if (run / "report.json").exists() else None
    records = load_transcript(run)
    steps = meta.get("steps") or (max((r.get("step", 0) for r in records), default=0) + 1)
    views = card_views(records)
    errors = sum(len(v["errors"]) for v in views)
    failed = [c for c in checks if c["status"] != "pass"]

    out = ["## 🤖 Agent QA (advisory)", ""]
    facts = [f"`{meta.get('model', 'unknown model')}`", f"commit `{meta.get('commit', '?')}`"]
    if meta.get("ha_version"):
        facts.append(f"HA {meta['ha_version']}")
    facts.append(f"{steps} steps")
    out.append("<sub>" + " · ".join(facts) + "</sub>")
    out.append("")
    if data:
        shots = reports.screenshots(run, records)
        reports.check_evidence(data, shots)
        out += _template(data, checks, failed, errors, notes, {**(screenshot_urls or {}), None: artifact_url}, shots)
    else:  # nothing was recorded; report.md says why
        report = (run / "report.md").read_text() if (run / "report.md").exists() else ""
        reason = next((line for line in report.splitlines() if line and not line.startswith("#")), "No report.")
        out += [f"**No results.** {reason}", ""]
        if checks:
            out += _checks_section(checks, failed)

    where = f"[the run's artifact]({artifact_url})" if artifact_url else f"the run's artifact (`{run.name}`)"
    if run_url:
        where += f" · [workflow run]({run_url})"
    download = ""
    run_id = (run_url or "").rstrip("/").rsplit("/", 1)[-1]
    if artifact_name and run_id.isdigit():
        # Without -n, gh tries to unzip every artifact, and the single-screenshot ones are not zips.
        download = f" With the GitHub CLI: `gh run download {run_id} -n {artifact_name}`."
    out.append("<sub>Written by a model driving a throwaway Home Assistant; check anything failed or not tested "
               f"before acting on it. Screenshots and the full transcript: {where} (signed-in GitHub users "
               f"only).{download}</sub>")
    text = scrubber.public("\n".join(out))
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + "\n\n…(truncated)\n</details>"
    return cfg.marker + "\n" + text

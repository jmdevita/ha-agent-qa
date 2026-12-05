"""Turn a run directory into one PR comment in markdown.

The comment holds everything in the thread itself: a header naming the model
and commit, the result counts, the core's own checks, the agent's report, what
the card showed for each view (with the profile in force), and any sections
the plugin adds. It starts with a marker line so a later run edits the same
comment. Every part goes through the public scrubber first.

Nothing here posts anything.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .config import Config
from .plugin import Plugin
from .safety import Scrubber

MAX_CHARS = 60_000  # GitHub's comment limit is 65,536
MAX_VIEWS = 6
RESULT = re.compile(r"\b(PASS|FAIL|UNSURE)\b")
ICON = {"pass": "✅", "fail": "❌", "error": "⚠️"}


def load_transcript(run: Path) -> list[dict]:
    path = run / "transcript.jsonl"
    records = []
    for line in path.read_text().splitlines() if path.exists() else []:
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a record cut at the size limit
    return records


def result_counts(report: str) -> dict[str, int]:
    """PASS/FAIL/UNSURE from the last cell of each table row in the report."""
    counts = {"PASS": 0, "FAIL": 0, "UNSURE": 0}
    for line in report.splitlines():
        if not line.startswith("|") or set(line.replace("|", "").strip()) <= set("-: "):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        found = RESULT.search(cells[-1]) if cells else None
        if found:
            counts[found.group(1)] += 1
    return counts


def card_views(records: list[dict]) -> list[dict]:
    """Each view_card result, labelled with the profile and time zone in force."""
    profile, zone, views = None, None, []
    for rec in records:
        tool, result = rec.get("tool"), rec.get("result")
        if not tool or not isinstance(result, dict) or "error" in result:
            continue
        if tool == "set_profile":
            profile = result
        elif tool == "set_timezone":
            zone = result.get("time_zone")
        elif tool == "view_card":
            try:
                label = json.loads(rec.get("args") or "{}").get("label")
            except json.JSONDecodeError:
                label = None
            views.append({"profile": profile, "zone": zone, "label": label,
                          "cards": result.get("cards") or [], "errors": result.get("console_errors") or []})
    return views


def profile_label(profile: dict | None, zone: str | None) -> str:
    if not profile:
        parts = ["default profile"]
    else:
        parts = [profile.get("language", "?"), f"date {profile.get('date_format', '?')}",
                 f"time {profile.get('time_format', '?')}"]
    if zone:
        parts.append(zone)
    return " · ".join(parts)


def cell(text) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def build(run: Path, cfg: Config, plugin: Plugin, scrubber: Scrubber, notes: str | None = None) -> str:
    meta = json.loads((run / "meta.json").read_text()) if (run / "meta.json").exists() else {}
    checks = json.loads((run / "checks.json").read_text()) if (run / "checks.json").exists() else []
    records = load_transcript(run)
    steps = meta.get("steps") or (max((r.get("step", 0) for r in records), default=0) + 1)
    report = (run / "report.md").read_text().strip()
    counts = result_counts(report)
    views = card_views(records)
    errors = sum(len(v["errors"]) for v in views)
    failed = [c for c in checks if c["status"] != "pass"]

    out = ["## 🤖 Agent QA (advisory)", ""]
    facts = [f"`{meta.get('model', 'unknown model')}`", f"commit `{meta.get('commit', '?')}`"]
    if meta.get("ha_version"):
        facts.append(f"HA {meta['ha_version']}")
    facts += [f"{steps} steps", "not a merge gate"]
    out.append("<sub>" + " · ".join(facts) + "</sub>")
    out.append("")
    summary = (f"**{counts['PASS']} pass** · **{counts['FAIL']} fail** · **{counts['UNSURE']} unsure** · "
               f"{len(views)} card views · {errors} console errors")
    if checks:
        summary += f" · checks {len(checks) - len(failed)}/{len(checks)}"
    out.append(summary)
    out.append("")
    out.append("> Written by a model driving a throwaway Home Assistant. "
               "Check anything marked FAIL or UNSURE before acting on it.")
    out.append("")

    if notes:
        out.append("### Checked by a reviewer\n")
        out.append(notes.strip())
        out.append("")

    if checks:
        out.append(f"<details{' open' if failed else ''}><summary><b>Checks run by the harness</b> "
                   f"(not the model)</summary>\n")
        out.append("| Check | Result | Detail |")
        out.append("|---|---|---|")
        for c in checks:
            out.append(f"| {cell(c.get('description') or c['name'])} | {ICON.get(c['status'], '?')} {c['status']} | "
                       f"{cell(c.get('detail', ''))[:600]} |")
        out.append("\n</details>\n")

    out.append(f"<details{'' if notes else ' open'}><summary><b>Agent report</b></summary>\n")
    # The agent's own top heading would compete with ours; demote its headings one level.
    out.append(re.sub(r"^(#{1,5}) ", r"#\1 ", report, flags=re.M))
    out.append("\n</details>\n")

    if views:
        shown = views[-MAX_VIEWS:]
        note = f" (last {MAX_VIEWS} of {len(views)})" if len(views) > MAX_VIEWS else ""
        out.append(f"<details><summary><b>What the card showed</b>{note}</summary>\n")
        for view in shown:
            title = profile_label(view["profile"], view["zone"])
            if view["label"]:
                title += f" — {view['label']}"
            out.append(f"**{cell(title)}**")
            text = "\n\n".join(view["cards"]) if view["cards"] else "(no card found)"
            out.append("```text\n" + text.replace("```", "'''") + "\n```")
            if view["errors"]:
                out.append("Console errors: " + "; ".join(f"`{cell(e)[:200]}`" for e in view["errors"][:5]))
            out.append("")
        out.append("</details>\n")

    for title, body in plugin.comment_sections(records):
        out.append(f"<details><summary><b>{title}</b></summary>\n")
        out.append(body.strip())
        out.append("\n</details>\n")

    out.append("<sub>Screenshots and the full transcript are in the run's artifact "
               f"(`{run.name}`).</sub>")
    text = scrubber.public("\n".join(out))
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + "\n\n…(truncated)\n</details>"
    return cfg.marker + "\n" + text

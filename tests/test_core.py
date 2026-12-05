"""Unit tests for the parts that need no Docker: schemas, scrubbing, log scan, comment counts."""

from pathlib import Path
from typing import Literal

from ha_agent_qa import tool
from ha_agent_qa.comment import result_counts
from ha_agent_qa.plugin import collect, tool_schema
from ha_agent_qa.safety import Scrubber, find_secrets, scan_log


class Sample:
    @tool
    async def do(self, ctx, name: str, count: int = 1, mode: Literal["a", "b"] | None = None,
                 items: list[dict] | None = None):
        """Do a thing.

        Second line of the description.

        Args:
            name: the name
                continued here
            count: how many
            mode: which mode

        Returns:
            nothing
        """


def test_tool_schema():
    tools = collect(Sample(), "_qa_tool")
    schema = tool_schema("do", tools["do"])
    assert schema["description"] == "Do a thing. Second line of the description."
    props = schema["parameters"]["properties"]
    assert props["name"] == {"type": "string", "description": "the name continued here"}
    assert props["count"] == {"type": "integer", "description": "how many"}
    assert props["mode"] == {"type": "string", "enum": ["a", "b"], "description": "which mode"}
    assert props["items"] == {"type": "array", "items": {"type": "object"}}
    assert schema["parameters"]["required"] == ["name"]


def test_scrubber_public():
    s = Scrubber(["s3cret-token-value"], [r"TRACK\d+"])
    text = ("token s3cret-token-value from jane@example.com at 192.168.1.50 and 127.0.0.1, "
            "mac AA:BB:CC:DD:EE:FF, /Users/jane/x, api_key=abcdefgh1234, TRACK123, HA 2026.11.3, cc @someone "
            "Bearer abcdefghijklmnopqrstuvwxyz eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0NTY3.SflKxwRJSMeKKF2QT4")
    out = s.public(text)
    for gone in ("s3cret", "jane", "192.168.1.50", "AA:BB", "abcdefgh1234", "TRACK123", "eyJ", "abcdefghijklmnop"):
        assert gone not in out, gone
    assert "127.0.0.1" in out and "2026.11.3" in out and "/Users/[user]/x" in out
    assert "@someone" not in out and "someone" in out


def test_scrubber_secrets_only_keeps_debug_detail():
    s = Scrubber(["s3cret-token-value"])
    out = s.secrets_only("s3cret-token-value at 192.168.1.50")
    assert out == "[redacted] at 192.168.1.50"


LOG = """\
2026-12-05 10:00:00.000 WARNING (MainThread) [homeassistant.loader] custom integration
2026-12-05 10:00:01.000 ERROR (MainThread) [custom_components.parcelapp.sensor] boom
Traceback (most recent call last):
  File "/config/custom_components/parcelapp/sensor.py", line 1, in x
ValueError: bad
2026-12-05 10:00:02.000 ERROR (MainThread) [homeassistant.components.cloud] no network
2026-12-05 10:00:03.000 ERROR (MainThread) [homeassistant.helpers.entity] update failed
  File "/config/custom_components/parcelapp/sensor.py", line 9, in y
2026-12-05 10:00:04.000 INFO (MainThread) [x] fine
"""


def test_scan_log():
    found = scan_log(LOG, "parcelapp")
    assert len(found["integration"]) == 2
    assert "ValueError: bad" in found["integration"][0]
    assert found["other"] == 1


def test_find_secrets_reports_no_values():
    hits = find_secrets("ok\nheader Bearer abcdefghijklmnopqrstuvwxyz\nmy-secret-1", ["my-secret-1"])
    assert [(h["line"], h["kind"]) for h in hits] == [(2, "bearer token"), (3, "known secret value")]
    assert "my-secret-1" not in str(hits)


def test_result_counts():
    report = "| Setup | Expected | Observed | Result |\n|---|---|---|---|\n| a | b | c | PASS |\n| a | b | c | **FAIL** |\n| PASS | b | c | UNSURE |"
    assert result_counts(report) == {"PASS": 1, "FAIL": 1, "UNSURE": 1}


def test_filter_diff_keeps_watched_paths():
    from ha_agent_qa.session import filter_diff

    diff = ("diff --git a/README.md b/README.md\n+a\n"
            "diff --git a/custom_components/x/sensor.py b/custom_components/x/sensor.py\n+b\n"
            "diff --git a/custom_components/xy/a.py b/custom_components/xy/a.py\n+c\n"
            "diff --git a/tests/agent-qa/qa_plugin.py b/tests/agent-qa/qa_plugin.py\n+d\n")
    out = filter_diff(diff, ["custom_components/x", "README.md"])
    assert "+a" in out and "+b" in out and "+c" not in out and "+d" not in out


def test_leak_check(tmp_path):
    from ha_agent_qa.safety import leak_check

    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "ok.md").write_text("nothing here")
    (tmp_path / "run" / "shot.png").write_bytes(b"\x89PNG\x00 my-secret-1 \xff")
    (tmp_path / "comment.md").write_text("eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0NTY3.SflKxwRJSMeKKF2QT4")
    found = leak_check([tmp_path / "run", tmp_path / "comment.md"], ["my-secret-1"])
    assert sorted(Path(f).name for f in found) == ["comment.md", "shot.png"]
    assert leak_check([tmp_path / "run" / "ok.md"], ["my-secret-1"]) == []


def test_tool_schema_explicit_parameters():
    from ha_agent_qa.report import PLAN_PARAMETERS
    from ha_agent_qa.session import CoreTools

    tools = collect(CoreTools(), "_qa_tool")
    assert tool_schema("plan", tools["plan"])["parameters"] is PLAN_PARAMETERS
    record = tool_schema("record_result", tools["record_result"])["parameters"]
    assert record["properties"]["result"]["enum"] == ["PASS", "FAIL", "UNSURE"]
    assert record["required"] == ["id", "result", "observed"]
    assert "results" not in tool_schema("finish", tools["finish"])["parameters"]["properties"]


def test_ledger():
    import pytest

    from ha_agent_qa.report import add_planned, counts, from_ledger, record

    ledger = []
    add_planned(ledger, [{"behaviour": "A", "expected": "3 Dec"}, {"behaviour": "B", "expected": "x"},
                         {"behaviour": "no expectation"}])
    add_planned(ledger, [{"behaviour": "C", "expected": "y"}])
    assert [e["id"] for e in ledger] == ["B1", "B2", "B3"]
    with pytest.raises(ValueError):
        add_planned(ledger, [])
    with pytest.raises(ValueError, match="planned: B1, B2, B3"):
        record(ledger, "B9", "PASS", "o")
    with pytest.raises(ValueError):
        record(ledger, "B1", "PASS / see bug", "o")   # the verdict must be exactly one of the three
    with pytest.raises(ValueError):
        record(ledger, "B1", "PASS", "")
    record(ledger, "b1", "PASS", "12 Mar", step=4)
    record(ledger, "B1", "FAIL", "12 Mar", repro="{}", step=7)  # recorded again after a retest
    record(ledger, "B2", "PASS", "x", step=8)
    assert ledger[0]["expected"] == "3 Dec" and ledger[0]["step"] == 7

    data = from_ledger(ledger, "Mostly works.", None, ["restart"])
    assert counts(data) == {"PASS": 1, "FAIL": 1, "UNSURE": 0}
    assert data["not_tested"] == [{"behaviour": "restart", "reason": ""},  # never counted as passed
                                  {"behaviour": "C", "reason": "Planned, but no result was recorded"}]
    assert data["results"][0]["step"] == 7


def _report():
    from ha_agent_qa.report import normalize

    return normalize(
        summary="Works, except one case.",
        results=[
            {"behaviour": "A", "setup": "s", "expected": "e", "observed": "o", "result": "pass"},
            {"behaviour": "B", "expected": "5 Dec", "observed": "May 12", "result": "FAIL", "repro": '{"d": 1}'},
            {"behaviour": "C", "expected": "e", "observed": "tool broke", "result": "PASS / see bug"},
            {"behaviour": "D", "expected": "e", "observed": "o", "result": "maybe"},
            "not a dict",
        ],
        findings=[{"title": "Odd padding", "detail": "2026/5/19"}, "plain text finding", {}],
        not_tested=[{"behaviour": "restart", "reason": "not claimed by the change"}, ""],
    )


def test_report_normalize():
    import pytest

    from ha_agent_qa.report import counts, normalize

    data = _report()
    assert [r["result"] for r in data["results"]] == ["PASS", "FAIL", "PASS", "UNSURE"]  # unreadable is not a pass
    assert counts(data) == {"PASS": 2, "FAIL": 1, "UNSURE": 1}
    assert [f["title"] for f in data["findings"]] == ["Odd padding", "plain text finding"]
    assert data["not_tested"] == [{"behaviour": "restart", "reason": "not claimed by the change"}]
    assert normalize(report="# free text") == {"text": "# free text"}
    with pytest.raises(ValueError):
        normalize(summary="nothing tested")
    with pytest.raises(ValueError):
        normalize(results=[{"behaviour": "A", "result": "PASS"}])


def _run(tmp_path, checks, data=None, text=None):
    import json
    from types import SimpleNamespace

    from ha_agent_qa import Plugin
    from ha_agent_qa.comment import build
    from ha_agent_qa.report import render

    if data:
        (tmp_path / "report.json").write_text(json.dumps(data))
    (tmp_path / "report.md").write_text(render(data) if data else text)
    (tmp_path / "checks.json").write_text(json.dumps(checks))
    (tmp_path / "meta.json").write_text(json.dumps({"model": "m", "commit": "abc1234", "steps": 3}))
    return build(tmp_path, SimpleNamespace(marker="<!-- marker -->"), Plugin(None), Scrubber([]))


def test_comment_template(tmp_path):
    check = {"name": "c", "description": "No errors.", "status": "pass", "detail": ""}
    out = _run(tmp_path, [check], _report())
    assert out.startswith("<!-- marker -->\n")
    assert "<sub>`m` · commit `abc1234` · 3 steps</sub>" in out
    # Summary, verdict, checks, passed, could not test, failed: in that order, failed open.
    order = [out.index(s) for s in (
        "Works, except one case.",
        "**Verdict:** ❌ 1 behaviour failed · 2 passed · 2 could not be tested · harness checks 1/1",
        "<details><summary><b>Harness checks</b> 1/1</summary>",
        "<details><summary><b>✅ Passed (2)</b>",
        "<details><summary><b>❓ Could not test (2)</b>",
        "<details open><summary><b>❌ Failed (1)</b>",
        "<b>🔎 Other findings (2)</b>")]
    assert order == sorted(order)
    assert "| 1 | B | 5 Dec | May 12 | `{\"d\": 1}` |" in out            # failed: a table row with repro
    assert "| 1 | D | o |" in out and "| 2 | restart | not claimed by the change |" in out  # unsure, then not reached
    assert "What the card showed" not in out

    failing = _run(tmp_path, [{**check, "status": "fail", "detail": "boom"}], _report())
    assert "<details open><summary><b>Harness checks</b> 0/1" in failing


def test_untested_reason_is_split_from_a_plain_sentence():
    from ha_agent_qa.report import _untested, normalize, untested

    assert _untested("Restore across a restart (not exercised; the change does not touch it).") == {
        "behaviour": "Restore across a restart", "reason": "not exercised; the change does not touch it"}
    assert _untested("The handed-between-carriers case — not set up as a scenario.") == {
        "behaviour": "The handed-between-carriers case", "reason": "not set up as a scenario"}
    assert _untested({"behaviour": "X", "reason": "no data"}) == {"behaviour": "X", "reason": "no data"}
    data = normalize(summary="s", results=[{"behaviour": "A", "expected": "e", "observed": "o", "result": "PASS"}],
                     not_tested=["Just a sentence"])
    assert untested(data)[0]["reason"] == "No reason given"  # the column is never blank


def test_verdict():
    from ha_agent_qa.report import normalize, verdict

    row = {"behaviour": "A", "expected": "e", "observed": "o"}
    ok = normalize(summary="s", results=[{**row, "result": "PASS"}])
    assert verdict(ok).startswith("**Verdict:** ✅ All 1 behaviour tested passed")
    assert "❌ 1 harness check failed" in verdict(ok, [{"status": "fail"}])
    unsure = normalize(summary="s", results=[{**row, "result": "PASS"}, {**row, "result": "UNSURE"}])
    assert "⚠️ Nothing failed, but 1 behaviour could not be tested" in verdict(unsure)


def test_comment_template_all_pass_has_no_empty_sections(tmp_path):
    from ha_agent_qa.report import normalize

    data = normalize(summary="All good.", results=[{"behaviour": "A", "expected": "e", "observed": "o",
                                                    "result": "PASS"}])
    out = _run(tmp_path, [], data)
    for absent in ("Failed", "Could not test", "Other findings", "Harness checks"):
        assert absent not in out
    assert "<details><summary><b>✅ Passed (1)</b>" in out


def test_comment_free_text_report(tmp_path):
    out = _run(tmp_path, [], text="# Report\n| a | PASS |\n| b | FAIL |")
    assert "**1 pass** · **1 fail** · **0 unsure**" in out
    assert "<details open><summary><b>Agent report</b></summary>" in out and "## Report" in out


def test_evidence_must_be_a_screenshot_of_the_run(tmp_path):
    import json

    from ha_agent_qa.report import check_evidence, normalize, screenshots

    (tmp_path / "02-rules.png").write_bytes(b"png")
    records = [
        {"step": 4, "tool": "view_card", "result": {"cards": ["Parcels\nMay 12, 23:30"], "screenshot": "02-rules.png"}},
        {"step": 5, "tool": "view_card", "result": {"cards": ["x"], "screenshot": "03-gone.png"}},  # no such file
    ]
    (tmp_path / "transcript.jsonl").write_text("\n".join(json.dumps(r) for r in records))
    row = {"behaviour": "b", "expected": "e", "observed": "o"}
    data = normalize(summary="s", results=[
        {**row, "result": "FAIL", "evidence": "02-rules.png"},
        {**row, "result": "UNSURE", "evidence": "runs/02-rules"},   # folder and missing extension are tolerated
        {**row, "result": "FAIL", "evidence": "03-gone.png"},       # named in the transcript, not on disk
        {**row, "result": "PASS", "evidence": "99-invented.png"},
        {**row, "result": "PASS"},
    ])
    shots = screenshots(tmp_path, records)
    assert list(shots) == ["02-rules.png"]
    check_evidence(data, shots)
    assert [r["evidence"] for r in data["results"]] == ["02-rules.png", "02-rules.png", "", "", ""]

    out = _run(tmp_path, [], data)
    assert out.count("`02-rules.png`") == 2 and "[`02-rules.png`]" not in out  # nowhere to link to: plain text
    assert "invented" not in out and "03-gone" not in out
    assert "| Observed | Screenshot |" not in out  # no passed result has one


def test_screenshot_links(tmp_path):
    import json
    from types import SimpleNamespace

    from ha_agent_qa import Plugin
    from ha_agent_qa.comment import build
    from ha_agent_qa.report import evidence_order, normalize

    for name in ("01-a.png", "02-b.png"):
        (tmp_path / name).write_bytes(b"png")
    records = [{"step": i, "tool": "view_card", "result": {"cards": [], "screenshot": n}}
               for i, n in enumerate(("01-a.png", "02-b.png"))]
    (tmp_path / "transcript.jsonl").write_text("\n".join(json.dumps(r) for r in records))
    row = {"behaviour": "b", "expected": "e", "observed": "o"}
    data = normalize(summary="s", results=[{**row, "result": "PASS", "evidence": "01-a.png"},
                                           {**row, "result": "FAIL", "evidence": "02-b.png"}])
    assert evidence_order(data) == ["02-b.png", "01-a.png"]  # failed first
    (tmp_path / "report.json").write_text(json.dumps(data))
    out = build(tmp_path, SimpleNamespace(marker="<!-- m -->"), Plugin(None), Scrubber([]),
                artifact_url="https://x/artifacts/1", run_url="https://x/runs/9",
                screenshot_urls={"02-b.png": "https://x/artifacts/2"})
    assert "[`02-b.png`](https://x/artifacts/2)" in out      # its own upload
    assert "[`01-a.png`](https://x/artifacts/1)" in out      # falls back to the whole run
    assert "[the run's artifact](https://x/artifacts/1) · [workflow run](https://x/runs/9)" in out


def test_planned_item_the_model_explained_is_listed_once():
    from ha_agent_qa.report import add_planned, from_ledger, record

    ledger = []
    add_planned(ledger, [{"behaviour": "A", "expected": "a"}, {"behaviour": "B", "expected": "b"},
                         {"behaviour": "C", "expected": "c"}])
    record(ledger, "B1", "PASS", "seen")
    data = from_ledger(ledger, "s", [], [{"behaviour": "B in other profiles (B2)", "reason": "ran out of steps"}])
    assert [(n["behaviour"], n["reason"]) for n in data["not_tested"]] == [
        ("B in other profiles (B2)", "ran out of steps"), ("C", "Planned, but no result was recorded")]

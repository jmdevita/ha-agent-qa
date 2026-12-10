"""Unit tests for the parts that need no Docker: schemas, scrubbing, log scan, comment counts."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from ha_agent_qa import tool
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


def _ledger_report(rows, summary="s", findings=None, not_tested=None):
    """A report built the only way the agent can build one: plan, record, finish."""
    from ha_agent_qa.report import add_planned, from_ledger, record

    ledger = []
    add_planned(ledger, [{"behaviour": r["behaviour"], "expected": r.get("expected", "e")} for r in rows])
    for entry, r in zip(ledger, rows):
        if r.get("result"):
            record(ledger, entry["id"], r["result"], r.get("observed", "o"), r.get("setup"), r.get("repro"),
                   r.get("evidence"))
    return from_ledger(ledger, summary, findings, not_tested)


def _report():
    return _ledger_report(
        [
            {"behaviour": "A", "setup": "s", "expected": "e", "observed": "o", "result": "PASS"},
            {"behaviour": "B", "expected": "5 Dec", "observed": "May 12", "result": "FAIL", "repro": '{"d": 1}'},
            {"behaviour": "D", "expected": "e", "observed": "o", "result": "UNSURE"},
        ],
        summary="Works, except one case.",
        findings=[{"title": "Odd padding", "detail": "2026/5/19"}, "plain text finding", {}],
        not_tested=[{"behaviour": "restart", "reason": "not claimed by the change"}, ""],
    )


def test_from_ledger_tidies_finish_arguments():
    import pytest

    from ha_agent_qa.report import add_planned, counts, from_ledger

    data = _report()
    assert counts(data) == {"PASS": 1, "FAIL": 1, "UNSURE": 1}
    assert [f["title"] for f in data["findings"]] == ["Odd padding", "plain text finding"]
    assert data["not_tested"] == [{"behaviour": "restart", "reason": "not claimed by the change"}]
    ledger = []
    add_planned(ledger, [{"behaviour": "A", "expected": "e"}])
    nothing = from_ledger(ledger, "Ran out of steps.")  # accepted: everything planned is listed as not tested
    assert nothing["results"] == [] and nothing["not_tested"][0]["behaviour"] == "A"
    with pytest.raises(ValueError, match="summary"):
        _ledger_report([{"behaviour": "A", "result": "PASS"}], summary="")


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
        "**Verdict:** ❌ 1 behaviour failed · 1 passed · 2 could not be tested · harness checks 1/1",
        "<details><summary><b>Harness checks</b> 1/1</summary>",
        "<details><summary><b>✅ Passed (1)</b>",
        "<details><summary><b>❓ Could not test (2)</b>",
        "<details open><summary><b>❌ Failed (1)</b>",
        "<b>🔎 Other findings (2)</b>")]
    assert order == sorted(order)
    assert "| 1 | B | 5 Dec | May 12 | `{\"d\": 1}` |" in out            # failed: a table row with repro
    assert "| 1 | D | o |" in out and "| 2 | restart | not claimed by the change |" in out  # unsure, then not reached
    assert "what the card showed" not in out  # no screenshots in this run

    failing = _run(tmp_path, [{**check, "status": "fail", "detail": "boom"}], _report())
    assert "<details open><summary><b>Harness checks</b> 0/1" in failing


def test_untested_without_a_reason():
    from ha_agent_qa.report import untested

    data = _ledger_report([{"behaviour": "A", "result": "PASS"}], not_tested=["Just a sentence"])
    assert untested(data)[0] == {"behaviour": "Just a sentence", "reason": "No reason given", "evidence": ""}


def test_verdict():
    from ha_agent_qa.report import verdict

    row = {"behaviour": "A", "expected": "e", "observed": "o"}
    ok = _ledger_report([{**row, "result": "PASS"}])
    assert verdict(ok).startswith("**Verdict:** ✅ All 1 behaviour tested passed")
    assert "❌ 1 harness check failed" in verdict(ok, [{"status": "fail"}])
    unsure = _ledger_report([{**row, "result": "PASS"}, {**row, "behaviour": "B", "result": "UNSURE"}])
    assert "⚠️ Nothing failed, but 1 behaviour could not be tested" in verdict(unsure)
    assert verdict(_ledger_report([{**row, "result": None}])).startswith("**Verdict:** ⚠️ Nothing was tested")


def test_comment_template_all_pass_has_no_empty_sections(tmp_path):
    data = _ledger_report([{"behaviour": "A", "expected": "e", "observed": "o", "result": "PASS"}],
                          summary="All good.")
    out = _run(tmp_path, [], data)
    for absent in ("Failed", "Could not test", "Other findings", "Harness checks"):
        assert absent not in out
    assert "<details><summary><b>✅ Passed (1)</b>" in out


def test_comment_without_results(tmp_path):
    check = {"name": "c", "description": "No errors.", "status": "pass", "detail": ""}
    out = _run(tmp_path, [check], text="# No report\nNothing was recorded: the model request failed at step 2.\n")
    assert "**No results.** Nothing was recorded: the model request failed at step 2." in out
    assert "<b>Harness checks</b> 1/1" in out


def test_evidence_must_be_a_screenshot_of_the_run(tmp_path):
    import json

    from ha_agent_qa.report import check_evidence, screenshots

    (tmp_path / "02-rules.png").write_bytes(b"png")
    records = [
        {"step": 4, "tool": "view_card", "result": {"cards": ["Parcels\nMay 12, 23:30"], "screenshot": "02-rules.png"}},
        {"step": 5, "tool": "view_card", "result": {"cards": ["x"], "screenshot": "03-gone.png"}},  # no such file
    ]
    (tmp_path / "transcript.jsonl").write_text("\n".join(json.dumps(r) for r in records))
    row = {"behaviour": "b", "expected": "e", "observed": "o"}
    data = _ledger_report([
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
    assert "| `02-rules.png` |" in out and "[`02-rules.png`]" not in out  # nowhere to link to: plain text
    assert "invented" not in out and "03-gone" not in out
    assert "| Observed | Screenshot |" not in out  # no passed result has one
    # Failed and unsure rows with a screenshot quote the card's text, numbered as in their table.
    quote = "what the card showed (`02-rules.png`):\n\n```text\nParcels\nMay 12, 23:30\n```"
    failed, unsure = out.index("❌ Failed"), out.index("❓ Could not test")
    assert out.index(f"**#1**, {quote}", failed) > failed
    assert unsure < out.index(f"**#1**, {quote}", unsure) < failed
    assert out.count("what the card showed") == 2  # not under the failed row whose screenshot is missing


def test_card_quote_is_capped():
    from ha_agent_qa.comment import MAX_QUOTE, _card_quotes

    lines = "\n".join(f"row {i}" for i in range(2000))
    out = _card_quotes([{"evidence": "a.png"}, {"evidence": ""}], {"a.png": {"cards": [lines]}}, {})
    text = "\n".join(out)
    assert len(text) < MAX_QUOTE + 200 and text.count("**#") == 1 and "…\n```" in text


def test_screenshot_links(tmp_path):
    import json
    from types import SimpleNamespace

    from ha_agent_qa import Plugin
    from ha_agent_qa.comment import build
    from ha_agent_qa.report import evidence_order

    for name in ("01-a.png", "02-b.png"):
        (tmp_path / name).write_bytes(b"png")
    records = [{"step": i, "tool": "view_card", "result": {"cards": [], "screenshot": n}}
               for i, n in enumerate(("01-a.png", "02-b.png"))]
    (tmp_path / "transcript.jsonl").write_text("\n".join(json.dumps(r) for r in records))
    row = {"behaviour": "b", "expected": "e", "observed": "o"}
    data = _ledger_report([{**row, "result": "PASS", "evidence": "01-a.png"},
                           {**row, "result": "FAIL", "evidence": "02-b.png"}])
    assert evidence_order(data) == ["02-b.png", "01-a.png"]  # failed first
    (tmp_path / "report.json").write_text(json.dumps(data))
    out = build(tmp_path, SimpleNamespace(marker="<!-- m -->"), Plugin(None), Scrubber([]),
                artifact_url="https://x/artifacts/1", run_url="https://x/runs/9",
                screenshot_urls={"02-b.png": "https://x/artifacts/2"}, artifact_name="agent-qa-run-44")
    assert "`gh run download 9 -n agent-qa-run-44`" in out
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


def test_local_commit_marks_uncommitted_integration_changes(tmp_path):
    import subprocess
    from types import SimpleNamespace

    from ha_agent_qa.agent import local_commit

    git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=tmp_path,
                                    check=True, capture_output=True)
    code = tmp_path / "custom_components" / "x"
    code.mkdir(parents=True)
    (code / "a.py").write_text("1")
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "c")
    cfg = SimpleNamespace(code_root=tmp_path, integration_path=code)
    clean = local_commit(cfg)
    assert clean and "+" not in clean
    (tmp_path / "README.md").write_text("elsewhere")  # outside the integration: not marked
    assert local_commit(cfg) == clean
    (code / "a.py").write_text("2")
    assert local_commit(cfg) == f"{clean} + uncommitted"


def test_read_log_filters_entries(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from ha_agent_qa import stack
    from ha_agent_qa.safety import Scrubber
    from ha_agent_qa.session import CoreTools

    log = "\n".join([
        "2026-12-05 10:00:00.000 DEBUG (MainThread) [custom_components.parcelapp.coordinator] fetched 3",
        "2026-12-05 10:00:01.000 ERROR (MainThread) [custom_components.parcelapp] failed with token sekrit-value",
        "Traceback (most recent call last):",
        '  File "x.py", line 1',
        "2026-12-05 10:00:02.000 WARNING (MainThread) [homeassistant.core] something else",
        "\x1b[32m2026-12-05 10:00:03.000 INFO (MainThread) [custom_components.parcelapp] coloured\x1b[0m",
    ])
    monkeypatch.setattr(stack, "ha_logs", lambda cfg, since=None: log)
    ctx = SimpleNamespace(cfg=SimpleNamespace(domain="parcelapp"), started=0, scrubber=Scrubber(["sekrit-value"]),
                          state={"container_tz": "Pacific/Honolulu"})
    read = lambda **kw: asyncio.run(CoreTools().read_log(ctx, **kw))

    everything = read()
    assert everything["entries"] == 3 and "homeassistant.core" not in everything["log"]
    assert "Traceback" in everything["log"] and "sekrit-value" not in everything["log"]  # traceback kept, secret gone
    assert read(level="warning")["entries"] == 1
    assert read(integration_only=False, level="warning")["entries"] == 2
    assert read(contains="COLOURED")["entries"] == 1
    assert read(max_entries=1)["log"].endswith("coloured")  # the newest
    assert read(contains="nothing")["log"] == "(no matching entries)"
    assert "Pacific/Honolulu" in everything["timestamps"]


def test_comment_footer_says_artifacts_need_a_login(tmp_path):
    out = _run(tmp_path, [], _ledger_report([{"behaviour": "A", "result": "PASS"}]))
    assert "(signed-in GitHub users only)" in out


def test_plugin_dashboard_passes_entities_only_when_accepted():
    from ha_agent_qa import Plugin
    from ha_agent_qa.plugin import plugin_dashboard

    class Old(Plugin):
        def dashboard(self):
            return {"views": [{"path": "p"}]}

    class New(Plugin):
        def dashboard(self, entities=None):
            return {"ids": [e["entity_id"] for e in entities or []]}

    ents = [{"entity_id": "sensor.shop_orders"}]
    assert plugin_dashboard(Old(None), ents) == {"views": [{"path": "p"}]}
    assert plugin_dashboard(New(None), ents) == {"ids": ["sensor.shop_orders"]}
    assert plugin_dashboard(New(None)) == {"ids": []}  # outside bootstrap: no entities
    assert plugin_dashboard(Plugin(None), ents) is None


def _service_ctx(ws):
    async def rest(method, path, body=None):
        if path == "/api/services":
            return [{"domain": "etsyapp", "services": {"fire_test_event": {}, "refresh": {}}},
                    {"domain": "parcelapp", "services": {"add_parcel": {"fields": {
                        "tracking_number": {"required": True}, "device_id": {"required": True},
                        "courier": {}, "more": {"collapsed": True, "fields": {"postcode": {}}}}}}},
                    {"domain": "homeassistant", "services": {"update_entity": {}}}]
        if path.startswith("/api/config/config_entries/entry"):
            return [{"entry_id": "e1"}]
        raise AssertionError(f"unexpected REST call {method} {path}")

    return SimpleNamespace(ha=SimpleNamespace(rest=rest, ws=ws), cfg=SimpleNamespace(domain="parcelapp"))


def test_call_service_names_what_exists():
    import pytest

    from ha_agent_qa.session import CoreTools

    calls = []

    async def ws(msg_type, **payload):
        calls.append((msg_type, payload))
        return {"context": {"id": "c1"}, "response": {"matches": []}}

    ctx = _service_ctx(ws)
    call = lambda d, s, **kw: asyncio.run(CoreTools().call_service(ctx, d, s, **kw))
    with pytest.raises(ValueError, match=r"no service domain 'device_registry'"):
        call("device_registry", "update_device")
    with pytest.raises(ValueError, match=r"Services in etsyapp: fire_test_event, refresh"):
        call("etsyapp", "nope")
    assert not calls  # neither reached Home Assistant
    assert call("etsyapp", "refresh") == {"called": "etsyapp.refresh"}
    assert calls[-1] == ("call_service", {"domain": "etsyapp", "service": "refresh", "service_data": {},
                                          "return_response": False})
    assert call("etsyapp", "refresh", data={"a": 1}, return_response=True) == {
        "called": "etsyapp.refresh", "response": {"matches": []}}
    assert calls[-1][1]["service_data"] == {"a": 1} and calls[-1][1]["return_response"] is True


def test_refused_service_call_says_why_and_names_the_fields():
    """PR 115's run: add_parcel without device_id came back as a bare "400: Bad Request"."""
    import pytest

    from ha_agent_qa.ha import CommandError
    from ha_agent_qa.session import CoreTools, service_fields

    async def ws(msg_type, **payload):
        raise CommandError(msg_type, {"code": "invalid_format",
                                      "message": "required key not provided @ data['device_id']"})

    ctx = _service_ctx(ws)
    with pytest.raises(RuntimeError) as err:
        asyncio.run(CoreTools().call_service(ctx, "parcelapp", "add_parcel", {"carrier": "ups"}))
    text = str(err.value)
    assert "parcelapp.add_parcel was refused (invalid_format): required key not provided @ data['device_id']" in text
    # required fields first, and the collapsed section's field is listed, not the section
    assert text.endswith("Fields of parcelapp.add_parcel: device_id (required), tracking_number (required), "
                         "courier, postcode")
    assert "none are described" in service_fields({})

    async def failing(msg_type, **payload):  # the service ran and failed: its own error, no field list
        raise CommandError(msg_type, {"code": "home_assistant_error", "message": "The API returned an error"})

    with pytest.raises(RuntimeError) as err:
        asyncio.run(CoreTools().call_service(_service_ctx(failing), "parcelapp", "add_parcel", {}))
    assert str(err.value) == "parcelapp.add_parcel was refused (home_assistant_error): The API returned an error"
    assert str(CommandError("x", None)) == "x failed (error): no reason given"


def test_get_devices_lists_only_the_integrations_devices():
    from ha_agent_qa.session import CoreTools

    async def ws(msg_type, **payload):
        assert msg_type == "config/device_registry/list"
        return [{"id": "d1", "name": "Parcel", "name_by_user": None, "model": "Account", "config_entries": ["e1"]},
                {"id": "d2", "name": "Sun", "config_entries": ["other"]}]

    assert asyncio.run(CoreTools().get_devices(_service_ctx(ws))) == [
        {"device_id": "d1", "name": "Parcel", "model": "Account", "config_entry": "e1"}]


def test_not_tested_notes_that_repeat_unsure_results_are_dropped():
    """PR 115's run listed 14 untested behaviours: 10 UNSURE results, then 4 notes saying the same."""
    from ha_agent_qa.report import add_planned, from_ledger, record, untested

    unsure = [
        "New websocket command parcelapp/carriers returns the cached carrier list sorted by name, without "
        "internal codes pholder/none, and makes no API call",
        "Card option show_add: true shows the add field",
        "Card option carrier: manual skips detection and always lets the carrier be picked by hand",
        "Carrier detection after typing pause: confident match is filled in",
        "Ambiguous tracking number: several carriers fit, card offers them as choices",
        "Carrier search: 'change' or no match opens searchable carrier list, works with arrow keys, Enter, Esc",
        "Optional name falls back to tracking number; postcode behind '+ postcode' link",
        "Result message: green 'Added …' slides in and fades after 6 seconds; errors stay until typing again",
        "Backing out: × button or Esc clears the form",
        "add_parcel still creates its 'Parcel Added Successfully' persistent notification (known duplicate)",
    ]
    repeats = [
        "Websocket command parcelapp/carriers (sorted list, pholder/none excluded, no API call)",
        "show_add: true shows the add field; carrier: manual skips detection",
        "Carrier detection while typing, ambiguous-number choices, carrier search with keyboard, name/postcode "
        "fields, Added/error messages, × and Esc clearing",
        "add_parcel persistent notification 'Parcel Added Successfully'",
    ]
    new = ["The card on a phone-sized screen", "delete_parcel removes the parcel from the sensor"]
    ledger = []
    add_planned(ledger, [{"behaviour": b, "expected": "x"} for b in ["README documents the options", *unsure]])
    record(ledger, "B1", "PASS", "seen")
    for i in range(len(unsure)):
        record(ledger, f"B{i + 2}", "UNSURE", "no tool for it")
    notes = [{"behaviour": b, "reason": "no tool"} for b in [*repeats, *new, "Same thing as b3, again"]]
    data = from_ledger(ledger, "s", [], notes)
    assert [n["behaviour"] for n in data["not_tested"]] == new
    assert len(untested(data)) == 12
    # with nothing UNSURE, every note is kept
    assert len(from_ledger(ledger[:1], "s", [], notes)["not_tested"]) == len(notes)


def test_expected_errors_window(monkeypatch):
    from ha_agent_qa import stack
    from ha_agent_qa.session import CoreChecks, Session

    error = ("2026-12-05 06:42:22.421 ERROR (MainThread) [custom_components.parcelapp.coordinator] "
             "Error fetching data: 500")
    info = "2026-12-05 06:42:20.000 INFO (MainThread) [homeassistant.core] fine"
    log = [info]
    monkeypatch.setattr(stack, "ha_logs", lambda cfg, since=None: "\n".join(log))
    ctx = Session.__new__(Session)
    ctx.cfg = SimpleNamespace(domain="parcelapp")
    ctx.started, ctx.expected = 0, []
    ctx.scrubber = Scrubber([])

    ctx.expect_errors(True)
    log.append(error)
    ctx.expect_errors(False)
    result = asyncio.run(CoreChecks().ha_log_errors(ctx))
    assert result == {"passed": True, "detail": "1 error(s) logged while a failure was forced on purpose were not counted."}

    log.append(error)  # after the window: a real error
    result = asyncio.run(CoreChecks().ha_log_errors(ctx))
    assert isinstance(result, str) and result.startswith("1 error(s) from the integration")


def test_request_fields(monkeypatch):
    from ha_agent_qa.agent import request_fields

    cfg = SimpleNamespace(request={"reasoning_effort": "medium", "model": "x"})
    monkeypatch.setenv("AGENT_REQUEST", '{"reasoning_effort": "high", "chat_template_kwargs": {"enable_thinking": true}}')
    assert request_fields(cfg) == {"reasoning_effort": "high", "chat_template_kwargs": {"enable_thinking": True}}
    monkeypatch.setenv("AGENT_REQUEST", "[1]")
    try:
        request_fields(cfg)
        raise AssertionError("a list must be refused")
    except ValueError:
        pass


def test_scenario_with_expectation():
    from ha_agent_qa.config import _scenario

    assert _scenario("no parcels") == "no parcels"
    assert _scenario({"situation": "an ambiguous date", "expect": "4 Nov"}) == "an ambiguous date. Expected: 4 Nov"


def test_agent_made_fail_is_marked():
    from ha_agent_qa import report as reports

    ledger = [{"id": "B1", "behaviour": "ambiguous date", "expected": "4 Nov", "result": None},
              {"id": "B2", "behaviour": "recent date", "expected": "2 days ago", "result": None}]
    reports.record(ledger, "B1", "FAIL", "11 Apr", data={"source": "set_deliveries", "made_by_agent": True})
    reports.record(ledger, "B2", "FAIL", "now", data={"source": "scenario pr106-dates", "made_by_agent": False})
    text = reports.render(reports.from_ledger(ledger, "Two fails."))
    assert "1 of these rest on test data the agent made" in text
    assert "⚠️ made by the agent" in text and "prepared: scenario pr106-dates" in text


def _page_session(plugin, ws, dashboards=()):
    """A Session with no stack behind it: enough for the dashboard and page tools."""
    from ha_agent_qa.session import Session

    calls = []

    async def record(msg_type, **payload):
        calls.append((msg_type, payload))
        if msg_type == "lovelace/dashboards/list":
            return [{"url_path": d} for d in dashboards]
        return await ws(msg_type, **payload) if ws else None

    ctx = Session.__new__(Session)
    ctx.plugin, ctx.own_dashboard, ctx.out = plugin, False, None
    ctx.cfg = SimpleNamespace(domain="parcelapp", dashboard_path="qa-parcelapp")
    ctx.state = {"ha_url": "http://ha"}
    ctx.ha = SimpleNamespace(ws=record)
    return ctx, calls


def test_set_dashboard_keeps_the_plugins_view_and_checks_the_cards():
    from ha_agent_qa import Plugin
    from ha_agent_qa.session import CoreTools

    class WithCard(Plugin):
        def dashboard(self):
            return {"views": [{"path": "parcels", "cards": [{"type": "custom:parcelapp-card"}]}]}

    tools = CoreTools()
    opened = []

    async def open_page(ctx, path=None, screenshot=None):
        opened.append(ctx.dashboard_url())
        return {"page": "..."}

    tools.open_page = open_page
    ctx, calls = _page_session(WithCard(None), None, dashboards=["qa-parcelapp"])
    cards = [{"type": "custom:parcelapp-card", "show_add": True}]
    asyncio.run(tools.set_dashboard(ctx, cards))
    assert calls[-1] == ("lovelace/config/save", {"url_path": "qa-parcelapp", "config": {
        "views": [{"title": "Test", "path": "parcels", "cards": cards}]}})
    assert opened == ["http://ha/qa-parcelapp/parcels"] and ctx.own_dashboard

    try:
        asyncio.run(tools.set_dashboard(ctx, [{"show_add": True}]))
    except RuntimeError as err:
        assert '"type"' in str(err)
    else:
        raise AssertionError("a card without a type was accepted")


def test_set_dashboard_works_without_a_prepared_dashboard():
    from ha_agent_qa import Plugin
    from ha_agent_qa.session import CoreTools

    tools = CoreTools()

    async def open_page(ctx, path=None, screenshot=None):
        return {"url": ctx.dashboard_url()}

    tools.open_page = open_page
    ctx, calls = _page_session(Plugin(None), None)
    assert ctx.dashboard_url() is None
    result = asyncio.run(tools.set_dashboard(ctx, [{"type": "markdown", "content": "hi"}]))
    assert [c[0] for c in calls] == ["lovelace/dashboards/list", "lovelace/dashboards/create", "lovelace/config/save"]
    assert result == {"url": "http://ha/qa-parcelapp/test"}


def test_page_tools_refuse_what_is_not_a_ref_or_a_path():
    from ha_agent_qa import Plugin
    from ha_agent_qa.session import CoreTools

    ctx, _ = _page_session(Plugin(None), None)
    for call, expected in ((ctx.element("the Add button"), "is not a ref"),
                           (CoreTools().open_page(ctx, "https://example.com"), "starting with /"),
                           (CoreTools().open_page(ctx), "no test dashboard")):
        try:
            asyncio.run(call)
        except RuntimeError as err:
            assert expected in str(err), err
        else:
            raise AssertionError(f"expected an error with {expected!r}")


def test_ws_command_passes_fields_and_explains_a_refusal():
    from ha_agent_qa import Plugin
    from ha_agent_qa.ha import CommandError
    from ha_agent_qa.session import CoreTools

    async def ws(msg_type, **payload):
        if msg_type == "parcelapp/carriers":
            return {"carriers": [], "asked": payload}
        raise CommandError(msg_type, {"code": "unknown_command", "message": "Unknown command."})

    ctx, _ = _page_session(Plugin(None), ws)
    assert asyncio.run(CoreTools().ws_command(ctx, "parcelapp/carriers", {"q": "u"})) == {"carriers": [], "asked": {"q": "u"}}
    try:
        asyncio.run(CoreTools().ws_command(ctx, "parcelapp/nope"))
    except RuntimeError as err:
        assert str(err) == "parcelapp/nope was refused (unknown_command): Unknown command."
    else:
        raise AssertionError("expected a refusal")


def test_trim_page_cuts_on_a_line_and_says_so():
    from ha_agent_qa.session import MAX_PAGE, trim_page

    assert trim_page("- button [ref=e1]") == "- button [ref=e1]"
    long = "\n".join(f"- button \"row {n}\" [ref=e{n}]" for n in range(2000))
    cut = trim_page(long)
    assert len(cut) < MAX_PAGE + 100 and "more characters" in cut.splitlines()[-1]
    assert cut.splitlines()[-2].endswith("]")  # no half line


def test_screenshots_from_the_page_tools_count_as_evidence(tmp_path):
    from ha_agent_qa import report

    for name in ("01-card.png", "02-typed.png"):
        (tmp_path / name).write_bytes(b"png")
    records = [{"step": 3, "tool": "view_card", "result": {"screenshot": "01-card.png", "cards": ["Parcels"]}},
               {"step": 5, "tool": "type_text", "result": {"screenshot": "02-typed.png", "page": "- textbox"}},
               {"step": 6, "tool": "click", "result": {"screenshot": "03-missing.png"}}]
    shots = report.screenshots(tmp_path, records)
    assert set(shots) == {"01-card.png", "02-typed.png"} and shots["02-typed.png"] == {"step": 5, "cards": []}
    data = {"results": [{"evidence": "02-typed.png"}, {"evidence": "03-missing.png"}]}
    report.check_evidence(data, shots)
    assert [r["evidence"] for r in data["results"]] == ["02-typed.png", ""]


def test_evidence_naming_several_screenshots_keeps_the_first_of_this_run():
    from ha_agent_qa import report

    shots = {"03-multi.png": {}, "04-open.png": {}, "09-arrow.png": {}}
    data = {"results": [{"evidence": "03-multi.png, 04-open.png, 05-gone.png"},
                        {"evidence": "runs/x/09-arrow"},
                        {"evidence": "05-gone.png; `04-open.png`"},
                        {"evidence": "get_sensors after refresh (raw data sensor)"},
                        {"evidence": None}]}
    report.check_evidence(data, shots)
    assert [r["evidence"] for r in data["results"]] == ["03-multi.png", "09-arrow.png", "04-open.png", "", ""]


def _reviewed_report():
    rows = [("B1", "PASS", "offers the matching carriers as choices", "left a search box; typing filters"),
            ("B2", "PASS", "UPS is filled in", "the card filled in UPS"),
            ("B3", "FAIL", "x", "y")]
    return {"summary": "Works.", "findings": [], "not_tested": [], "results": [
        {"id": i, "behaviour": f"behaviour {i}", "expected": e, "observed": o, "result": r, "setup": "",
         "repro": "", "evidence": ""} for i, r, e, o in rows]}


def test_review_moves_a_contradicted_pass_to_unsure_and_nothing_else():
    from ha_agent_qa import report

    data = _reviewed_report()
    assert [i["id"] for i in report.review_items(data)] == ["B1", "B2"]  # only passes are reviewed
    changed = report.apply_review(data, [
        {"id": "B1", "met": "no", "why": "a search box is not a list of choices."},
        {"id": "B2", "met": "partly", "why": "says nothing of the animation"},
        {"id": "B3", "met": "no", "why": "not a pass, so not the review's to change"},
        {"id": "B9", "met": "no", "why": "no such result"}, "junk"])
    assert changed == ["B1"]
    assert [r["result"] for r in data["results"]] == ["UNSURE", "PASS", "FAIL"]
    assert "moved 1 pass to could not test" in data["summary"]
    row = report.untested(data)[0]
    assert row["behaviour"] == "behaviour B1"
    assert "Recorded as passed" in row["reason"] and "a search box is not a list of choices." in row["reason"]
    assert "offers the matching carriers" in row["reason"] and "left a search box" in row["reason"]
    assert report.counts(data)["PASS"] == 1
    passed = "\n".join(report.results_table(report.by_result(data, "PASS")))
    assert "| Review |" in passed and "Only partly shown: says nothing of the animation" in passed
    assert "| Review |" not in "\n".join(report.results_table(report.by_result(_reviewed_report(), "PASS")))

    untouched = _reviewed_report()
    assert report.apply_review(untouched, None) == [] and untouched["summary"] == "Works."


def test_review_changes_nothing_when_the_model_cannot_be_reached():
    from ha_agent_qa import agent

    class Down:
        def post(self, *args, **kwargs):
            raise agent.aiohttp.ClientError("connection refused")

    ctx = SimpleNamespace(final=_reviewed_report(), http=Down())
    result = asyncio.run(agent.review(ctx, "http://model/v1/chat/completions", {}, None, {"model": "m"}))
    assert result["downgraded"] == [] and "ClientError" in result["skipped"]
    assert [r["result"] for r in ctx.final["results"]] == ["PASS", "PASS", "FAIL"]


def test_review_reads_the_models_tool_call():
    from ha_agent_qa import agent

    sent = {}

    class Reply:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def json(self):
            args = {"verdicts": [{"id": "B1", "met": "no", "why": "not the choices"},
                                 {"id": "B2", "met": "yes", "why": "UPS filled in"}]}
            return {"choices": [{"message": {"tool_calls": [{"function": {"arguments": __import__("json").dumps(args)}}]}}]}

    class Http:
        def post(self, url, **kwargs):
            sent.update(kwargs["json"])
            return Reply()

    ctx = SimpleNamespace(final=_reviewed_report(), http=Http())
    result = asyncio.run(agent.review(ctx, "http://model", {}, None, {"model": "m", "temperature": 0}))
    assert result["checked"] == 2 and result["downgraded"] == ["B1"]
    assert sent["tools"][0]["function"]["name"] == "review" and "B3" not in sent["messages"][1]["content"]


def test_stuck_note_after_many_calls_without_a_recorded_result():
    from ha_agent_qa.agent import STUCK_AFTER, stuck_note

    counts: dict = {}
    notes = [stuck_note(counts, "call_service") for _ in range(STUCK_AFTER + 4)]
    assert notes[: STUCK_AFTER - 1] == [None] * (STUCK_AFTER - 1)
    assert f"called call_service {STUCK_AFTER} times" in notes[STUCK_AFTER - 1]
    assert notes[STUCK_AFTER : STUCK_AFTER + 3] == [None] * 3 and notes[-1]  # repeats every four calls
    assert stuck_note(counts, "type_text") is None  # counted per tool
    assert stuck_note(counts, "record_result") is None and counts == {}  # recording starts over
    assert stuck_note(counts, "call_service") is None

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
    text = ("token s3cret-token-value from jane@example.com at 192.168.8.99 and 127.0.0.1, "
            "mac AA:BB:CC:DD:EE:FF, /Users/jane/x, api_key=abcdefgh1234, TRACK123, HA 2026.11.3, cc @someone "
            "Bearer abcdefghijklmnopqrstuvwxyz eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0NTY3.SflKxwRJSMeKKF2QT4")
    out = s.public(text)
    for gone in ("s3cret", "jane", "192.168.8.99", "AA:BB", "abcdefgh1234", "TRACK123", "eyJ", "abcdefghijklmnop"):
        assert gone not in out, gone
    assert "127.0.0.1" in out and "2026.11.3" in out and "/Users/[user]/x" in out
    assert "@someone" not in out and "someone" in out


def test_scrubber_secrets_only_keeps_debug_detail():
    s = Scrubber(["s3cret-token-value"])
    out = s.secrets_only("s3cret-token-value at 192.168.8.99")
    assert out == "[redacted] at 192.168.8.99"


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

"""Scans and scrubbing that run in the core, not in the model.

* :func:`scan_log` finds errors in the HA log and sorts out those that come
  from the integration under test.
* :func:`find_secrets` reports where known secret values or token-shaped
  strings appear, without ever returning the value.
* :class:`Scrubber` removes secrets and personal data from text before it is
  written to the run directory or becomes a public PR comment.
"""

from __future__ import annotations

import os
import re

from .config import Config

JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}")
KEY_VALUE = re.compile(
    r"""(?ix)(["']?\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|account[_-]?token|token|
        password|passwd|secret|client[_-]?secret|authorization)\b["']?\s*[:=]\s*)
        (["']?)([^\s"',}&]{8,})(\2)"""
)
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
MAC = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")
HOME = re.compile(r"(/(?:Users|home)/)[^/\s\"']+")
MENTION = re.compile(r"(?<![\w`/])@(?=[A-Za-z0-9])")
SAFE_IPS = {"127.0.0.1", "0.0.0.0", "255.255.255.255"}

LOG_LINE = re.compile(r"^\S+ \S+ (ERROR|CRITICAL|WARNING) \([^)]*\) \[([^\]]+)\] ?(.*)$")


def secret_values(cfg: Config, state: dict | None) -> list[str]:
    """Values that must never be published: the test user's token and
    password, the model endpoint and its key, and the values of the env vars
    named in ``[safety] secret_env``."""
    values = []
    for key in ("token", "password"):
        if state and state.get(key):
            values.append(state[key])
    for name in (*cfg.secret_env, "AGENT_API_KEY", "AGENT_BASE_URL"):
        if os.environ.get(name):
            values.append(os.environ[name])
    return [v for v in values if len(v) >= 6]


class Scrubber:
    def __init__(self, secrets: list[str], extra_patterns: list[str] = (), hook=None):
        self.secrets = sorted(set(secrets), key=len, reverse=True)
        self.extra = [re.compile(p) for p in extra_patterns]
        self.hook = hook

    def secrets_only(self, text: str) -> str:
        """For files kept with the run (transcript, report): known secret
        values and token-shaped strings go; the rest stays for debugging."""
        for value in self.secrets:
            text = text.replace(value, "[redacted]")
        text = JWT.sub("[redacted-token]", text)
        return BEARER.sub("Bearer [redacted]", text)

    def public(self, text: str) -> str:
        """For anything that becomes a public comment."""
        text = self.secrets_only(text)
        text = KEY_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]{m.group(4)}", text)
        text = EMAIL.sub("[email]", text)
        text = MAC.sub("[mac]", text)
        text = IPV4.sub(lambda m: m.group(0) if m.group(0) in SAFE_IPS else "[ip]", text)
        text = HOME.sub(r"\1[user]", text)
        for pattern in self.extra:
            text = pattern.sub("[redacted]", text)
        if self.hook:
            text = self.hook(text)
        # A model's text must not ping people: break @mentions with a zero-width space.
        return MENTION.sub("@​", text)


def scan_log(log: str, domain: str) -> dict:
    """Errors in an HA log. ``integration`` holds those logged by, or with a
    traceback through, ``custom_components.<domain>``; ``integration_lines``
    the line number (from 0) each of them starts on."""
    needle = f"custom_components.{domain}"
    path_needle = f"custom_components/{domain}"
    integration: list[str] = []
    lines: list[int] = []
    other = 0
    current: list[str] | None = None  # lines of the error being read
    start = 0

    def flush():
        nonlocal other, current
        if current is None:
            return
        block = "\n".join(current)
        if needle in block or path_needle in block:
            integration.append(block[:1500])
            lines.append(start)
        else:
            other += 1
        current = None

    for number, line in enumerate(log.splitlines()):
        match = LOG_LINE.match(line)
        if match:
            flush()
            if match.group(1) in ("ERROR", "CRITICAL"):
                current, start = [line], number
        elif current is not None:
            if re.match(r"^\d{4}-\d{2}-\d{2} ", line):
                flush()
            else:
                current.append(line)
    flush()
    return {"integration": integration, "integration_lines": lines, "other": other}


def leak_check(paths: list, secrets: list[str]) -> list[str]:
    """Files under ``paths`` that still hold a known secret value or a
    JWT-shaped token. Every file is searched as bytes, images included."""
    from pathlib import Path

    needles = [s.encode() for s in secrets]
    jwt = re.compile(JWT.pattern.encode())
    files = []
    for path in map(Path, paths):
        files += [f for f in path.rglob("*") if f.is_file()] if path.is_dir() else [path]
    leaking = []
    for file in files:
        data = file.read_bytes()
        if any(n in data for n in needles) or jwt.search(data):
            leaking.append(str(file))
    return leaking


def find_secrets(text: str, secrets: list[str]) -> list[dict]:
    """Where secrets appear in ``text``: line numbers and kinds, never values."""
    hits = []
    for number, line in enumerate(text.splitlines(), 1):
        kinds = []
        if any(value in line for value in secrets):
            kinds.append("known secret value")
        if JWT.search(line):
            kinds.append("JWT-shaped token")
        if BEARER.search(line):
            kinds.append("bearer token")
        for kind in kinds:
            hits.append({"line": number, "kind": kind})
    return hits

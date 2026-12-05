"""ha-agent-qa: end-to-end and agent QA for a Home Assistant custom integration.

Run from the integration's repo (the one that holds tests/agent-qa/qa.toml):

    ha-agent-qa up                      start the stack and onboard Home Assistant
    ha-agent-qa bootstrap               add the integration, enable entities, build the dashboard
    ha-agent-qa run --brief pr.md       let the agent test the change; writes tests/agent-qa/.work/runs/<ts>/
    ha-agent-qa comment tests/agent-qa/.work/runs/<ts> > comment.md
    ha-agent-qa leak-check tests/agent-qa/.work/runs/<ts> comment.md    fail if a secret is still in them
    ha-agent-qa down                    remove the stack

    ha-agent-qa install-browser         one-time: download the Chromium that view_card uses
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
from pathlib import Path

from . import agent, comment, safety, stack
from .bootstrap import bootstrap
from .config import ConfigError, load
from .plugin import load_plugin
from .session import Session


def _load(args):
    cfg = load(args.repo, args.config, args.code)
    return cfg, load_plugin(cfg)


def cmd_up(args) -> None:
    cfg, plugin = _load(args)
    state = stack.up(cfg)
    asyncio.run(plugin.on_up(state))
    print(f"Home Assistant {cfg.ha_version} at {state['ha_url']} (container clock zone {state['container_tz']}).")
    print("Next: ha-agent-qa bootstrap")


def cmd_down(args) -> None:
    cfg, plugin = _load(args)
    if cfg.state_file.exists():
        asyncio.run(plugin.on_down(stack.load_state(cfg)))
    stack.down(cfg)


def cmd_bootstrap(args) -> None:
    cfg, plugin = _load(args)

    async def go():
        async with Session(cfg, plugin) as ctx:
            await bootstrap(ctx)

    asyncio.run(go())


def cmd_run(args) -> None:
    for var in ("AGENT_BASE_URL", "AGENT_MODEL"):
        if not os.environ.get(var):
            sys.exit(f"{var} is not set")
    cfg, plugin = _load(args)
    brief = Path(args.brief).read_text() if args.brief else None
    diff = Path(args.diff).read_text() if args.diff else None
    out = asyncio.run(agent.run(cfg, plugin, base=args.base, brief=brief, max_steps=args.max_steps,
                                headed=args.headed, diff=diff, commit=args.commit))
    print(f"\nReport: {out / 'report.md'}")
    print(f"RUN_DIR={out}")
    if args.strict_checks:
        import json

        failed = [c["name"] for c in json.loads((out / "checks.json").read_text()) if c["status"] != "pass"]
        if failed:
            sys.exit(f"checks failed: {', '.join(failed)}")


def cmd_comment(args) -> None:
    cfg, plugin = _load(args)
    state = stack.load_state(cfg) if cfg.state_file.exists() else None
    scrubber = safety.Scrubber(safety.secret_values(cfg, state), cfg.scrub, plugin.scrub)
    notes = Path(args.notes).read_text() if args.notes else None
    print(comment.build(Path(args.run_dir), cfg, plugin, scrubber, notes))


def cmd_leak_check(args) -> None:
    cfg, _ = _load(args)
    state = stack.load_state(cfg) if cfg.state_file.exists() else None
    secrets = safety.secret_values(cfg, state)
    leaking = safety.leak_check(args.paths, secrets)
    if leaking:
        sys.exit("ha-agent-qa: a secret is still present in:\n  " + "\n  ".join(leaking) +
                 "\nNothing should be posted or uploaded.")
    print(f"No secrets found ({len(secrets)} known values checked, plus token-shaped strings).")


def cmd_install_browser(args) -> None:
    cmd = [sys.executable, "-m", "playwright", "install", "chromium"]
    if args.with_deps:
        cmd.insert(4, "--with-deps")
    sys.exit(subprocess.run(cmd).returncode)


def main() -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", default=".", help="checkout that holds tests/agent-qa/qa.toml (default: current directory)")
    common.add_argument("--config", help="path to qa.toml (default: <repo>/tests/agent-qa/qa.toml)")
    common.add_argument("--code", help="checkout with the integration code under test, if not --repo "
                                       "(CI uses this to test a fork's code with the base branch's tests/agent-qa/)")

    parser = argparse.ArgumentParser(prog="ha-agent-qa", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("up", parents=[common], help="start the stack and onboard HA").set_defaults(fn=cmd_up)
    sub.add_parser("down", parents=[common], help="remove the stack").set_defaults(fn=cmd_down)
    sub.add_parser("bootstrap", parents=[common], help="add the integration and dashboard").set_defaults(fn=cmd_bootstrap)

    p = sub.add_parser("run", parents=[common], help="let the agent test the change")
    p.add_argument("--brief", help="file with the PR description or what to focus on")
    p.add_argument("--base", default="main", help="git ref the change is compared against (default: main)")
    p.add_argument("--diff", help="unified diff file to show the agent instead of running git diff "
                                  "(CI, where the code under test is not a git checkout)")
    p.add_argument("--commit", help="commit under test, for the report header (default: git HEAD of the code)")
    p.add_argument("--max-steps", type=int, help="default: [agent] max_steps in qa.toml, else 40")
    p.add_argument("--headed", action="store_true", help="show the browser")
    p.add_argument("--strict-checks", action="store_true", help="exit 1 if a harness check fails")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("comment", parents=[common], help="print the PR comment for a run")
    p.add_argument("run_dir")
    p.add_argument("--notes", help="markdown file of findings a person checked; shown first")
    p.set_defaults(fn=cmd_comment)

    p = sub.add_parser("leak-check", parents=[common],
                       help="fail if a secret is still in the given files or folders (run before publishing)")
    p.add_argument("paths", nargs="+")
    p.set_defaults(fn=cmd_leak_check)

    p = sub.add_parser("install-browser", help="download Chromium for view_card")
    p.add_argument("--with-deps", action="store_true", help="also install system libraries (Linux CI)")
    p.set_defaults(fn=cmd_install_browser)

    args = parser.parse_args()
    try:
        args.fn(args)
    except (ConfigError, stack.StackError) as err:
        sys.exit(f"ha-agent-qa: {err}")


if __name__ == "__main__":
    main()

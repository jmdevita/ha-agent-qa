"""Bring the test stack up and down.

Containers (all names start with the project, ``<domain>-qa``):

* ``-net``: a Docker network, ``--internal`` by default, so nothing on it can reach out.
* ``-homeassistant``: started and onboarded by ha-testcontainer, on that network only.
* ``-gateway``: socat, publishes HA on ``127.0.0.1:<port>`` (an internal network cannot).
* ``-egress-N``: socat, one per ``[egress] allow`` host, aliased to that host's name.
* The repo's compose services, attached to the network under their service names.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Config

SOCAT_IMAGE = "alpine/socat"
LABEL = "ha-agent-qa.project"

DEFAULT_CONFIGURATION = """\
# Written by ha-agent-qa. Location, time zone and units are set through the
# API at bootstrap so they stay changeable during a run.
default_config:

# As on a fresh install, so automations, scripts and scenes created through the
# API (or by the agent) are saved and loaded.
automation: !include automations.yaml
script: !include scripts.yaml
scene: !include scenes.yaml

logger:
  default: warning
  logs:
    custom_components.{domain}: debug
"""


class StackError(Exception):
    pass


def docker(*args: str, check: bool = True, cwd: Path | None = None) -> str:
    proc = subprocess.run(["docker", *args], capture_output=True, text=True, cwd=cwd)
    if check and proc.returncode != 0:
        raise StackError(f"docker {' '.join(args[:3])} failed: {proc.stderr.strip()[:500]}")
    return proc.stdout.strip()


def names(cfg: Config) -> dict[str, str]:
    p = cfg.project
    return {"net": f"{p}-net", "ha": f"{p}-homeassistant", "gateway": f"{p}-gateway"}


def pick_container_tz(cfg: Config) -> str:
    """A container (host clock) zone far from HA's zone, so code that reads the
    host clock instead of HA's time zone shows up as a wrong date."""
    if cfg.container_tz != "auto":
        return cfg.container_tz
    offset = datetime.now(ZoneInfo(cfg.time_zone)).utcoffset() or timedelta(0)
    return "Pacific/Honolulu" if offset >= timedelta(0) else "Pacific/Kiritimati"


def load_state(cfg: Config) -> dict:
    if not cfg.state_file.exists():
        raise StackError(f"No stack state at {cfg.state_file}. Run `ha-agent-qa up` first.")
    return json.loads(cfg.state_file.read_text())


def is_up(cfg: Config) -> bool:
    return docker("ps", "-q", "--filter", f"name=^{names(cfg)['ha']}$", check=False) != ""


def _prepare_workdir(cfg: Config) -> Path:
    cfg.workdir.mkdir(parents=True, exist_ok=True)
    (cfg.workdir / ".gitignore").write_text("*\n")  # state holds a token: never commit
    config_dir = cfg.workdir / "ha-config"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "configuration.yaml").write_text(DEFAULT_CONFIGURATION.format(domain=cfg.domain))
    for name, empty in (("automations.yaml", "[]\n"), ("scripts.yaml", ""), ("scenes.yaml", "")):
        if not (config_dir / name).exists():  # HA writes to these; keep what a running stack saved
            (config_dir / name).write_text(empty)
    if cfg.ha_config_dir:  # the repo's seeds: configuration.yaml, .storage/, helpers, ...
        shutil.copytree(cfg.ha_config_dir, config_dir, dirs_exist_ok=True)
    return config_dir


def _compose(cfg: Config, *args: str, check: bool = True) -> str:
    return docker("compose", "-p", cfg.project, "-f", str(cfg.compose), *args, check=check, cwd=cfg.compose.parent)


def _split_host(entry: str) -> tuple[str, int]:
    host, _, port = entry.partition(":")
    return host, int(port or 443)


def up(cfg: Config) -> dict:
    """Start everything and onboard HA. Returns the state (also saved)."""
    # The stack must outlive this process, so testcontainers' reaper is off;
    # `down` removes the containers by label instead.
    os.environ["TESTCONTAINERS_RYUK_DISABLED"] = "true"
    from ha_testcontainer import HATestContainer

    if is_up(cfg) and cfg.state_file.exists():
        return load_state(cfg)
    down(cfg, quiet=True)  # leftovers from a failed start

    n = names(cfg)
    label = f"{LABEL}={cfg.project}"
    config_dir = _prepare_workdir(cfg)
    container_tz = pick_container_tz(cfg)

    docker("network", "create", *(["--internal"] if cfg.lockdown else []), "--label", label, n["net"])

    if cfg.compose:
        _compose(cfg, "up", "-d")
        for cid in _compose(cfg, "ps", "-q").split():
            service = docker("inspect", "-f", '{{index .Config.Labels "com.docker.compose.service"}}', cid)
            docker("network", "connect", "--alias", service, n["net"], cid)

    docker("run", "-d", "--name", n["gateway"], "--label", label, "--restart", "unless-stopped",
           "-p", f"127.0.0.1:{cfg.ha_port}:8123", SOCAT_IMAGE,
           "TCP-LISTEN:8123,fork,reuseaddr", "TCP:homeassistant:8123")
    docker("network", "connect", n["net"], n["gateway"])

    if cfg.lockdown:
        for i, entry in enumerate(cfg.egress_allow):
            host, port = _split_host(entry)
            # Resolved here: inside the network the name points at the forwarder itself.
            ip = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
            name = f"{cfg.project}-egress-{i}"
            docker("run", "-d", "--name", name, "--label", label, "--restart", "unless-stopped", SOCAT_IMAGE,
                   f"TCP-LISTEN:{port},fork,reuseaddr", f"TCP:{ip}:{port}")
            docker("network", "connect", "--alias", host, n["net"], name)

    class _Net:  # all testcontainers needs from a Network object
        name = n["net"]

    class _HA(HATestContainer):
        def get_url(self) -> str:  # reached through the gateway, not a published port
            return cfg.ha_url

    password = secrets.token_urlsafe(18)
    ha = _HA(version=cfg.ha_version, config_path=config_dir, username="qa", password=password)
    ha.ports = {}
    ha.with_name(n["ha"]).with_network(_Net()).with_network_aliases("homeassistant")
    ha.with_kwargs(labels={LABEL: cfg.project})
    ha.with_volume_mapping(str(cfg.integration_path), f"/config/custom_components/{cfg.domain}", "ro")
    ha.with_env("TZ", container_tz)
    for key, value in cfg.ha_env.items():
        ha.with_env(key, value)
    ha.start()  # waits for HA, onboards, mints a long-lived token

    state = {
        "project": cfg.project,
        "ha_url": cfg.ha_url,
        "username": "qa",
        "password": password,
        "token": ha.get_token(),
        "container_tz": container_tz,
        "started": time.time(),
    }
    cfg.state_file.write_text(json.dumps(state, indent=2))
    cfg.state_file.chmod(0o600)
    return state


def down(cfg: Config, quiet: bool = False) -> None:
    n = names(cfg)
    # HA writes /config as root; hand the files back so the host can delete them.
    docker("exec", n["ha"], "chmod", "-R", "a+rwX", "/config", check=False)
    ids = docker("ps", "-aq", "--filter", f"label={LABEL}={cfg.project}", check=False).split()
    if ids:
        docker("rm", "-f", "-v", *ids, check=False)
    if cfg.compose:
        _compose(cfg, "down", "-v", check=False)
    docker("network", "rm", n["net"], check=False)
    shutil.rmtree(cfg.workdir / "ha-config", ignore_errors=True)
    cfg.state_file.unlink(missing_ok=True)
    if not quiet:
        print(f"Removed the {cfg.project} stack. Runs are kept in {cfg.workdir / 'runs'}.")


def ha_logs(cfg: Config, since: float | None = None) -> str:
    args = ["logs"]
    if since:
        args += ["--since", str(int(since))]
    # One stream, in order, so a line keeps its position as the log grows.
    proc = subprocess.run(["docker", *args, names(cfg)["ha"]], stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True)
    return proc.stdout


def ha_exec(cfg: Config, *cmd: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", "exec", names(cfg)["ha"], *cmd], capture_output=True, text=True)

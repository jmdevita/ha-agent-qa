"""Load a repo's ``tests/agent-qa/qa.toml``.

``root`` is the trusted checkout that holds ``tests/agent-qa/``. ``code_root``
is the checkout with the integration code under test; it defaults to ``root``
and differs in CI, where the code comes from the PR and the rest from the base
branch.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(Exception):
    pass


@dataclass
class Config:
    root: Path
    code_root: Path
    path: Path

    # [integration]
    domain: str
    integration_path: Path
    entry_input: dict | None

    # [ha]
    ha_version: str = "stable"
    ha_port: int = 8124
    time_zone: str = "UTC"
    country: str = "US"
    currency: str = "USD"
    unit_system: str = "metric"
    container_tz: str = "auto"
    ha_config_dir: Path | None = None
    ha_env: dict[str, str] = field(default_factory=dict)

    # [services]
    compose: Path | None = None
    urls: dict[str, str] = field(default_factory=dict)

    # [egress]
    lockdown: bool = True
    egress_allow: list[str] = field(default_factory=list)

    # [plugin]
    plugin_module: str | None = None
    plugin_class: str | None = None

    # [agent]
    notes: str = ""
    scenarios: list[str] = field(default_factory=list)
    watch: list[str] = field(default_factory=list)
    max_steps: int = 40
    request: dict = field(default_factory=dict)  # extra fields for every model request

    # [safety]
    secret_env: list[str] = field(default_factory=list)
    scrub: list[str] = field(default_factory=list)

    @property
    def project(self) -> str:
        return f"{self.domain.replace('_', '-')}-qa"

    @property
    def workdir(self) -> Path:
        return self.root / "tests" / "agent-qa" / ".work"

    @property
    def state_file(self) -> Path:
        return self.workdir / "state.json"

    @property
    def ha_url(self) -> str:
        return f"http://127.0.0.1:{self.ha_port}"

    @property
    def dashboard_path(self) -> str:
        return f"qa-{self.domain.replace('_', '-')}"

    @property
    def marker(self) -> str:
        return f"<!-- ha-agent-qa:{self.domain} -->"


def _expand(value: str) -> str:
    """``${VAR}`` and ``${VAR:-default}`` from the host environment."""
    return os.path.expandvars(_defaults(value))


def _defaults(value: str) -> str:
    import re

    def repl(match):
        return os.environ.get(match.group(1)) or match.group(2)

    return re.sub(r"\$\{(\w+):-([^}]*)\}", repl, value)


def load(root: Path | str = ".", config: Path | str | None = None, code_root: Path | str | None = None) -> Config:
    root = Path(root).resolve()
    path = Path(config).resolve() if config else root / "tests" / "agent-qa" / "qa.toml"
    if not path.exists():
        raise ConfigError(f"{path} not found. Run from the integration's repo, or pass --repo / --config.")
    data = tomllib.loads(path.read_text())
    code = Path(code_root).resolve() if code_root else root

    integ = data.get("integration") or {}
    domain = integ.get("domain")
    if not domain:
        raise ConfigError("[integration] domain is required")
    integration_path = code / integ.get("path", f"custom_components/{domain}")
    if not (integration_path / "manifest.json").exists():
        raise ConfigError(f"no manifest.json in {integration_path}")

    ha = data.get("ha") or {}
    services = data.get("services") or {}
    egress = data.get("egress") or {}
    plugin = data.get("plugin") or {}
    agent = data.get("agent") or {}
    safety = data.get("safety") or {}

    def rooted(value: str | None) -> Path | None:
        return (root / value) if value else None

    cfg = Config(
        root=root,
        code_root=code,
        path=path,
        domain=domain,
        integration_path=integration_path,
        entry_input=integ.get("entry"),
        ha_version=str(os.environ.get("HA_AGENT_QA_HA_VERSION") or ha.get("version", "stable")),
        ha_port=int(os.environ.get("HA_AGENT_QA_PORT") or ha.get("port", 8124)),
        time_zone=ha.get("time_zone", "UTC"),
        country=ha.get("country", "US"),
        currency=ha.get("currency", "USD"),
        unit_system=ha.get("unit_system", "metric"),
        container_tz=ha.get("container_tz", "auto"),
        ha_config_dir=rooted(ha.get("config_dir")),
        ha_env={k: _expand(str(v)) for k, v in (ha.get("env") or {}).items()},
        compose=rooted(services.get("compose")),
        urls={k: _expand(str(v)) for k, v in (services.get("urls") or {}).items()},
        lockdown=bool(egress.get("lockdown", True)),
        egress_allow=list(egress.get("allow", [])),
        plugin_module=plugin.get("module"),
        plugin_class=plugin.get("class"),
        notes=agent.get("notes", ""),
        scenarios=[_scenario(s) for s in agent.get("scenarios", [])],
        watch=list(agent.get("watch", [str(integration_path.relative_to(code))])),
        max_steps=int(agent.get("max_steps", 40)),
        request=dict(agent.get("request") or {}),
        secret_env=list(safety.get("secret_env", [])),
        scrub=list(safety.get("scrub", [])),
    )
    if cfg.compose and not cfg.compose.exists():
        raise ConfigError(f"[services] compose file not found: {cfg.compose}")
    if cfg.ha_config_dir and not cfg.ha_config_dir.is_dir():
        raise ConfigError(f"[ha] config_dir not found: {cfg.ha_config_dir}")
    return cfg


def _scenario(item) -> str:
    """A situation to cover: a string, or a table with ``situation`` and ``expect``."""
    if isinstance(item, dict):
        if not item.get("situation"):
            raise ConfigError("[agent] scenarios: a table needs `situation`")
        return f"{item['situation']}. Expected: {item['expect']}" if item.get("expect") else str(item["situation"])
    return str(item)

"""The per-repo plugin: what a repo adds on top of the generic core.

A repo's ``tests/agent-qa/qa_plugin.py`` subclasses :class:`Plugin`; see
``examples/parcel/`` for a full one. ``@tool`` methods become tools the agent
can call, with a JSON schema built from the type hints and the docstring.
``@check`` methods are assertions the core runs itself after the agent
finishes; they do not depend on the model.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import re
import sys
import types
import typing
from pathlib import Path
from typing import Any, Callable

from .config import Config, ConfigError


def tool(fn: Callable | None = None, *, name: str | None = None, parameters: dict | None = None):
    """Mark an async method ``(self, ctx, ...)`` as a tool the agent can call.

    ``parameters`` is a JSON schema for the arguments, for the rare tool whose
    arguments are too nested for type hints to describe.
    """

    def mark(f):
        f._qa_tool = name or f.__name__
        f._qa_parameters = parameters
        return f

    return mark(fn) if fn else mark


def check(fn: Callable | None = None, *, name: str | None = None):
    """Mark an async method ``(self, ctx)`` as a check run after the agent.

    Pass by returning None or True. Fail by raising AssertionError or returning
    a string that says what is wrong.
    """

    def mark(f):
        f._qa_check = name or f.__name__
        return f

    return mark(fn) if fn else mark


class Plugin:
    """Defaults that work for a simple config-flow integration."""

    #: Tag of the custom card to read in ``view_card`` (e.g. "parcelapp-card").
    #: Without it, ``view_card`` reads every ``ha-card`` on the dashboard.
    card_tag: str | None = None

    def __init__(self, config: Config):
        self.config = config

    # Setup ------------------------------------------------------------------

    async def add_entry(self, ctx) -> None:
        """Add the integration's config entry. Default: one-step config flow
        answered with ``[integration] entry`` from qa.toml."""
        domain = self.config.domain
        flow = await ctx.ha.rest("POST", "/api/config/config_entries/flow", {"handler": domain})
        if flow.get("type") != "create_entry":
            flow = await ctx.ha.rest(
                "POST", f"/api/config/config_entries/flow/{flow['flow_id']}", self.config.entry_input or {}
            )
        if flow.get("type") != "create_entry":
            raise RuntimeError(f"config flow did not finish: {flow}")

    def dashboard(self, entities: list[dict] | None = None) -> dict | None:
        """Lovelace config for the test dashboard, or None for no dashboard.

        ``entities`` is the integration's entity registry (``entity_id``,
        ``unique_id``, ``original_name``, ...) when bootstrap builds the
        dashboard, so cards can name entities whose ids depend on the data.
        Elsewhere it is None and only the view's ``path`` is used. A
        ``dashboard(self)`` without the argument also works."""
        return None

    def prompt_notes(self) -> str:
        """Integration-specific instructions appended to the agent's prompt."""
        return ""

    # Refresh ----------------------------------------------------------------

    async def before_refresh(self, ctx) -> Any:
        """Called before a refresh; the return value is passed to is_settled."""
        return None

    async def is_settled(self, ctx, marker: Any) -> bool | None:
        """Has the integration picked up new data since ``before_refresh``?

        Return None (the default) to let the core decide: it waits until the
        integration's entity states stop changing.
        """
        return None

    # Reporting --------------------------------------------------------------

    def scrub(self, text: str) -> str:
        """Last chance to remove integration-specific private data from text
        that will be published."""
        return text

    # Lifecycle --------------------------------------------------------------

    async def on_up(self, state: dict) -> None:
        """After the stack is up and HA is onboarded."""

    async def on_bootstrap(self, ctx) -> None:
        """After the entry and dashboard exist."""

    async def on_run_start(self, ctx) -> None:
        """Before the agent's first step."""

    async def on_run_end(self, ctx) -> None:
        """After the agent and the checks finish."""

    async def on_down(self, state: dict) -> None:
        """Before the stack is removed."""


# Loading --------------------------------------------------------------------


def load_plugin(config: Config) -> Plugin:
    if not config.plugin_module:
        return Plugin(config)
    spec = config.plugin_module
    if spec.endswith(".py"):
        path = config.root / spec
        if not path.exists():
            raise ConfigError(f"[plugin] module not found: {path}")
        module_spec = importlib.util.spec_from_file_location("qa_plugin", path)
        module = importlib.util.module_from_spec(module_spec)
        sys.modules["qa_plugin"] = module
        module_spec.loader.exec_module(module)
    else:
        sys.path.insert(0, str(config.root))
        module = importlib.import_module(spec)
    if config.plugin_class:
        cls = getattr(module, config.plugin_class)
    else:
        found = [
            v for v in vars(module).values()
            if isinstance(v, type) and issubclass(v, Plugin) and v is not Plugin and v.__module__ == module.__name__
        ]
        if len(found) != 1:
            raise ConfigError(f"{spec}: expected one Plugin subclass, found {len(found)}; set [plugin] class")
        cls = found[0]
    return cls(config)


# Tool registry --------------------------------------------------------------


def collect(obj: Any, attr: str) -> dict[str, Callable]:
    """Bound methods of ``obj`` marked with ``attr``, by their public name."""
    found = {}
    for _, member in inspect.getmembers(obj, predicate=inspect.ismethod):
        name = getattr(member, attr, None)
        if name:
            found[name] = member
    return found


_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", dict: "object", list: "array"}


def _type_schema(hint: Any) -> tuple[dict, bool]:
    """(JSON schema, optional?) for a type hint."""
    origin = typing.get_origin(hint)
    args = typing.get_args(hint)
    if origin in (typing.Union, types.UnionType):
        rest = [a for a in args if a is not type(None)]
        optional = len(rest) != len(args)
        if len(rest) == 1:
            return _type_schema(rest[0])[0], optional
        return {"anyOf": [_type_schema(a)[0] for a in rest]}, optional
    if origin is typing.Literal:
        kind = _JSON_TYPES.get(type(args[0]), "string")
        return {"type": kind, "enum": list(args)}, False
    if origin in (list, tuple, set):
        schema: dict = {"type": "array"}
        if args:
            schema["items"] = _type_schema(args[0])[0]
        return schema, False
    if origin is dict:
        return {"type": "object"}, False
    if hint in _JSON_TYPES:
        return {"type": _JSON_TYPES[hint]}, False
    return {}, False  # Any or unknown: no constraint


def _parse_doc(doc: str | None) -> tuple[str, dict[str, str]]:
    """Split a Google-style docstring into (description, {param: description})."""
    if not doc:
        return "", {}
    doc = inspect.cleandoc(doc)
    match = re.search(r"^Args:\s*$", doc, flags=re.M)
    if not match:
        return " ".join(doc.split()), {}
    params: dict[str, str] = {}
    base = current = None
    for line in doc[match.end():].splitlines():
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            break  # next section (Returns:, Raises:, ...)
        if base is None:
            base = indent
        found = re.match(r"(\w+)\s*(?:\([^)]*\))?:\s*(.*)$", line.strip())
        if indent == base and found:
            current = found.group(1)
            params[current] = found.group(2).strip()
        elif current:
            params[current] += " " + line.strip()
    return " ".join(doc[: match.start()].split()), params


def tool_schema(name: str, fn: Callable) -> dict:
    """OpenAI-style function schema for a tool method ``(ctx, ...)``."""
    description, param_docs = _parse_doc(fn.__doc__)
    if getattr(fn, "_qa_parameters", None):
        return {"name": name, "description": description, "parameters": fn._qa_parameters}
    hints = typing.get_type_hints(fn)
    properties: dict[str, dict] = {}
    required: list[str] = []
    params = list(inspect.signature(fn).parameters.values())
    for param in params[1:]:  # the first is ctx
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        schema, optional = _type_schema(hints.get(param.name, Any))
        if param.name in param_docs:
            schema["description"] = param_docs[param.name]
        properties[param.name] = schema
        if param.default is inspect.Parameter.empty and not optional:
            required.append(param.name)
    parameters: dict = {"type": "object", "properties": properties}
    if required:
        parameters["required"] = required
    return {"name": name, "description": description, "parameters": parameters}


def plugin_dashboard(plugin: Plugin, entities: list[dict] | None = None) -> dict | None:
    """Call ``plugin.dashboard``, passing ``entities`` only if it takes them."""
    if entities is not None and len(inspect.signature(plugin.dashboard).parameters) >= 1:
        return plugin.dashboard(entities)
    return plugin.dashboard()

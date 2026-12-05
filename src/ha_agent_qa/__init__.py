"""Shared end-to-end and AI agent QA core for Home Assistant custom integrations."""

from .plugin import Plugin, check, tool

__all__ = ["Plugin", "check", "tool"]
__version__ = "0.1.3"

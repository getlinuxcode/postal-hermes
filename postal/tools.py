"""The agent's tools. Hermes imports this alone where it has no use for the platform, such as in its CLI."""

from __future__ import annotations

from typing import Any


def register_tools(ctx: Any) -> None:
    from . import plugin

    plugin.register_tools(ctx)

"""WET MCP Server - Web Extended Toolkit for AI Agents."""

from __future__ import annotations

from importlib.metadata import version
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from wet.cli import main
    from wet.server import mcp

try:
    __version__ = version("n24q02m-wet")
except Exception:
    __version__ = version("wet-mcp")
__all__ = ["mcp", "main", "__version__"]


def __getattr__(name: str) -> object:
    if name == "main":
        from wet.cli import main as cli_main

        return cli_main
    if name == "mcp":
        from wet.server import mcp as server_mcp

        return server_mcp
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

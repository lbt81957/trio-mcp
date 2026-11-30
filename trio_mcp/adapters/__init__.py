"""CLI adapters for official Claude Code, Codex, and Antigravity CLIs."""

from trio_mcp.adapters.agy import AgyAdapter
from trio_mcp.adapters.base import AdapterHealth, TurnResult
from trio_mcp.adapters.claude import ClaudeAdapter
from trio_mcp.adapters.codex import CodexAdapter

__all__ = [
    "AdapterHealth",
    "AgyAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "TurnResult",
]

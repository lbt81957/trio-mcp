"""Run the wait CLI from the same checkout or installation as the MCP server."""

import sys

from trio_mcp.cli import app


if __name__ == "__main__":
    args = sys.argv[1:]
    cancel = args[:1] == ["--cancel"]
    app(["cancel" if cancel else "wait", *(args[1:] if cancel else args)], prog_name="trio")

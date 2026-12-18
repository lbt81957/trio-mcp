"""Run the wait CLI from the same checkout or installation as the MCP server."""

import sys

from trio_mcp.cli import app


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["--cancel"]:
        app(["cancel", *args[1:]], prog_name="trio")
    else:
        app(["wait", *args], prog_name="trio")

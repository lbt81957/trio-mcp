"""Run the wait CLI from the same checkout or installation as the MCP server."""

import sys

from trio_mcp.cli import app


if __name__ == "__main__":
    app(["wait", *sys.argv[1:]], prog_name="trio")

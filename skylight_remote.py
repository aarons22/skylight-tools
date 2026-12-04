"""FastMCP Cloud / Horizon entrypoint: ``skylight_remote.py:mcp``.

Lives at the repo root so the ``skylight_mcp`` package is importable when the
host loads this file directly. See ``skylight_mcp/remote.py`` for the server.
"""

from skylight_mcp.remote import mcp

__all__ = ["mcp"]

if __name__ == "__main__":
    mcp.run(transport="http", host="127.0.0.1", port=8000)

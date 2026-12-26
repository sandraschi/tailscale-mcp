"""PyInstaller entry point: HTTP sidecar for the Tauri shell, stdio for AI clients.

TAILSCALE_MCP_TAURI=1 (set by the shell) or MCP_TRANSPORT=http -> webapp backend on PORT;
otherwise the MCP server (see tailscalemcp.__main__).
"""

import os
import sys

if not getattr(sys, "frozen", False):
    # Dev run from the repo root; the frozen build already has the package.
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

# Eager imports for the frozen build (TAURI_PRODUCTION_PITFALLS.md section E).
import _datetime  # noqa: F401
import _strptime  # noqa: F401

import mcp.types  # noqa: F401


def _serve_webapp() -> None:
    import uvicorn

    from tailscalemcp.server import app

    port = int(os.environ.get("PORT") or os.environ.get("MCP_PORT") or "10821")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":
    if os.environ.get("TAILSCALE_MCP_TAURI") == "1" or os.environ.get("MCP_TRANSPORT", "").lower() == "http":
        _serve_webapp()
    else:
        from tailscalemcp.__main__ import main

        main()

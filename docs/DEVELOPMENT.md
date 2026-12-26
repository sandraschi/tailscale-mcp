# Development

## Setup

Python 3.12+, [uv](https://docs.astral.sh/uv/), Node 22+ and, for the installer, Rust.

```powershell
git clone https://github.com/sandraschi/tailscale-mcp
cd tailscale-mcp
just                                             # dashboard with all available commands
just bootstrap                                   # Python and web dependencies, pre-commit hooks
just serve                                       # web dashboard on 10820, backend on 10821
uv run python -m pytest tests -q
```

Without `just`, the minimal path is `uv sync`, then `uv run tailscale-mcp` (stdio MCP server).

## Ports

| Port | Use |
|------|-----|
| 10820 / 10821 | Dashboard and backend from a source checkout |
| 11348 | Backend of the installed desktop app (`tailscale-mcp-native`), so both can run together |

`native/src/backend.rs`, `native/build.ps1` and `scripts/cua-nsis-config.json` must name the same
port; `native/build.ps1` stops if they differ and bakes it into the dashboard as `VITE_API_URL`.

## Release artifacts

```powershell
just build-native    # dist/tailscale-mcp-<version>-setup.exe
just mcpb-pack       # dist/tailscale-mcp-v<version>.mcpb
just cua-nsis-test   # installs, clicks through and uninstalls the installer
```

- `run_server.py` is the entry point of the bundled backend: HTTP when the desktop shell starts it
  (`TAILSCALE_MCP_TAURI=1`), the stdio MCP server otherwise.
- The installer test needs a desktop session and uninstalls the app at the end.
- Build problems and their fixes are recorded in [BUILD_LOG.md](../BUILD_LOG.md).

# Build log

Problems met while building the installer and the Claude Desktop extension, and their fixes.

## 2026-12-26 - 2.1.2

- The app called the source checkout's backend port 10821: `beforeBuildCommand` in `native/tauri.conf.json` set its own
  `VITE_API_URL` and overrode the build script. Both now use 11348 (registered as `tailscale-mcp-native`).
- The bundled backend copied the sample `.env` on first start; its placeholder key counted as set. The sample is blank
  now and the server ignores placeholders.
- `backend.rs` ended every program that held its port and looked for a stale backend beside the app first. It now ends
  only its own backend and only starts the one in `resources/`.
- The onefile backend is two processes: the exit handler now stops the whole tree (fleet BUG-136).
- The version tag used to start a CI job that would have published its own release over the tested files; the trigger is
  removed.
- Checks: frozen backend answers over HTTP and stdio with 24 tools; the extension starts from a clean unpacked copy.

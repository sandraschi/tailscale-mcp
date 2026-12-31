"""
FastAPI application for web_sota backend (FastMCP 3.2 single-backend pattern).
Serves /health, /api/v1/tools, /api/v1/tools/call, sampling/LLM helpers, optional chat proxy, and MCP at /mcp.
"""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import requests
import structlog
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# Load .env FIRST, before any imports that may trigger os.getenv calls.
# In frozen exe (_MEIPASS), resolve .env relative to cwd (install dir).
# Also check the app data settings file for saved credentials.
_env_path = (
    Path.cwd() / ".env" if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent.parent / ".env"
)
if _env_path.exists():
    load_dotenv(_env_path, override=False)

# Installs up to 0.1.0 copied .env.example to .env, so its sample values looked like
# real credentials and hid the ones saved on the Settings page.
for _name in ("TAILSCALE_API_KEY", "TAILSCALE_TAILNET"):
    if (os.getenv(_name) or "").startswith("your_"):
        del os.environ[_name]

# Also load from app data settings.json (written by Settings page)
_settings_path = Path(os.environ.get("LOCALAPPDATA", ".")) / "com.sandraschi.tailscale-mcp" / "settings.json"
if _settings_path.exists():
    try:
        import json

        _settings = json.loads(_settings_path.read_text(encoding="utf-8"))
        for k, v in _settings.items():
            if v and not os.environ.get(k):
                os.environ[k] = str(v)
        print(f"[server] loaded {len(_settings)} settings from {_settings_path}", flush=True)
    except Exception as exc:
        print(f"[server] settings load failed: {exc}", flush=True)

# Verify and log env state AFTER loading .env
_key_check = (os.getenv("TAILSCALE_API_KEY") or "").strip()
print(f"[server] .env loaded from {_env_path} (exists={_env_path.exists()})", flush=True)
print(f"[server] TAILSCALE_API_KEY set={bool(_key_check)}", flush=True)
print(f"[server] TAILSCALE_TAILNET set={bool((os.getenv('TAILSCALE_TAILNET') or '').strip())}", flush=True)

from tailscalemcp import __version__, setup_logging
from tailscalemcp.log_api import export_logs, filter_logs, get_status
from tailscalemcp.mcp_server import server as tailscale_mcp_server
from tailscalemcp.request_log import record_request
from tailscalemcp.request_log import router as request_log_router

setup_logging()

logger = structlog.get_logger(__name__)

# Build MCP ASGI app and capture lifespan for FastAPI
if tailscale_mcp_server is not None:
    mcp_app = tailscale_mcp_server.mcp.http_app(path="/")
else:
    mcp_app = None
    logger.warning("MCP server unavailable - running in degraded mode (no API key or tailnet configured)")

# Reusable FastMCP Client - created once, not per-request
_fastmcp_client: Any = None


async def _get_client():
    """Get or create the shared FastMCP Client (async -- enters context manager)."""
    global _fastmcp_client
    if _fastmcp_client is not None:
        return _fastmcp_client
    if tailscale_mcp_server is None:
        raise HTTPException(status_code=503, detail="MCP server not initialized - set API key in Settings")
    from fastmcp.client import Client

    _fastmcp_client = Client(tailscale_mcp_server.mcp)
    await _fastmcp_client.__aenter__()
    return _fastmcp_client


app = FastAPI(
    title="Tailscale MCP Webapp Backend",
    version=__version__,
    description="REST API and MCP mount for Tailscale network controller",
    lifespan=mcp_app.lifespan if mcp_app is not None else None,
)

_tauri_desktop = os.environ.get("TAILSCALE_MCP_TAURI", "").lower() in ("1", "true", "yes")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:10820",
        "http://localhost:10820",
        "http://tauri.localhost",
        "https://tauri.localhost",
        "tauri://localhost",
    ],
    allow_origin_regex=r"https?://(?:[a-zA-Z0-9-]+\.ts\.net|.*?\.tail-[a-f0-9]+\.ts\.net|tauri\.localhost|localhost|127\.0\.0\.1|192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|100\.\d{1,3}\.\d{1,3}\.\d{1,3})(?::\d+)?$|^tauri://localhost$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

if mcp_app is not None:
    app.mount("/mcp", mcp_app)

# Backend-receipt oracle for the installer smoke test (scripts/cua-smoke.py).
app.middleware("http")(record_request)
app.include_router(request_log_router)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "tailscale-mcp-backend"}


@app.get("/api/v1/status")
async def api_status() -> dict[str, Any]:
    """Webapp helper: credential presence (no secrets) and links to Tailscale docs."""
    key = (os.getenv("TAILSCALE_API_KEY") or "").strip()
    tailnet = (os.getenv("TAILSCALE_TAILNET") or "").strip()
    env_file = str(_env_path)
    return {
        "tailscale_api_configured": bool(key and tailnet),
        "tailnet_set": bool(tailnet),
        "api_key_set": bool(key),
        "env": {
            "file": env_file,
            "exists": _env_path.exists(),
            "size_bytes": _env_path.stat().st_size if _env_path.exists() else 0,
        },
        "docs": {
            "interactive_api": "https://tailscale.com/api",
            "create_api_key": "https://login.tailscale.com/admin/settings/keys",
            "trust_credentials": "https://tailscale.com/docs/reference/trust-credentials",
        },
    }


@app.get("/api/v1/tools")
async def list_tools() -> dict[str, Any]:
    try:
        client = await _get_client()
        tools = await client.list_tools()
        return {
            "tools": [
                {
                    "name": t.name,
                    "description": getattr(t, "description", None) or "",
                    "inputSchema": getattr(t, "inputSchema", None),
                }
                for t in tools
            ]
        }
    except Exception as e:
        logger.exception("list_tools failed")
        raise HTTPException(
            status_code=500,
            detail={
                "message": str(e),
                "hint": "Check FastMCP Client and server lifespan.",
            },
        ) from e


class ToolCallRequest(BaseModel):
    name: str
    arguments: dict[str, Any] | None = None


@app.post("/api/v1/tools/call")
async def call_tool(body: ToolCallRequest) -> dict[str, Any]:
    try:
        client = await _get_client()
        result = await client.call_tool(body.name, body.arguments or {})
        content = result.content or []
        text_parts = [getattr(c, "text", str(c)) for c in content]
        return {
            "result": {
                "content": [{"type": "text", "text": "\n".join(text_parts)}],
                "data": result.data,
            },
            "data": result.data,
            "content": content,
            "is_error": result.is_error,
        }
    except Exception as e:
        logger.exception("call_tool failed")
        msg = str(e)
        hint = (
            "Set TAILSCALE_API_KEY and TAILSCALE_TAILNET for the backend process "
            "(e.g. repo root .env), then restart uvicorn. See Settings in the webapp for doc links."
        )
        low = msg.lower()
        status = 500
        if "authentication" in low or "401" in msg or "invalid api key" in low:
            status = 503
            hint = (
                "Tailscale API rejected the key. Create a new key at "
                "https://login.tailscale.com/admin/settings/keys and update the backend env."
            )
        elif "tailnet" in low and "required" in low:
            status = 503
        raise HTTPException(
            status_code=status,
            detail={"message": msg, "hint": hint, "tool": body.name},
        ) from e


class SettingsRequest(BaseModel):
    tailscale_api_key: str
    tailscale_tailnet: str


@app.post("/api/v1/settings")
async def save_settings(body: SettingsRequest) -> dict[str, Any]:
    """Persist Tailscale API key and tailnet to .env file.

    Writes TAILSCALE_API_KEY and TAILSCALE_TAILNET to .env in the install
    directory (cwd in frozen exe, repo root in dev), updates os.environ
    for the running process, and patches the MCP server instance.
    MCP tools that cached configs at startup may need a restart
    to use the new credentials.
    """
    if getattr(sys, "frozen", False):
        env_path = Path.cwd() / ".env"
    else:
        env_path = Path(__file__).resolve().parent.parent.parent / ".env"

    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines(keepends=True)

    found_key = False
    found_tailnet = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("TAILSCALE_API_KEY=") or stripped.startswith("TAILSCALE_API_KEY "):
            lines[i] = f"TAILSCALE_API_KEY={body.tailscale_api_key}\n"
            found_key = True
        elif stripped.startswith("TAILSCALE_TAILNET=") or stripped.startswith("TAILSCALE_TAILNET "):
            lines[i] = f"TAILSCALE_TAILNET={body.tailscale_tailnet}\n"
            found_tailnet = True

    if not found_key:
        lines.append(f"TAILSCALE_API_KEY={body.tailscale_api_key}\n")
    if not found_tailnet:
        lines.append(f"TAILSCALE_TAILNET={body.tailscale_tailnet}\n")

    env_path.write_text("".join(lines), encoding="utf-8")

    # Also persist to app data dir (survives reinstall/temp cleanup)
    _settings_dir = Path(os.environ.get("LOCALAPPDATA", ".")) / "com.sandraschi.tailscale-mcp"
    _settings_dir.mkdir(parents=True, exist_ok=True)
    (_settings_dir / "settings.json").write_text(
        __import__("json").dumps(
            {
                "TAILSCALE_API_KEY": body.tailscale_api_key,
                "TAILSCALE_TAILNET": body.tailscale_tailnet,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    os.environ["TAILSCALE_API_KEY"] = body.tailscale_api_key
    os.environ["TAILSCALE_TAILNET"] = body.tailscale_tailnet

    if tailscale_mcp_server is not None:
        tailscale_mcp_server.reload_credentials(body.tailscale_api_key, body.tailscale_tailnet)

    logger.info("tailscale credentials saved", tailnet=body.tailscale_tailnet)

    return {
        "success": True,
        "message": "Credentials saved and applied to all running clients.",
        "api_key_set": bool(body.tailscale_api_key.strip()),
        "tailnet_set": bool(body.tailscale_tailnet.strip()),
    }


@app.post("/api/v1/settings/test")
def test_credentials(body: SettingsRequest) -> dict[str, Any]:
    """Test a Tailscale API key + tailnet against the real API before saving."""
    url = f"https://api.tailscale.com/api/v2/tailnet/{body.tailscale_tailnet}/devices"
    try:
        r = requests.get(
            url,
            headers={"Authorization": f"Bearer {body.tailscale_api_key}"},
            timeout=15,
        )
        if r.status_code == 200:
            devices = r.json().get("devices", [])
            return {
                "success": True,
                "reachable": True,
                "device_count": len(devices),
                "message": f"Connected to tailnet {body.tailscale_tailnet} - {len(devices)} device(s) found.",
            }
        if r.status_code == 401:
            return {"success": False, "reachable": False, "message": "Authentication failed - invalid API key."}
        if r.status_code == 404:
            msg = f"Tailnet '{body.tailscale_tailnet}' not found - check the name."
            return {"success": False, "reachable": False, "message": msg}
        msg = f"Tailscale API returned HTTP {r.status_code}: {r.text[:300]}"
        return {"success": False, "reachable": False, "message": msg}
    except requests.exceptions.Timeout:
        return {"success": False, "reachable": False, "message": "Connection timed out - check network / tailnet name."}
    except Exception as e:
        safe = str(e).encode("ascii", errors="replace").decode("ascii")
        return {"success": False, "reachable": False, "message": f"Connection failed: {safe}"}


@app.get("/api/llm/providers")
async def llm_providers() -> dict[str, Any]:
    """Auto-discover local LLM providers (Ollama and LM Studio)."""
    result: dict[str, list[dict[str, str]]] = {}
    async with httpx.AsyncClient(timeout=5.0) as client:
        for name, url in [
            ("ollama", "http://127.0.0.1:11434/api/tags"),
            ("lm_studio", "http://127.0.0.1:1234/v1/models"),
        ]:
            try:
                r = await client.get(url)
                if r.status_code == 200:
                    data = r.json()
                    models = data.get("models") or data.get("data") or []
                    result[name] = [
                        {"name": m.get("name") or m.get("id", f"model-{i}")} for i, m in enumerate(models[:20])
                    ]
                else:
                    result[name] = []
            except Exception:
                result[name] = []
    return result


@app.get("/api/v1/sampling-status")
async def sampling_status() -> dict[str, Any]:
    """Redacted sampling configuration for the webapp (no secrets)."""
    base = os.getenv("TAILSCALE_SAMPLING_BASE_URL", "http://127.0.0.1:11434/v1").rstrip("/")
    model = os.getenv("TAILSCALE_SAMPLING_MODEL", "gemma4:12b")
    key = (os.getenv("TAILSCALE_SAMPLING_API_KEY") or "").strip()
    use_client = os.getenv("TAILSCALE_SAMPLING_USE_CLIENT_LLM", "").lower() in (
        "1",
        "true",
        "yes",
    )
    return {
        "sampling_base_url": base,
        "sampling_model": model,
        "sampling_api_key_configured": bool(key),
        "use_client_llm": use_client,
    }


@app.get("/api/v1/diagnostics")
async def diagnostics() -> dict[str, Any]:
    """Comprehensive server diagnostics for CUA-NSIS and user-facing health."""
    import time

    import psutil

    return {
        "success": True,
        "backend": {
            "version": __version__,
            "port": int(os.environ.get("PORT") or os.environ.get("MCP_PORT") or "10821"),
            "api_key_configured": bool((os.getenv("TAILSCALE_API_KEY") or "").strip()),
            "tailnet_configured": bool((os.getenv("TAILSCALE_TAILNET") or "").strip()),
            "mcp_server_initialized": tailscale_mcp_server is not None,
            "startup_time": time.time(),
        },
        "system": {
            "cpu_percent": psutil.cpu_percent(interval=0.1),
            "memory_percent": psutil.virtual_memory().percent,
            "disk_percent": psutil.disk_usage("/").percent,
        },
    }


@app.get("/api/v1/llm-health")
async def llm_health() -> dict[str, Any]:
    """Probe OpenAI-compatible /v1/models; fallback Ollama /api/tags."""
    base = os.getenv("TAILSCALE_SAMPLING_BASE_URL", "http://127.0.0.1:11434/v1").rstrip("/")
    key = (os.getenv("TAILSCALE_SAMPLING_API_KEY") or "").strip()
    headers: dict[str, str] = {}
    if key:
        headers["Authorization"] = f"Bearer {key}"

    result: dict[str, Any] = {
        "reachable": False,
        "endpoint_tried": None,
        "http_status": None,
        "detail": None,
        "models_sample": None,
    }

    models_url = f"{base}/models"
    result["endpoint_tried"] = models_url

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(models_url, headers=headers)
            result["http_status"] = r.status_code
            if r.status_code == 200:
                data = r.json()
                result["reachable"] = True
                mlist = data.get("data") or data.get("models")
                if isinstance(mlist, list) and mlist:
                    names: list[str] = []
                    for item in mlist[:12]:
                        if isinstance(item, dict):
                            n = item.get("id") or item.get("name")
                            if n:
                                names.append(str(n))
                    result["models_sample"] = names or None
                return result
            result["detail"] = r.text[:500]
    except Exception as e:
        result["detail"] = str(e)[:500]

    root = base.removesuffix("/v1").rstrip("/")
    if root == base:
        root = base.split("/v1", 1)[0].rstrip("/") if "/v1" in base else base
    tags_url = f"{root}/api/tags"
    result["endpoint_tried"] = tags_url
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(tags_url)
            result["http_status"] = r.status_code
            if r.status_code == 200:
                data = r.json()
                result["reachable"] = True
                models = data.get("models") if isinstance(data, dict) else None
                if isinstance(models, list):
                    names = []
                    for m in models[:12]:
                        if isinstance(m, dict) and m.get("name"):
                            names.append(str(m["name"]))
                    result["models_sample"] = names or None
            else:
                tail = r.text[:200]
                prev = result.get("detail") or ""
                result["detail"] = f"{prev} | tags http {r.status_code}: {tail}"[:800]
    except Exception as e:
        prev = result.get("detail") or ""
        result["detail"] = f"{prev} | tags err: {e!s}"[:800]

    return result


class ChatRequest(BaseModel):
    messages: list[dict[str, Any]]
    model: str | None = None
    temperature: float | None = 0.7
    max_tokens: int | None = 1024


@app.post("/api/v1/chat")
async def chat_completions(body: ChatRequest) -> dict[str, Any]:
    """Proxy to OpenAI-compatible chat/completions (Ollama, LM Studio, etc.)."""
    if not body.messages:
        raise HTTPException(status_code=400, detail="messages required")
    base = os.getenv("TAILSCALE_SAMPLING_BASE_URL", "http://127.0.0.1:11434/v1").rstrip("/")
    model = body.model or os.getenv("TAILSCALE_SAMPLING_MODEL", "gemma4:12b")
    key = (os.getenv("TAILSCALE_SAMPLING_API_KEY") or "").strip()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    url = f"{base}/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": body.messages,
        "temperature": body.temperature if body.temperature is not None else 0.7,
    }
    if body.max_tokens is not None:
        payload["max_tokens"] = body.max_tokens
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.post(url, headers=headers, json=payload)
            r.raise_for_status()
            data = r.json()
    except httpx.HTTPStatusError as e:
        err = ""
        with contextlib.suppress(Exception):
            err = e.response.text[:800]
        raise HTTPException(
            status_code=502,
            detail={"message": str(e), "body": err, "url": url},
        ) from e
    except Exception as e:
        logger.exception("chat proxy failed")
        raise HTTPException(status_code=502, detail=str(e)) from e

    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = msg.get("content") or ""
    return {
        "content": content,
        "model": data.get("model") or model,
        "raw": data,
    }


class LogSearchRequest(BaseModel):
    lines: int = 200
    min_level: str | None = None
    logger_name: str | None = None
    search: str | None = None
    tail: bool = True
    offset: int = 0


@app.get("/api/v1/logs/status")
async def log_status() -> dict[str, Any]:
    """Log rotation status, file sizes, line count."""
    return get_status()


@app.post("/api/v1/logs/search")
async def log_search(body: LogSearchRequest) -> dict[str, Any]:
    """Search/filter logs with JSONL parsing."""
    return filter_logs(
        lines=body.lines,
        min_level=body.min_level,
        logger_name=body.logger_name,
        search=body.search,
        tail=body.tail,
        offset=body.offset,
    )


@app.get("/api/v1/logs/export")
async def log_export(
    format: str = "jsonl",
    min_level: str | None = None,
    logger_name: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    """Export filtered logs as downloadable text."""
    text = export_logs(format=format, min_level=min_level, logger_name=logger_name, search=search)
    return {"text": text, "format": format, "line_count": len(text.splitlines()) if text else 0}

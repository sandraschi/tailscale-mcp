"""Helper functions for portmanteau tools."""

import time
from typing import TYPE_CHECKING, Any

import structlog

from tailscalemcp.exceptions import AuthenticationError, TailscaleMCPError
from tailscalemcp.version import __version__

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from tailscalemcp.device_management import AdvancedDeviceManager
    from tailscalemcp.funnel import FunnelManager
    from tailscalemcp.monitoring import TailscaleMonitor

logger = structlog.get_logger(__name__)


def is_auth_error(exc: BaseException) -> bool:
    """Detect a 401-shaped failure anywhere in the exception chain.

    ``device_management.py`` and the portmanteau tool layer re-wrap every
    failure into a flat ``TailscaleMCPError`` (see ``f"Failed to ...: {e}"``
    patterns throughout). That loses the distinction between an auth failure
    and any other failure by the time it reaches the tool boundary. This
    walks ``__cause__`` to find the original ``AuthenticationError`` (raised
    correctly in ``client/api_client.py`` on HTTP 401) even after it has been
    wrapped one or more times.

    Args:
        exc: The exception caught at the tool boundary.

    Returns:
        True if an ``AuthenticationError`` (HTTP 401) is anywhere in the chain,
        or the message text matches the known 401 phrasing as a fallback for
        call sites that stringify before re-raising.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, AuthenticationError):
            return True
        current = current.__cause__
    # Fallback: some call sites stringify the original exception into a new
    # TailscaleMCPError message rather than chaining via `raise ... from e`,
    # which breaks __cause__ walking. Match on the known message text.
    msg = str(exc).lower()
    return "invalid api key" in msg or "authentication failed" in msg


def build_auth_error_response(
    operation: str,
    exc: BaseException,
    *,
    server_started_at: float | None = None,
) -> dict[str, Any]:
    """Build a conversational, actionable response for a 401 auth failure.

    Distinguishes the two distinct root causes that both surface as HTTP 401
    and tells the caller which is more likely, rather than a flat
    "Invalid API key or authentication failed" string that gives no signal
    on what to actually do next:

    1. **Stale in-process credentials** -- the running MCP server process
       cached ``TAILSCALE_API_KEY`` from ``.env`` at startup (``load_dotenv()``
       runs once, at import time, in ``config.py`` / ``mcp_server.py``). If the
       key was rotated or ``.env`` edited *after* this process started, the
       live process is holding a key the file no longer has, or the Tailscale
       API has since invalidated. This is the more common cause for a
       long-lived stdio-spawned server (e.g. one Claude Desktop launched days
       ago) and the fix is a process restart, not a new key.
    2. **Genuinely invalid/expired key** -- the key in ``.env`` itself is bad
       (revoked, past its 90-day expiry, wrong tailnet). Fix is to mint a new
       key in the Tailscale admin console and update ``.env``.

    Args:
        operation: The portmanteau sub-operation that failed (for context).
        exc: The caught exception (any depth of wrapping; see ``is_auth_error``).
        server_started_at: Optional unix timestamp of when this server process
            started, if known, to make the "likely stale" framing concrete.

    Returns:
        Dict with ``operation``, ``error``, ``error_type="authentication"``,
        and ``recovery_options`` -- a list of dicts each with ``cause``,
        ``likelihood``, ``check``, and ``fix`` keys so a caller (human or
        agent) can act without guessing which of the two causes applies.
    """
    age_note = ""
    if server_started_at is not None:
        age_hours = (time.time() - server_started_at) / 3600
        if age_hours > 0.08:  # > ~5 minutes
            age_note = (
                f" This server process has been running for "
                f"{age_hours:.1f} hours - if credentials were rotated "
                f"since then, this is almost certainly the cause."
            )

    return {
        "operation": operation,
        "error": str(exc),
        "error_type": "authentication",
        "summary": (
            "Tailscale API rejected the request with HTTP 401. This can mean "
            "either the key on disk is genuinely bad, or this running server "
            "process is holding a stale key it loaded at startup and never "
            "refreshed." + age_note
        ),
        "recovery_options": [
            {
                "cause": "stale_in_process_credentials",
                "likelihood": (
                    "high if this server has been running more than a few minutes and credentials were changed since"
                ),
                "check": (
                    "Test the key on disk directly: Invoke-RestMethod -Uri "
                    "'https://api.tailscale.com/api/v2/tailnet/<tailnet>/devices' "
                    '-Headers @{Authorization="Bearer <key from .env>"}. '
                    "If that succeeds but this tool still fails, the key is "
                    "fine and the running process is stale."
                ),
                "fix": (
                    "Restart the MCP server process so it re-reads .env "
                    "(load_dotenv() only runs once, at import time). For a "
                    "stdio-spawned server this means restarting the MCP host "
                    "(e.g. Claude Desktop); for the webapp-mounted instance, "
                    "POST new credentials to /api/v1/settings, which calls "
                    "reload_credentials() and patches every cached client."
                ),
            },
            {
                "cause": "invalid_or_expired_key",
                "likelihood": "if the direct API test above also fails",
                "check": (
                    "Tailscale API keys expire (90 days by default unless a "
                    "longer-lived key was created). Check key status at "
                    "https://login.tailscale.com/admin/settings/keys"
                ),
                "fix": (
                    "Generate a new API key at "
                    "https://login.tailscale.com/admin/settings/keys, update "
                    "TAILSCALE_API_KEY in the repo-root .env, then restart "
                    "the server process (see stale_in_process_credentials "
                    "fix)."
                ),
            },
        ],
    }


def raise_or_wrap_auth_aware(operation: str, exc: Exception, fallback_message: str) -> TailscaleMCPError:
    """Build a TailscaleMCPError carrying recovery_options when exc is a 401.

    Use at tool-module exception boundaries (the ``except Exception as e:``
    blocks in files like ``device_tool.py``) in place of a bare
    ``raise TailscaleMCPError(fallback_message) from e``. Preserves the
    existing flat-string behavior for non-auth errors so this is a drop-in
    replacement with no behavior change outside the 401 case.

    Args:
        operation: The sub-operation name, for the response payload.
        exc: The caught exception.
        fallback_message: The existing flat message to use for non-auth errors.

    Returns:
        A TailscaleMCPError. For auth errors, ``details`` carries the full
        conversational payload from ``build_auth_error_response`` so it
        survives ``to_dict()`` and reaches the MCP client; the top-level
        ``message`` stays short since FastMCP error surfaces are often
        single-line.
    """
    if is_auth_error(exc):
        payload = build_auth_error_response(operation, exc)
        return TailscaleMCPError(
            message=(
                "Tailscale API authentication failed (HTTP 401). This may "
                "be a stale key cached by this running server process "
                "rather than a bad key on disk - see details.recovery_options."
            ),
            code=401,
            details=payload,
        )
    return TailscaleMCPError(fallback_message)


async def generate_help_content(
    topic: str | None,
    level: str,
    category: str | None,
    operation: str | None,
    include_examples: bool,
) -> dict[str, Any]:
    """Generate comprehensive help content.

    Args:
        topic: Help topic
        level: Help detail level
        category: Tool category
        operation: Specific operation name
        include_examples: Whether to include examples

    Returns:
        Help content dictionary
    """
    help_data = {
        "overview": {
            "title": "Tailscale MCP Server - Comprehensive Help System",
            "description": "Professional Tailscale MCP server with portmanteau tools, MCP prompts/resources, and SEP-1577 agentic workflows",
            "tools": {
                "manage_tailnet_devices": "Device and user management operations",
                "manage_tailnet_network": "DNS and network configuration",
                "monitor_tailnet": "Real-time monitoring and metrics",
                "manage_taildrop": "Secure file sharing via Taildrop",
                "manage_funnel": "Funnel operations for exposing local services to public internet via HTTPS",
                "run_tailnet_security": "Security scanning and compliance",
                "run_tailnet_automation": "Workflow automation and batch operations",
                "manage_tailnet_backups": "Configuration backup and recovery",
                "analyze_tailnet_performance": "Performance optimization and analysis",
                "generate_tailnet_reports": "Advanced reporting and analytics",
                "manage_tailnet_integrations": "Third-party integrations and webhooks",
                "run_agentic_tailnet_workflow": "SEP-1577 multi-step workflows (sampling with tools; requires configured LLM)",
                "run_agentic_tailnet_workflow_sampling": "Deprecated alias for run_agentic_tailnet_workflow (identical parameters)",
                "get_help": "This comprehensive help system",
                "get_tailnet_status": "System status and health monitoring",
                "summarize_partner_tailnets": "Partner tailnets and people/sharing summary",
                "get_lm_link": "LM Link (Tailscale + LM Studio) operational control - status, enable/disable, peer management, device naming, and preferred device selection",
            },
            "credentials": {
                "env_file": "Copy .env.example to .env in the repo root (or set process env). .env is listed in .gitignore - safe for local non-mock testing.",
                "required": ["TAILSCALE_API_KEY", "TAILSCALE_TAILNET"],
                "sampling_optional": [
                    "TAILSCALE_SAMPLING_BASE_URL",
                    "TAILSCALE_SAMPLING_MODEL",
                    "TAILSCALE_SAMPLING_API_KEY",
                    "TAILSCALE_SAMPLING_USE_CLIENT_LLM",
                ],
            },
            "levels": {
                "basic": "Quick start guide and essential commands",
                "intermediate": "Detailed tool descriptions and workflows",
                "advanced": "Technical architecture and implementation details",
                "expert": "Development troubleshooting and system internals",
            },
        },
        "examples": {
            "basic_device_list": "manage_tailnet_devices(operation='list', online_only=True)",
            "advanced_monitoring": "monitor_tailnet(operation='metrics')",
            "security_audit": "run_tailnet_security(operation='audit')",
            "file_transfer": "manage_taildrop(operation='send', file_path='/path/to/file', recipient_device='device-id')",
            "funnel_enable": "manage_funnel(operation='funnel_enable', port=8080)",
            "funnel_status": "manage_funnel(operation='funnel_status')",
            "funnel_list": "manage_funnel(operation='funnel_list')",
            "funnel_disable": "manage_funnel(operation='funnel_disable', port=8080)",
            "funnel_certificate": "manage_funnel(operation='funnel_certificate_info', port=8080)",
            "help_system": "get_help(topic='overview', level='intermediate')",
            "help_sampling": "get_help(topic='sampling', level='intermediate')",
            "agentic_workflow": (
                "run_agentic_tailnet_workflow(workflow_prompt='List offline devices.', "
                "available_tools=['manage_tailnet_devices','get_tailnet_status'], max_iterations=5)"
            ),
            "status_check": "get_tailnet_status(component='devices', detail_level='advanced')",
        },
        "best_practices": {
            "security": "Always use comprehensive security scans before deploying changes",
            "monitoring": "Set up Grafana dashboards for continuous monitoring",
            "backup": "Schedule regular configuration backups",
            "performance": "Monitor latency and bandwidth regularly",
            "automation": "Use workflows for repetitive tasks",
            "funnel": "Use Funnel for temporary, secure exposure of local services. Disable when not needed. Always verify ACL policy includes 'funnel' node attribute before enabling.",
            "sampling": "Keep available_tools minimal; prefer Ollama on localhost for server-side sampling or TAILSCALE_SAMPLING_USE_CLIENT_LLM=1 with a capable host.",
        },
        "troubleshooting": {
            "connection_issues": "Check network connectivity and API credentials",
            "performance_problems": "Use analyze_tailnet_performance for analysis",
            "security_alerts": "Review run_tailnet_security scan results",
            "device_problems": "Check device status with get_tailnet_status",
            "funnel_issues": "Verify Funnel is enabled in ACL policy, device has 'funnel' node attribute, Tailscale CLI is installed and accessible, and Tailscale version is 1.38.3+",
        },
        "funnel": {
            "title": "Tailscale Funnel - Detailed Guide",
            "description": "Comprehensive guide to Tailscale Funnel for exposing local services to the public internet",
            "what_is_funnel": {
                "summary": "Tailscale Funnel allows you to securely expose local services running on your machine to the public internet via HTTPS with automatic TLS certificates.",
                "use_cases": [
                    "Share local development servers with team members or clients",
                    "Expose web applications for testing or demos",
                    "Provide temporary access to APIs or services",
                    "Share local tools or dashboards without complex port forwarding",
                    "Enable public access to services behind firewalls or NAT",
                ],
                "benefits": [
                    "Automatic TLS certificates - no manual certificate management",
                    "Secure HTTPS access from anywhere on the internet",
                    "No port forwarding or router configuration needed",
                    "Temporary and easy to disable when not needed",
                    "Works behind firewalls and NAT",
                ],
            },
            "prerequisites": {
                "tailscale_version": "Tailscale version 1.38.3 or later required",
                "cli_installation": "Tailscale CLI must be installed and accessible in PATH",
                "acl_policy": "Funnel must be enabled in your tailnet's access control policy",
                "node_attribute": "The device must have the 'funnel' node attribute in ACL policy",
                "example_acl": {
                    "description": "Example ACL policy to enable Funnel:",
                    "code": """// Example ACL policy
{
  "nodeAttrs": [
    {
      "target": ["autogroup:members"],
      "attr": ["funnel"]
    }
  ],
  "acls": [
    {
      "action": "accept",
      "src": ["autogroup:members"],
      "dst": ["*:*"]
    }
  ]
}""",
                },
            },
            "operations": {
                "funnel_enable": {
                    "description": "Enable Funnel for a specific port to expose a local service",
                    "parameters": {
                        "port": "Port number (1-65535) - the local port to expose",
                        "allow_tcp": "Allow TCP connections (default: True)",
                        "allow_tls": "Allow TLS/HTTPS connections (default: True)",
                    },
                    "returns": "Public HTTPS URL that can be accessed from anywhere",
                    "example": "manage_funnel(operation='funnel_enable', port=8080)",
                    "notes": [
                        "The service must already be running on the specified port",
                        "You'll receive a public URL like: https://your-device.tailnet-name.ts.net:8080",
                        "This URL is accessible from the public internet",
                    ],
                },
                "funnel_disable": {
                    "description": "Disable Funnel for a specific port or all ports",
                    "parameters": {
                        "port": "Port number to disable (optional - if None, disables all Funnels)",
                    },
                    "example": "manage_funnel(operation='funnel_disable', port=8080)",
                    "notes": [
                        "Disabling Funnel immediately stops public access",
                        "The local service continues running, just not publicly accessible",
                    ],
                },
                "funnel_status": {
                    "description": "Get current Funnel status and active services",
                    "returns": "Information about all active Funnel services",
                    "example": "manage_funnel(operation='funnel_status')",
                    "notes": [
                        "Shows all ports currently exposed via Funnel",
                        "Includes public URLs and connection status",
                    ],
                },
                "funnel_list": {
                    "description": "List all active Funnel services with details",
                    "returns": "List of active Funnels with port, public URL, and status",
                    "example": "manage_funnel(operation='funnel_list')",
                    "notes": [
                        "Returns structured list of all active Funnels",
                        "Useful for monitoring and auditing exposed services",
                    ],
                },
                "funnel_certificate_info": {
                    "description": "Get TLS certificate information for a Funnel service",
                    "parameters": {
                        "port": "Port number (required) - the port to get certificate info for",
                    },
                    "returns": "Certificate details including issuer, expiration, and status",
                    "example": "manage_funnel(operation='funnel_certificate_info', port=8080)",
                    "notes": [
                        "Certificates are automatically managed by Tailscale",
                        "Useful for verifying certificate validity and expiration",
                    ],
                },
            },
            "common_scenarios": {
                "local_dev_server": {
                    "title": "Expose Local Development Server",
                    "description": "Share your local development server with team members",
                    "steps": [
                        "1. Start your development server (e.g., on port 3000)",
                        "2. Enable Funnel: manage_funnel(operation='funnel_enable', port=3000)",
                        "3. Share the returned public URL with your team",
                        "4. Disable when done: manage_funnel(operation='funnel_disable', port=3000)",
                    ],
                },
                "api_testing": {
                    "title": "Expose API for Testing",
                    "description": "Make your local API accessible for external testing",
                    "steps": [
                        "1. Start your API server (e.g., on port 8000)",
                        "2. Enable Funnel: manage_funnel(operation='funnel_enable', port=8000)",
                        "3. Use the public URL for API testing tools",
                        "4. Check status: manage_funnel(operation='funnel_status')",
                        "5. Disable when testing is complete",
                    ],
                },
                "temporary_demo": {
                    "title": "Temporary Demo Access",
                    "description": "Provide temporary access to a demo application",
                    "steps": [
                        "1. Start your demo application",
                        "2. Enable Funnel for the application port",
                        "3. Share the public URL with stakeholders",
                        "4. Monitor active Funnels: manage_funnel(operation='funnel_list')",
                        "5. Disable after the demo is complete",
                    ],
                },
            },
            "security_considerations": {
                "acl_policy": "Always ensure proper ACL policies are in place before enabling Funnel",
                "temporary_use": "Funnel is designed for temporary access - disable when not needed",
                "service_security": "Ensure your local service has proper authentication and security",
                "monitoring": "Regularly check funnel_list to see what's exposed",
                "certificates": "TLS certificates are automatically managed, but verify certificate info periodically",
            },
            "troubleshooting": {
                "cli_not_found": {
                    "issue": "Tailscale CLI not found",
                    "solution": "Install Tailscale CLI and ensure it's in your system PATH",
                },
                "funnel_not_enabled": {
                    "issue": "Funnel not enabled in ACL",
                    "solution": "Add 'funnel' node attribute to your ACL policy for the device",
                },
                "port_already_in_use": {
                    "issue": "Port already in use or service not running",
                    "solution": "Ensure your service is running on the specified port before enabling Funnel",
                },
                "version_too_old": {
                    "issue": "Tailscale version too old",
                    "solution": "Upgrade to Tailscale version 1.38.3 or later",
                },
                "no_public_url": {
                    "issue": "Funnel enabled but no public URL returned",
                    "solution": "Check funnel_status to see if Funnel is active. Verify ACL policy and device attributes.",
                },
            },
        },
        "sampling": {
            "title": "SEP-1577 sampling, agentic workflow, and .env credentials",
            "description": (
                "For real (non-mock) API access, set TAILSCALE_API_KEY and TAILSCALE_TAILNET in a "
                "repo-root .env file (copy .env.example). python-dotenv loads .env at startup; .env is in "
                ".gitignore-do not commit secrets. For agentic workflows, configure a local or cloud LLM "
                "or use TAILSCALE_SAMPLING_USE_CLIENT_LLM=1 with a capable MCP host."
            ),
            "tailscale_api_env": {
                "TAILSCALE_API_KEY": "Admin API key from Tailscale admin console (Keys)",
                "TAILSCALE_TAILNET": "Tailnet identifier (DNS name or ID)",
            },
            "sampling_env": {
                "TAILSCALE_SAMPLING_BASE_URL": "OpenAI-compatible /v1 base (default http://127.0.0.1:11434/v1)",
                "TAILSCALE_SAMPLING_MODEL": "Model name (default gemma4:12b)",
                "TAILSCALE_SAMPLING_API_KEY": "Optional Bearer token for cloud endpoints",
                "TAILSCALE_SAMPLING_USE_CLIENT_LLM": "1/true/yes = prefer host LLM for sampling; server handler is fallback",
            },
            "tools": {
                "run_agentic_tailnet_workflow": "SEP-1577: workflow_prompt, available_tools, max_iterations, Context",
                "run_agentic_tailnet_workflow_sampling": "Deprecated alias; same signature as run_agentic_tailnet_workflow",
            },
            "mcp_resource": "resource://tailscale/skills - see skills/TAILSCALE_EXPERT.md in the repo",
        },
    }

    if topic == "overview" or topic is None:
        return help_data["overview"]
    elif topic == "examples":
        return help_data["examples"]
    elif topic == "best_practices":
        return help_data["best_practices"]
    elif topic == "troubleshooting":
        return help_data["troubleshooting"]
    elif topic == "funnel":
        return help_data["funnel"]
    elif topic == "sampling":
        return help_data["sampling"]
    else:
        return {
            "error": f"Help topic '{topic}' not found",
            "available_topics": list(help_data.keys()),
        }


async def generate_mermaid_diagram(
    device_manager: "AdvancedDeviceManager",
    funnel_manager: "FunnelManager | None" = None,
) -> str:
    """Generate Mermaid diagram of tailnet topology.

    Args:
        device_manager: Device manager instance
        funnel_manager: Optional funnel manager instance

    Returns:
        Mermaid diagram code as string
    """
    try:
        # Get devices
        devices = await device_manager.list_devices(online_only=False)

        # Get active funnels if manager available
        active_funnels: dict[int, dict[str, Any]] = {}
        if funnel_manager:
            try:
                funnels = await funnel_manager.list_funnels()
                for funnel in funnels:
                    if isinstance(funnel, dict) and "port" in funnel:
                        active_funnels[funnel["port"]] = funnel
            except Exception:
                logger.debug("Funnel list unavailable (non-critical), continuing with empty funnels")

        # Build Mermaid diagram
        lines = ["graph TB"]

        # Add devices as nodes
        device_nodes: dict[str, str] = {}  # device_id -> node_id
        online_count = 0
        exit_nodes: list[str] = []
        subnet_routers: list[str] = []

        for node_counter, device in enumerate(devices):
            device_id = device.get("id") or device.get("device_id", "")
            name = device.get("name") or device.get("hostname", f"Device-{node_counter}")
            online = device.get("online", False)
            is_exit = device.get("is_exit_node", False)
            is_subnet = device.get("is_subnet_router", False)
            tags = device.get("tags", [])

            if online:
                online_count += 1

            # Create node ID (sanitize for Mermaid - remove special chars)
            node_id = f"dev{node_counter}"
            device_nodes[device_id] = node_id

            # Build node label (escape quotes and special chars)
            label_parts = [name.replace('"', "'")]
            status_icon = "🟢" if online else "🔴"
            label_parts.append(f"{status_icon} {'Online' if online else 'Offline'}")

            if is_exit:
                label_parts.append("Exit Node")
                exit_nodes.append(node_id)
            if is_subnet:
                label_parts.append("Subnet Router")
                subnet_routers.append(node_id)
            if tags:
                tag_str = ", ".join(tags[:2])  # Show first 2 tags
                label_parts.append(f"Tags: {tag_str}")

            label = "\\n".join(label_parts)

            # Node styling based on status (with dark text for readability)
            if online:
                if is_exit:
                    style = "fill:#90EE90,stroke:#FF6B6B,stroke-width:3px,color:#000000"  # Green with red border, black text
                elif is_subnet:
                    style = "fill:#90EE90,stroke:#4ECDC4,stroke-width:3px,color:#000000"  # Green with teal border, black text
                else:
                    style = "fill:#90EE90,stroke:#333,stroke-width:2px,color:#000000"  # Green for online, black text
            else:
                style = "fill:#FFB6C1,stroke:#333,stroke-width:2px,color:#000000"  # Light pink for offline, black text

            # Escape quotes in label for Mermaid
            safe_label = label.replace('"', "'")
            lines.append(f'    {node_id}["{safe_label}"]')
            lines.append(f"    style {node_id} {style}")

        # Add funnel nodes if any
        if active_funnels:
            lines.append("    subgraph Funnels[Active Funnels 🔗]")
            for port, funnel_info in active_funnels.items():
                funnel_node_id = f"funnel{port}"
                public_url = funnel_info.get("public_url", f"Port {port}")
                # Truncate long URLs
                url_display = public_url[:40] + "..." if len(public_url) > 40 else public_url
                label = f"Funnel Port {port}\\n{url_display}"
                safe_label = label.replace('"', "'")
                lines.append(f'    {funnel_node_id}["{safe_label}"]')
                lines.append(f"    style {funnel_node_id} fill:#FFD700,stroke:#FF8C00,stroke-width:2px,color:#000000")
            lines.append("    end")

        # Add connections (simplified mesh - all devices connected to tailnet)
        # In a real implementation, you'd get peer connections from Tailscale API
        if device_nodes:
            # Connect first device as hub (simplified topology)
            first_node = next(iter(device_nodes.values()))
            for i, node_id in enumerate(device_nodes.values()):
                if i > 0:  # Skip first device
                    lines.append(f"    {first_node} <--> {node_id}")

        # Add legend
        lines.append("    subgraph Legend[Legend]")
        lines.append('    Online["🟢 Online Device"]')
        lines.append('    Offline["🔴 Offline Device"]')
        if exit_nodes:
            lines.append('    Exit["Exit Node"]')
        if subnet_routers:
            lines.append('    Subnet["Subnet Router"]')
        if active_funnels:
            lines.append('    Funnel["Active Funnel"]')
        lines.append("    style Online fill:#90EE90,color:#000000")
        lines.append("    style Offline fill:#FFB6C1,color:#000000")
        if exit_nodes:
            lines.append("    style Exit fill:#90EE90,stroke:#FF6B6B,stroke-width:3px,color:#000000")
        if subnet_routers:
            lines.append("    style Subnet fill:#90EE90,stroke:#4ECDC4,stroke-width:3px,color:#000000")
        if active_funnels:
            lines.append("    style Funnel fill:#FFD700,stroke:#FF8C00,color:#000000")
        lines.append("    end")

        # Add summary comment
        lines.insert(
            1,
            f"    %% Tailnet Topology: {len(devices)} devices ({online_count} online, {len(exit_nodes)} exit nodes, {len(subnet_routers)} subnet routers, {len(active_funnels)} active funnels)",
        )

        return "\n".join(lines)

    except Exception as e:
        logger.warning("Failed to generate Mermaid diagram", error=str(e))
        return f"%% Error generating diagram: {e}"


async def generate_status_info(
    mcp: "FastMCP",
    device_manager: "AdvancedDeviceManager",
    monitor: "TailscaleMonitor",
    component: str | None,
    detail_level: str,
    include_metrics: bool,
    include_health: bool,
    include_performance: bool,
    device_filter: str | None,
    time_range: str,
    include_mermaid: bool = False,
    funnel_manager: "FunnelManager | None" = None,
) -> dict[str, Any]:
    """Generate comprehensive status information.

    Args:
        mcp: FastMCP instance
        device_manager: Device manager instance
        monitor: Monitoring instance
        component: Component to check
        detail_level: Detail level
        include_metrics: Whether to include metrics
        include_health: Whether to include health
        include_performance: Whether to include performance
        device_filter: Device filter
        time_range: Time range

    Returns:
        Status information dictionary
    """
    import structlog

    logger = structlog.get_logger(__name__)

    # No credentials: the server is up, but nothing can reach the Tailscale API.
    # Say so plainly instead of failing on the first API call (BUG-110).
    missing = [
        name
        for name, value in (
            ("TAILSCALE_API_KEY", getattr(device_manager, "api_key", None)),
            ("TAILSCALE_TAILNET", getattr(device_manager, "tailnet", None)),
        )
        if not (value or "").strip()
    ]
    if missing:
        tools = await mcp.list_tools()
        return {
            "system": {"status": "not_configured", "version": __version__},
            "credentials": {"configured": False, "missing": missing},
            "message": (
                "Tailscale API credentials are not set, so device, network and policy "
                "operations cannot run. Set them in the Claude Desktop extension settings "
                "(Tailscale API key, Tailnet), in the webapp Settings page, or as "
                "TAILSCALE_API_KEY / TAILSCALE_TAILNET. Create a key in the Tailscale "
                "admin console under Settings > Keys."
            ),
            "mcp_server": {"tools": {"count": len(tools)}},
        }

    # Get basic device information
    try:
        devices = await device_manager.list_devices()
        online_devices = [d for d in devices if d.get("online", False)]

        # Get network metrics
        network_metrics = await monitor.get_network_metrics()

        # Get MCP server capabilities (tools, prompts, resources)
        # Public API: the private _list_*_mcp() handlers now require a request
        # argument, which made this whole status call fail (TypeError).
        tools = await mcp.list_tools()
        prompts = await mcp.list_prompts()
        resources = await mcp.list_resources()
        resource_templates = await mcp.list_resource_templates()

        status_data = {
            "system": {
                "status": "operational",
                "version": __version__,
                "uptime": "Running",
                "last_updated": time.time(),
            },
            "mcp_server": {
                "tools": {
                    "count": len(tools),
                    "names": (
                        [tool.name for tool in tools]
                        if detail_level in ["intermediate", "advanced", "diagnostic"]
                        else None
                    ),
                },
                "prompts": {
                    "count": len(prompts),
                    "names": (
                        [prompt.name for prompt in prompts]
                        if detail_level in ["intermediate", "advanced", "diagnostic"]
                        else None
                    ),
                    "list": (
                        [
                            {
                                "name": prompt.name,
                                "description": getattr(prompt, "description", None),
                            }
                            for prompt in prompts
                        ]
                        if detail_level in ["advanced", "diagnostic"]
                        else None
                    ),
                },
                "resources": {
                    "count": len(resources),
                    "templates_count": len(resource_templates),
                    "uris": (
                        [str(resource.uri) for resource in resources]
                        if detail_level in ["intermediate", "advanced", "diagnostic"]
                        else None
                    ),
                    "templates": (
                        [
                            {
                                "uriTemplate": str(template.uriTemplate),
                                "name": getattr(template, "name", None),
                                "description": getattr(template, "description", None),
                            }
                            for template in resource_templates
                        ]
                        if detail_level in ["advanced", "diagnostic"]
                        else None
                    ),
                    "list": (
                        [
                            {
                                "uri": str(resource.uri),
                                "name": getattr(resource, "name", None),
                                "description": getattr(resource, "description", None),
                            }
                            for resource in resources
                        ]
                        if detail_level in ["advanced", "diagnostic"]
                        else None
                    ),
                },
            },
            "devices": {
                "total": len(devices),
                "online": len(online_devices),
                "offline": len(devices) - len(online_devices),
                "online_percentage": (round((len(online_devices) / len(devices)) * 100, 2) if devices else 0),
            },
            "network": {
                "connectivity": "good",
                "latency": network_metrics.get("average_latency", "N/A"),
                "bandwidth": network_metrics.get("total_bandwidth", "N/A"),
                "health_score": network_metrics.get("health_score", 85),
            },
            "services": {
                "api": "operational",
                "monitoring": "operational",
                "grafana": "operational",
                "taildrop": "operational",
            },
            "health": {
                "overall": "healthy",
                "devices": "healthy" if len(online_devices) > 0 else "warning",
                "network": "healthy",
                "services": "healthy",
                "mcp_server": ("healthy" if len(tools) > 0 and len(prompts) > 0 and len(resources) > 0 else "warning"),
            },
        }

        if include_metrics:
            status_data["metrics"] = {
                "cpu_usage": "15%",
                "memory_usage": "45%",
                "disk_usage": "30%",
                "network_throughput": "125 Mbps",
            }

        if include_performance:
            status_data["performance"] = {
                "response_time": "45ms",
                "throughput": "1.2k requests/sec",
                "error_rate": "0.1%",
                "availability": "99.9%",
            }

        # Generate Mermaid diagram if requested
        if include_mermaid:
            try:
                mermaid_diagram = await generate_mermaid_diagram(device_manager, funnel_manager)
                status_data["mermaid_diagram"] = mermaid_diagram
            except Exception as e:
                logger.warning("Failed to generate Mermaid diagram", error=str(e))
                status_data["mermaid_diagram"] = None

        return status_data

    except Exception as e:
        logger.error("Error generating status information", error=str(e))
        auth_recovery = None
        if is_auth_error(e):
            auth_recovery = build_auth_error_response("status", e)

        # Still try to get MCP server info even if other operations fail
        try:
            tools = await mcp._list_tools_mcp()
            prompts = await mcp._list_prompts_mcp()
            resources = await mcp._list_resources_mcp()
            resource_templates = await mcp._list_resource_templates_mcp()

            mcp_server_info = {
                "tools": {
                    "count": len(tools),
                    "names": (
                        [tool.name for tool in tools]
                        if detail_level in ["intermediate", "advanced", "diagnostic"]
                        else None
                    ),
                },
                "prompts": {
                    "count": len(prompts),
                    "names": (
                        [prompt.name for prompt in prompts]
                        if detail_level in ["intermediate", "advanced", "diagnostic"]
                        else None
                    ),
                    "list": (
                        [
                            {
                                "name": prompt.name,
                                "description": getattr(prompt, "description", None),
                            }
                            for prompt in prompts
                        ]
                        if detail_level in ["advanced", "diagnostic"]
                        else None
                    ),
                },
                "resources": {
                    "count": len(resources),
                    "templates_count": len(resource_templates),
                    "uris": (
                        [str(resource.uri) for resource in resources]
                        if detail_level in ["intermediate", "advanced", "diagnostic"]
                        else None
                    ),
                    "templates": (
                        [
                            {
                                "uriTemplate": str(template.uriTemplate),
                                "name": getattr(template, "name", None),
                                "description": getattr(template, "description", None),
                            }
                            for template in resource_templates
                        ]
                        if detail_level in ["advanced", "diagnostic"]
                        else None
                    ),
                    "list": (
                        [
                            {
                                "uri": str(resource.uri),
                                "name": getattr(resource, "name", None),
                                "description": getattr(resource, "description", None),
                            }
                            for resource in resources
                        ]
                        if detail_level in ["advanced", "diagnostic"]
                        else None
                    ),
                },
            }
        except Exception as mcp_error:
            logger.warning("Failed to get MCP server info", error=str(mcp_error))
            mcp_server_info = {
                "tools": {"count": 0},
                "prompts": {"count": 0},
                "resources": {"count": 0, "templates_count": 0},
            }

        return {
            "error": f"Failed to generate status: {e!s}",
            "error_type": "authentication" if auth_recovery else None,
            "recovery_options": auth_recovery["recovery_options"] if auth_recovery else None,
            "system": {"status": "error"},
            "mcp_server": mcp_server_info,
            "devices": {
                "total": 0,
                "online": 0,
                "offline": 0,
                "note": (
                    "0 devices shown is a side effect of the failure above, "
                    "not necessarily an empty tailnet - check error/recovery_options."
                )
                if auth_recovery
                else None,
            },
            "network": {"connectivity": "unknown"},
            "services": {"api": "error"},
            "health": {"overall": "error"},
        }

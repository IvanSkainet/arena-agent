"""unified_bridge import surface: core imports."""
from __future__ import annotations

from arena.admin.browseract import browseract_status as _browseract_status_runtime  # noqa: E402,F401
from arena.admin.handlers import make_admin_handlers  # noqa: E402,F401
from arena.admin.runtime import (  # noqa: E402,F401
    CLOUDFLARED_STATE as _CLOUDFLARED_STATE,
    cloudflared_funnel_action as _cloudflared_funnel_action_runtime,
    sys_funnel_status as _sys_funnel_status_runtime,
    tailscale_funnel_action as _tailscale_funnel_action_runtime,
    token_regenerate as _token_regenerate_runtime,
)
from arena.admin.sync_factories import (  # noqa: E402,F401
    make_bore_status_sync,
    make_browseract_status_sync,
    make_cloudflared_funnel_action_sync,
    make_cloudflared_status_sync,
    make_ngrok_status_sync,
    make_sys_funnel_sync,
    make_tailscale_funnel_action_sync,
    make_token_path,
    make_token_regen_sync,
    make_zerotier_status_sync,
)
from arena.admin.zerotier import zerotier_status as _zerotier_status_runtime  # noqa: E402,F401
from arena.api_v2.handlers import (  # noqa: E402,F401
    DEPRECATED_ENDPOINTS as _DEPRECATED_ENDPOINTS,
    cfg_get_max_timeout,
    make_v2_handlers,
)
from arena.auth.handlers import make_user_handlers  # noqa: E402,F401
from arena.auth.runtime import AuthRuntimeContext, make_auth_runtime  # noqa: E402,F401
from arena.auth.users import UserStore  # noqa: E402,F401
from arena.batch.handlers import make_batch_handlers  # noqa: E402,F401

# ============================================================================
# DESKTOP CONTROL STATE (v2.9.0)
# ============================================================================
# The control-lease state and helpers now live in arena/control.py; re-exported
# here so existing references (`unified_bridge._control_state`, etc.) keep working.
from arena.bootstrap import (
    daemonize as _daemonize_runtime,  # noqa: E402,F401
    ensure_session_env as _ensure_session_env_runtime,
    get_bridge_port as _get_bridge_port_runtime,
    load_config_file as _load_config_file_runtime,
    resolve_token as _resolve_token_runtime,
    setup_logging as _setup_logging_runtime,
)
from arena.cluster.handlers import make_cluster_handlers  # noqa: E402,F401
from arena.cluster.runtime import (  # noqa: E402,F401
    CLUSTER_CONFIG as _cluster_config,
    CLUSTER_STATE as _cluster_state,
    cluster_heartbeat_loop as _cluster_runtime_heartbeat_loop,
    get_node_id as _cluster_get_node_id,
    start_cluster_heartbeat,
    stop_cluster_heartbeat,
)

# ============================================================================
# VERSION & CONSTANTS
# ============================================================================
# Version, filesystem paths and tunable limits now live in arena/constants.py;
# re-exported here so existing references (`unified_bridge.VERSION`, `APP_DIR`, …)
# keep working.
from arena.constants import (  # noqa: E402,F401
    APP_DIR,
    AUDIT,
    AUDIT_CMD_LIMIT,
    BRIDGE_DIR,
    BRIDGE_LOG,
    DEFAULT_MAX_CONCURRENT,
    DEFAULT_MAX_OUTPUT,
    MAX_BODY,
    REQUEST_LOG,
    TOKEN_FILE,
    VERSION,
)
from arena.control import (  # noqa: E402,F401
    _control_check,
    _control_lock,
    _control_record_agent_action,
    _control_state,
)
from arena.errors import (  # noqa: E402,F401
    AuthError,
    BridgeError,
    BridgeTimeoutError,
    ErrorMiddlewareContext,
    ForbiddenError,
    NotFoundError,
    ResourceError,
    ValidationError,
    make_error_middleware,
)
from arena.events.handlers import make_event_handlers  # noqa: E402,F401
from arena.events.runtime import (
    EVENT_SUBSCRIBERS as _event_subscribers,  # noqa: E402,F401
    emit_event as _events_emit_event,
)
from arena.exec.handlers import make_exec_handlers  # noqa: E402,F401
from arena.exec.runner import (  # noqa: E402,F401
    ACTIVE_PROCESSES,
    active_processes_snapshot,
    run_shell_command,
)
from arena.files.fs_view_create import make_fs_view_create_handlers  # noqa: E402,F401
from arena.files.handlers import make_file_handlers  # noqa: E402,F401
from arena.gateway.handlers import make_gateway_handlers  # noqa: E402,F401
from arena.gateway.runtime import GW_WHITELIST, gw_allowed, gw_run_sync as _gw_run_sync  # noqa: E402,F401
from arena.grpc.handlers import make_grpc_handlers  # noqa: E402,F401
from arena.grpc.runtime import (  # noqa: E402,F401
    GRPC_CONFIG as _grpc_config,
    grpc_handler as _grpc_handler,
    grpc_server_loop as _grpc_server_loop,
    grpc_server_task as _grpc_server_task,
    start_grpc_server,
    stop_grpc_server,
)
from arena.gui.handlers import (  # noqa: E402,F401
    DASHBOARD_V2_HTML as _DASHBOARD_V2_HTML,
    GUI_LOGIN_HTML as _GUI_LOGIN_HTML,
    make_gui_handlers,
)
from arena.mcp.handlers import make_mcp_handlers  # noqa: E402,F401
from arena.mcp.runtime import (  # noqa: E402,F401
    MCP_SESSION_MAX_AGE_MS,
    MCP_SESSIONS,
    cleanup_mcp_sessions as _mcp_cleanup_sessions,
    now_ms,
    sid,
)
from arena.mcp.tools import McpToolContext, make_mcp_tool_runtime  # noqa: E402,F401
from arena.mobile import list_devices as _mobile_status_runtime  # noqa: E402,F401
from arena.profiles.handlers import (  # noqa: E402,F401
    PROFILES_DIR as _PROFILES_DIR,
    ensure_profiles_dir as _profiles_ensure_profiles_dir,
    make_profile_handlers,
)
from arena.public.handlers import make_public_handlers  # noqa: E402,F401
from arena.rate_limit import (  # noqa: E402,F401
    _rate_limit_lock,
    _rate_limit_max,
    _rate_limit_store,
    _rate_limit_window,
    _rl_v2_config,
    _rl_v2_lock,
    _rl_v2_store,
    check_rate_limit as rl_check_rate_limit,
    check_rate_limit_v2 as rl_check_rate_limit_v2,
    rate_limit_stats,
    update_rate_limit_config,
)
from arena.sandbox.handlers import make_sandbox_handlers  # noqa: E402,F401
from arena.sandbox.runtime import (
    SANDBOX_CONFIG as _sandbox_config,  # noqa: E402,F401
    run_sandboxed as _sandbox_run_sandboxed,
)

# Security primitives (command blocklist, desktop-input-injection guard, and
# SSRF URL validation) now live in arena/security.py. Re-exported here so
# existing references and tests (`unified_bridge.blocked_reason`, etc.) keep working.
from arena.security import (  # noqa: E402,F401
    _INPUT_INJECTION_PATTERNS,
    BLOCK_PATTERNS,
    _is_input_injection_cmd,
    _validate_url,
    blocked_reason,
)
from arena.tls.handlers import (  # noqa: E402,F401
    TLS_CONFIG as _tls_config,
    generate_self_signed_cert as _tls_generate_self_signed_cert,
    get_tailscale_cert as _tls_get_tailscale_cert,
    make_tls_handlers,
)
from arena.watchdog.handlers import make_watchdog_handlers  # noqa: E402,F401
from arena.watchdog.runtime import (  # noqa: E402,F401
    WATCHDOG_STATE as _watchdog_state,
    start_watchdog as _watchdog_start,
    stop_watchdog as _watchdog_stop,
    watchdog_loop as _watchdog_loop,
)

__all__ = [
    "ACTIVE_PROCESSES", "APP_DIR", "AUDIT", "AUDIT_CMD_LIMIT", "AuthError", "AuthRuntimeContext", "BLOCK_PATTERNS",
    "BRIDGE_DIR", "BRIDGE_LOG", "BridgeError", "BridgeTimeoutError", "DEFAULT_MAX_CONCURRENT", "DEFAULT_MAX_OUTPUT",
    "ErrorMiddlewareContext", "ForbiddenError", "GW_WHITELIST", "MAX_BODY", "MCP_SESSIONS",
    "MCP_SESSION_MAX_AGE_MS", "McpToolContext", "NotFoundError", "REQUEST_LOG", "ResourceError", "TOKEN_FILE",
    "UserStore", "VERSION", "ValidationError", "_CLOUDFLARED_STATE", "_DASHBOARD_V2_HTML", "_DEPRECATED_ENDPOINTS",
    "_GUI_LOGIN_HTML", "_INPUT_INJECTION_PATTERNS", "_PROFILES_DIR", "_browseract_status_runtime",
    "_cloudflared_funnel_action_runtime", "_cluster_config", "_cluster_get_node_id",
    "_cluster_runtime_heartbeat_loop", "_cluster_state", "_control_check", "_control_lock",
    "_control_record_agent_action", "_control_state", "_daemonize_runtime", "_ensure_session_env_runtime",
    "_event_subscribers", "_events_emit_event", "_get_bridge_port_runtime", "_grpc_config", "_grpc_handler",
    "_grpc_server_loop", "_grpc_server_task", "_gw_run_sync", "_is_input_injection_cmd",
    "_load_config_file_runtime", "_mcp_cleanup_sessions", "_mobile_status_runtime", "_profiles_ensure_profiles_dir",
    "_rate_limit_lock", "_rate_limit_max", "_rate_limit_store", "_rate_limit_window", "_resolve_token_runtime",
    "_rl_v2_config", "_rl_v2_lock", "_rl_v2_store", "_sandbox_config", "_sandbox_run_sandboxed",
    "_setup_logging_runtime", "_sys_funnel_status_runtime", "_tailscale_funnel_action_runtime", "_tls_config",
    "_tls_generate_self_signed_cert", "_tls_get_tailscale_cert", "_token_regenerate_runtime", "_validate_url",
    "_watchdog_loop", "_watchdog_start", "_watchdog_state", "_watchdog_stop", "_zerotier_status_runtime",
    "active_processes_snapshot", "annotations", "blocked_reason", "cfg_get_max_timeout", "gw_allowed",
    "make_admin_handlers", "make_auth_runtime", "make_batch_handlers", "make_bore_status_sync",
    "make_browseract_status_sync", "make_cloudflared_funnel_action_sync", "make_cloudflared_status_sync",
    "make_cluster_handlers", "make_error_middleware", "make_event_handlers", "make_exec_handlers",
    "make_file_handlers", "make_fs_view_create_handlers", "make_gateway_handlers", "make_grpc_handlers",
    "make_gui_handlers", "make_mcp_handlers", "make_mcp_tool_runtime", "make_ngrok_status_sync",
    "make_profile_handlers", "make_public_handlers", "make_sandbox_handlers", "make_sys_funnel_sync",
    "make_tailscale_funnel_action_sync", "make_tls_handlers", "make_token_path", "make_token_regen_sync",
    "make_user_handlers", "make_v2_handlers", "make_watchdog_handlers", "make_zerotier_status_sync", "now_ms",
    "rate_limit_stats", "rl_check_rate_limit", "rl_check_rate_limit_v2", "run_shell_command", "sid",
    "start_cluster_heartbeat", "start_grpc_server", "stop_cluster_heartbeat", "stop_grpc_server",
    "update_rate_limit_config",
]

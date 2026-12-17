"""Domain feature route registration beyond core/CDP/desktop."""
from __future__ import annotations

from collections.abc import Callable, Mapping

from aiohttp import web

# One path, three methods, one handler: named once so the three registrations
# cannot drift apart.
_WATCH_FILES = "/v1/watch/files"
_MISSION_SCHEDULES = "/v1/mission/schedules"
_USERS = "/v1/users"


def _cognitive_and_relay_routes(app: web.Application, handlers: Mapping[str, Callable]) -> None:
    """Cognitive, relay and OpenAI-gateway routes."""
    app.router.add_get("/v1/recall", handlers["handle_v1_recall"])
    app.router.add_get("/v1/recall/digest", handlers["handle_v1_recall_digest"])
    app.router.add_post("/v1/plan", handlers["handle_v1_plan"])
    app.router.add_post("/v1/react", handlers["handle_v1_react"])
    app.router.add_post("/v1/reflect", handlers["handle_v1_reflect"])
    app.router.add_get("/v1/audit/stats", handlers["handle_v1_audit_stats"])
    app.router.add_get("/v1/tasks", handlers["handle_v1_tasks_get"])
    app.router.add_post("/v1/tasks", handlers["handle_v1_tasks_post"])
    app.router.add_post("/v1/tasks/clean", handlers["handle_v1_tasks_clean"])
    app.router.add_post("/v1/relay/send", handlers["handle_v1_relay_send"])
    app.router.add_get("/v1/relay/poll", handlers["handle_v1_relay_poll"])
    app.router.add_post("/v1/relay/reply", handlers["handle_v1_relay_reply"])
    app.router.add_get("/v1/relay/replies", handlers["handle_v1_relay_replies"])
    app.router.add_get("/v1/relay/status", handlers["handle_v1_relay_status"])
    app.router.add_get("/openai/v1/models", handlers["handle_v1_openai_models"])
    app.router.add_post("/openai/v1/chat/completions", handlers["handle_v1_openai_chat_completions"])
    app.router.add_post("/openai/v1/responses", handlers["handle_v1_openai_responses"])
    app.router.add_post("/openai/v1/embeddings", handlers["handle_v1_openai_embeddings"])


def _game_watch_and_skill_routes(app: web.Application, handlers: Mapping[str, Callable]) -> None:
    """Game, file-watch and skill routes."""
    app.router.add_get("/v1/game/boe/status", handlers["handle_v1_boe_status"])
    app.router.add_post("/v1/game/boe/wait_inbox", handlers["handle_v1_boe_wait_inbox"])
    app.router.add_get("/v1/game/boe/read_turn", handlers["handle_v1_boe_read_turn"])
    app.router.add_post("/v1/game/boe/write_json", handlers["handle_v1_boe_write_json"])
    app.router.add_post("/v1/game/boe/complete_turn", handlers["handle_v1_boe_complete_turn"])
    app.router.add_post("/v1/game/boe/fail_turn", handlers["handle_v1_boe_fail_turn"])
    app.router.add_post("/v1/game/boe/repair_turn", handlers["handle_v1_boe_repair_turn"])
    app.router.add_get(_WATCH_FILES, handlers["handle_v1_watch_files"])
    app.router.add_post(_WATCH_FILES, handlers["handle_v1_watch_files"])
    app.router.add_delete(_WATCH_FILES, handlers["handle_v1_watch_files"])
    app.router.add_get("/v1/skills", handlers["handle_v1_skills"])
    app.router.add_post("/v1/skills/install", handlers["handle_v1_skills_install"])
    app.router.add_post("/v1/skills/uninstall", handlers["handle_v1_skills_uninstall"])
    app.router.add_post("/v1/skills/run", handlers["handle_v1_skills_run"])


def _mission_and_hook_routes(app: web.Application, handlers: Mapping[str, Callable]) -> None:
    """Hook, agent and mission routes."""
    app.router.add_get("/v1/hooks", handlers["handle_v1_hooks"])
    app.router.add_get("/v1/agents", handlers["handle_v1_agents"])
    app.router.add_get("/v1/subagents", handlers["handle_v1_subagents"])
    app.router.add_post("/v1/subagents/spawn", handlers["handle_v1_subagents_spawn"])
    app.router.add_get("/v1/mission/show", handlers["handle_v1_mission_show"])
    app.router.add_get("/v1/mission/status", handlers["handle_v1_mission_status"])
    app.router.add_get("/v1/mission/report", handlers["handle_v1_mission_report"])
    app.router.add_get("/v1/mission/history", handlers["handle_v1_mission_history"])
    app.router.add_get("/v1/mission/lineage", handlers["handle_v1_mission_lineage"])
    app.router.add_get("/v1/mission/family", handlers["handle_v1_mission_family"])
    app.router.add_get("/v1/mission/catalog", handlers["handle_v1_mission_catalog"])
    app.router.add_get(_MISSION_SCHEDULES, handlers["handle_v1_mission_schedules"])
    app.router.add_get("/v1/mission/schedules/state", handlers["handle_v1_mission_schedules_state"])
    app.router.add_get("/v1/mission/templates", handlers["handle_v1_mission_templates"])
    app.router.add_post("/v1/mission/compose", handlers["handle_v1_mission_compose"])
    app.router.add_post("/v1/mission/propose", handlers["handle_v1_mission_propose"])
    app.router.add_post("/v1/mission/create", handlers["handle_v1_mission_create"])
    app.router.add_post("/v1/mission/run", handlers["handle_v1_mission_run"])
    app.router.add_post("/v1/mission/rerun", handlers["handle_v1_mission_rerun"])
    app.router.add_post("/v1/mission/recover", handlers["handle_v1_mission_recover"])
    app.router.add_post("/v1/mission/followup", handlers["handle_v1_mission_followup"])
    app.router.add_post("/v1/mission/iterate", handlers["handle_v1_mission_iterate"])
    app.router.add_post(_MISSION_SCHEDULES, handlers["handle_v1_mission_schedules"])
    app.router.add_delete(_MISSION_SCHEDULES, handlers["handle_v1_mission_schedules"])
    app.router.add_post("/v1/mission/schedules/tick", handlers["handle_v1_mission_schedules_tick"])


def _extension_metrics_and_admin_routes(app: web.Application, handlers: Mapping[str, Callable]) -> None:
    """Extension, metrics, admin and browser routes."""
    app.router.add_get("/v1/extension/policies", handlers["handle_v1_extension_policies"])
    app.router.add_get("/v1/extension/instructions", handlers["handle_v1_extension_instructions"])
    app.router.add_post("/v1/extension/preview", handlers["handle_v1_extension_preview"])
    app.router.add_post("/v1/extension/execute", handlers["handle_v1_extension_execute"])
    app.router.add_get("/v1/metrics", handlers["handle_v1_metrics"])
    app.router.add_get("/v1/logs", handlers["handle_v1_logs"])
    # v3.95.0 -- live-metrics for Dashboard sparklines.
    app.router.add_get("/v1/live-metrics", handlers["handle_v1_live_metrics"])
    app.router.add_get("/v1/live-metrics/stream", handlers["handle_v1_live_metrics_stream"])

    app.router.add_get("/metrics", handlers["handle_prometheus_metrics"])
    app.router.add_get("/api-docs", handlers["handle_api_docs"])
    app.router.add_get("/openapi.json", handlers["handle_api_docs"])

    app.router.add_post("/v1/browser/browse", handlers["handle_v1_browser_browse"])
    app.router.add_get("/v1/events", handlers["handle_v1_events"])
    app.router.add_post("/v1/skills/reload", handlers["handle_v1_skills_reload"])
    app.router.add_get("/v1/audit/log", handlers["handle_v1_audit_log"])
    app.router.add_get("/v1/watchdog", handlers["handle_v1_watchdog"])
    app.router.add_post("/v1/watchdog", handlers["handle_v1_watchdog"])
    app.router.add_get(_USERS, handlers["handle_v1_users"])
    app.router.add_post(_USERS, handlers["handle_v1_users"])
    app.router.add_delete(_USERS, handlers["handle_v1_users"])
    app.router.add_post("/v1/batch", handlers["handle_v1_batch"])
    app.router.add_get("/v1/profiles", handlers["handle_v1_profiles"])
    app.router.add_post("/v1/profiles", handlers["handle_v1_profiles"])
    app.router.add_post("/v1/profiles/{name}/load", handlers["handle_v1_profiles_load"])
    app.router.add_get("/v1/alerts", handlers["handle_v1_alerts"])
    app.router.add_post("/v1/alerts", handlers["handle_v1_alerts"])
    app.router.add_get("/v1/tls", handlers["handle_v1_tls"])
    app.router.add_post("/v1/tls", handlers["handle_v1_tls"])
    app.router.add_get("/v1/grpc", handlers["handle_v1_grpc"])
    app.router.add_post("/v1/grpc", handlers["handle_v1_grpc"])
    app.router.add_get("/gui/v2", handlers["handle_gui_v2"])
    app.router.add_get("/v1/ratelimit", handlers["handle_v1_ratelimit"])
    app.router.add_post("/v1/ratelimit", handlers["handle_v1_ratelimit"])
    app.router.add_get("/v1/sandbox", handlers["handle_v1_sandbox"])
    app.router.add_post("/v1/sandbox", handlers["handle_v1_sandbox"])
    app.router.add_get("/v1/cluster", handlers["handle_v1_cluster"])
    app.router.add_post("/v1/cluster", handlers["handle_v1_cluster"])


def register_domain_routes(app: web.Application, handlers: Mapping[str, Callable]) -> None:
    """Register the cognitive-domain routes on the app."""
    _cognitive_and_relay_routes(app, handlers)
    _game_watch_and_skill_routes(app, handlers)
    _mission_and_hook_routes(app, handlers)
    _extension_metrics_and_admin_routes(app, handlers)

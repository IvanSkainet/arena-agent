"""Domain feature route registration beyond core/CDP/desktop."""
from __future__ import annotations

from collections.abc import Callable, Mapping

from aiohttp import web


def _cognitive_and_relay_routes(app: web.Application, h: Mapping[str, Callable]) -> None:
    """Cognitive, relay and OpenAI-gateway routes."""
    app.router.add_get("/v1/recall", h["handle_v1_recall"])
    app.router.add_get("/v1/recall/digest", h["handle_v1_recall_digest"])
    app.router.add_post("/v1/plan", h["handle_v1_plan"])
    app.router.add_post("/v1/react", h["handle_v1_react"])
    app.router.add_post("/v1/reflect", h["handle_v1_reflect"])
    app.router.add_get("/v1/audit/stats", h["handle_v1_audit_stats"])
    app.router.add_get("/v1/tasks", h["handle_v1_tasks_get"])
    app.router.add_post("/v1/tasks", h["handle_v1_tasks_post"])
    app.router.add_post("/v1/tasks/clean", h["handle_v1_tasks_clean"])
    app.router.add_post("/v1/relay/send", h["handle_v1_relay_send"])
    app.router.add_get("/v1/relay/poll", h["handle_v1_relay_poll"])
    app.router.add_post("/v1/relay/reply", h["handle_v1_relay_reply"])
    app.router.add_get("/v1/relay/replies", h["handle_v1_relay_replies"])
    app.router.add_get("/v1/relay/status", h["handle_v1_relay_status"])
    app.router.add_get("/openai/v1/models", h["handle_v1_openai_models"])
    app.router.add_post("/openai/v1/chat/completions", h["handle_v1_openai_chat_completions"])
    app.router.add_post("/openai/v1/responses", h["handle_v1_openai_responses"])
    app.router.add_post("/openai/v1/embeddings", h["handle_v1_openai_embeddings"])


def _game_watch_and_skill_routes(app: web.Application, h: Mapping[str, Callable]) -> None:
    """Game, file-watch and skill routes."""
    app.router.add_get("/v1/game/boe/status", h["handle_v1_boe_status"])
    app.router.add_post("/v1/game/boe/wait_inbox", h["handle_v1_boe_wait_inbox"])
    app.router.add_get("/v1/game/boe/read_turn", h["handle_v1_boe_read_turn"])
    app.router.add_post("/v1/game/boe/write_json", h["handle_v1_boe_write_json"])
    app.router.add_post("/v1/game/boe/complete_turn", h["handle_v1_boe_complete_turn"])
    app.router.add_post("/v1/game/boe/fail_turn", h["handle_v1_boe_fail_turn"])
    app.router.add_post("/v1/game/boe/repair_turn", h["handle_v1_boe_repair_turn"])
    app.router.add_get("/v1/watch/files", h["handle_v1_watch_files"])
    app.router.add_post("/v1/watch/files", h["handle_v1_watch_files"])
    app.router.add_delete("/v1/watch/files", h["handle_v1_watch_files"])
    app.router.add_get("/v1/skills", h["handle_v1_skills"])
    app.router.add_post("/v1/skills/install", h["handle_v1_skills_install"])
    app.router.add_post("/v1/skills/uninstall", h["handle_v1_skills_uninstall"])
    app.router.add_post("/v1/skills/run", h["handle_v1_skills_run"])


def _mission_and_hook_routes(app: web.Application, h: Mapping[str, Callable]) -> None:
    """Hook, agent and mission routes."""
    app.router.add_get("/v1/hooks", h["handle_v1_hooks"])
    app.router.add_get("/v1/agents", h["handle_v1_agents"])
    app.router.add_get("/v1/subagents", h["handle_v1_subagents"])
    app.router.add_post("/v1/subagents/spawn", h["handle_v1_subagents_spawn"])
    app.router.add_get("/v1/mission/show", h["handle_v1_mission_show"])
    app.router.add_get("/v1/mission/status", h["handle_v1_mission_status"])
    app.router.add_get("/v1/mission/report", h["handle_v1_mission_report"])
    app.router.add_get("/v1/mission/history", h["handle_v1_mission_history"])
    app.router.add_get("/v1/mission/lineage", h["handle_v1_mission_lineage"])
    app.router.add_get("/v1/mission/family", h["handle_v1_mission_family"])
    app.router.add_get("/v1/mission/catalog", h["handle_v1_mission_catalog"])
    app.router.add_get("/v1/mission/schedules", h["handle_v1_mission_schedules"])
    app.router.add_get("/v1/mission/schedules/state", h["handle_v1_mission_schedules_state"])
    app.router.add_get("/v1/mission/templates", h["handle_v1_mission_templates"])
    app.router.add_post("/v1/mission/compose", h["handle_v1_mission_compose"])
    app.router.add_post("/v1/mission/propose", h["handle_v1_mission_propose"])
    app.router.add_post("/v1/mission/create", h["handle_v1_mission_create"])
    app.router.add_post("/v1/mission/run", h["handle_v1_mission_run"])
    app.router.add_post("/v1/mission/rerun", h["handle_v1_mission_rerun"])
    app.router.add_post("/v1/mission/recover", h["handle_v1_mission_recover"])
    app.router.add_post("/v1/mission/followup", h["handle_v1_mission_followup"])
    app.router.add_post("/v1/mission/iterate", h["handle_v1_mission_iterate"])
    app.router.add_post("/v1/mission/schedules", h["handle_v1_mission_schedules"])
    app.router.add_delete("/v1/mission/schedules", h["handle_v1_mission_schedules"])
    app.router.add_post("/v1/mission/schedules/tick", h["handle_v1_mission_schedules_tick"])


def _extension_metrics_and_admin_routes(app: web.Application, h: Mapping[str, Callable]) -> None:
    """Extension, metrics, admin and browser routes."""
    app.router.add_get("/v1/extension/policies", h["handle_v1_extension_policies"])
    app.router.add_get("/v1/extension/instructions", h["handle_v1_extension_instructions"])
    app.router.add_post("/v1/extension/preview", h["handle_v1_extension_preview"])
    app.router.add_post("/v1/extension/execute", h["handle_v1_extension_execute"])
    app.router.add_get("/v1/metrics", h["handle_v1_metrics"])
    app.router.add_get("/v1/logs", h["handle_v1_logs"])
    # v3.95.0 -- live-metrics for Dashboard sparklines.
    app.router.add_get("/v1/live-metrics", h["handle_v1_live_metrics"])
    app.router.add_get("/v1/live-metrics/stream", h["handle_v1_live_metrics_stream"])

    app.router.add_get("/metrics", h["handle_prometheus_metrics"])
    app.router.add_get("/api-docs", h["handle_api_docs"])
    app.router.add_get("/openapi.json", h["handle_api_docs"])

    app.router.add_post("/v1/browser/browse", h["handle_v1_browser_browse"])
    app.router.add_get("/v1/events", h["handle_v1_events"])
    app.router.add_post("/v1/skills/reload", h["handle_v1_skills_reload"])
    app.router.add_get("/v1/audit/log", h["handle_v1_audit_log"])
    app.router.add_get("/v1/watchdog", h["handle_v1_watchdog"])
    app.router.add_post("/v1/watchdog", h["handle_v1_watchdog"])
    app.router.add_get("/v1/users", h["handle_v1_users"])
    app.router.add_post("/v1/users", h["handle_v1_users"])
    app.router.add_delete("/v1/users", h["handle_v1_users"])
    app.router.add_post("/v1/batch", h["handle_v1_batch"])
    app.router.add_get("/v1/profiles", h["handle_v1_profiles"])
    app.router.add_post("/v1/profiles", h["handle_v1_profiles"])
    app.router.add_post("/v1/profiles/{name}/load", h["handle_v1_profiles_load"])
    app.router.add_get("/v1/alerts", h["handle_v1_alerts"])
    app.router.add_post("/v1/alerts", h["handle_v1_alerts"])
    app.router.add_get("/v1/tls", h["handle_v1_tls"])
    app.router.add_post("/v1/tls", h["handle_v1_tls"])
    app.router.add_get("/v1/grpc", h["handle_v1_grpc"])
    app.router.add_post("/v1/grpc", h["handle_v1_grpc"])
    app.router.add_get("/gui/v2", h["handle_gui_v2"])
    app.router.add_get("/v1/ratelimit", h["handle_v1_ratelimit"])
    app.router.add_post("/v1/ratelimit", h["handle_v1_ratelimit"])
    app.router.add_get("/v1/sandbox", h["handle_v1_sandbox"])
    app.router.add_post("/v1/sandbox", h["handle_v1_sandbox"])
    app.router.add_get("/v1/cluster", h["handle_v1_cluster"])
    app.router.add_post("/v1/cluster", h["handle_v1_cluster"])


def register_domain_routes(app: web.Application, h: Mapping[str, Callable]) -> None:
    """Register the cognitive-domain routes on the app."""
    _cognitive_and_relay_routes(app, h)
    _game_watch_and_skill_routes(app, h)
    _mission_and_hook_routes(app, h)
    _extension_metrics_and_admin_routes(app, h)

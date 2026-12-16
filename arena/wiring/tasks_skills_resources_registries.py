"""task, skill and resource handler/runtime wiring."""
from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

from arena import home as arena_home
from arena.app_keys import APP_CFG
from arena.relay.openai_handlers import make_openai_handlers
from arena.wiring.env import RuntimeEnv
from arena.wiring.extension_bridge_wiring import build_extension_bridge_registry
from arena.wiring.mission_lifecycle_wiring import build_mission_lifecycle_registry
from arena.wiring.mission_resource_wiring import build_resource_registry


def _task_registry(env: RuntimeEnv, registry: dict[str, Any], module_globals: MutableMapping[str, Any]) -> None:
    """Task queue, task handlers: the operator's /v1/tasks surface."""
    task_queue_runtime_ctx = env.TaskQueueRuntimeContext(
        inbox=env.INBOX,
        running=env.RUNNING,
        done=env.DONE,
        failed=env.FAILED,
        default_cwd=lambda: str(arena_home.sandbox_home()),
        now=env.utc_now,
    )
    task_queue_runtime = env.make_task_queue_runtime(task_queue_runtime_ctx)
    registry.update({
        "_task_queue_runtime_ctx": task_queue_runtime_ctx,
        "_task_queue_runtime": task_queue_runtime,
        "_tasks_list_sync": task_queue_runtime.tasks_list_sync,
        "_task_submit_sync": task_queue_runtime.task_submit_sync,
        "_tasks_clean_sync": task_queue_runtime.tasks_clean_sync,
    })

    task_handler_ctx = env.TaskHandlerContext(
        require_auth=env.require_auth,
        record_request=env._record_request,
        cors_json_response=env._cors_json_response,
        executor=env._EXECUTOR,
        tasks_list_sync=registry["_tasks_list_sync"],
        task_submit_sync=registry["_task_submit_sync"],
        tasks_clean_sync=registry["_tasks_clean_sync"],
        audit=env.audit,
    )
    task_handlers = env.make_task_handlers(task_handler_ctx)
    env.export_handler_attrs(registry, task_handlers, {"handle_v1_tasks_get": "tasks_get", "handle_v1_tasks_post": "tasks_post", "handle_v1_tasks_clean": "tasks_clean"})
    registry.update({"_task_handler_ctx": task_handler_ctx, "_task_handlers": task_handlers})


def _relay_registry(env: RuntimeEnv, registry: dict[str, Any], module_globals: MutableMapping[str, Any]) -> None:
    """The relay mailbox and the OpenAI-compatible gateway on top of it."""
    # v4.166.0: the operator <-> agent mailbox. Deliberately separate from
    # the task queue above -- that one EXECUTES what it is given, which is
    # wrong for prose (verified on a live bridge: a plain sentence posted
    # to /v1/tasks came back state=failed, exit_code=1).
    relay_handler_ctx = env.RelayHandlerContext(
        require_auth=env.require_auth,
        record_request=env.record_request,
        cors_json_response=env._cors_json_response,
        executor=env._EXECUTOR,
        relay_root=lambda: module_globals["ROOT_AGENT"] / "relay",
        audit=env.audit,
    )
    relay_handlers = env.make_relay_handlers(relay_handler_ctx)
    env.export_handler_attrs(registry, relay_handlers, {
        "handle_v1_relay_send": "relay_send",
        "handle_v1_relay_poll": "relay_poll",
        "handle_v1_relay_reply": "relay_reply",
        "handle_v1_relay_replies": "relay_replies",
        "handle_v1_relay_status": "relay_status",
    })
    registry.update({"_relay_handler_ctx": relay_handler_ctx,
                     "_relay_handlers": relay_handlers})
    # #730: OpenAI-compatible gateway; same mailbox, same context.
    openai_handlers = make_openai_handlers(relay_handler_ctx)
    env.export_handler_attrs(registry, openai_handlers, {
        "handle_v1_openai_models": "models",
        "handle_v1_openai_chat_completions": "chat_completions",
        "handle_v1_openai_responses": "responses",
        "handle_v1_openai_embeddings": "embeddings",
    })
    registry.update({"_openai_handlers": openai_handlers})


def _boe_registry(env: RuntimeEnv, registry: dict[str, Any]) -> None:
    """Game handlers that are exposed through the same registry."""
    from arena.game.boe_handlers import make_boe_handlers

    boe_handler_ctx = env.BoeHandlerContext(
        require_auth=env.require_auth,
        record_request=env.record_request,
        cors_json_response=env._cors_json_response,
        executor=env._EXECUTOR,
        audit=env.audit,
    )
    boe_handlers_map = make_boe_handlers(boe_handler_ctx)
    env.export_handler_attrs(registry, boe_handlers_map, {
        "handle_v1_boe_status": "boe_status",
        "handle_v1_boe_wait_inbox": "boe_wait_inbox",
        "handle_v1_boe_read_turn": "boe_read_turn",
        "handle_v1_boe_write_json": "boe_write_json",
        "handle_v1_boe_complete_turn": "boe_complete_turn",
        "handle_v1_boe_fail_turn": "boe_fail_turn",
        "handle_v1_boe_repair_turn": "boe_repair_turn",
    })
    registry.update({"_boe_handler_ctx": boe_handler_ctx,
                     "_boe_handlers": boe_handlers_map})


def _skill_registry(env: RuntimeEnv, registry: dict[str, Any], module_globals: MutableMapping[str, Any]) -> None:
    """Skill runtime and skill handlers."""
    skill_runtime_ctx = env.SkillRuntimeContext(
        skills_dir=lambda: module_globals["SKILLS_DIR"],
        root_agent=lambda: module_globals["ROOT_AGENT"],
        bin_dir=lambda: module_globals["BIN"],
        subprocess_kwargs=env._subprocess_kwargs,
    )
    skill_runtime = env.make_skill_runtime(skill_runtime_ctx)
    registry.update({
        "_skill_runtime_ctx": skill_runtime_ctx,
        "_skill_runtime": skill_runtime,
        "_skills_list_sync": skill_runtime.skills_list_sync,
        "_parse_skill_folder": skill_runtime.parse_skill_folder_compat,
        "_skill_install_sync": skill_runtime.skill_install_sync,
        "_normalize_third_party_skill_name": skill_runtime.normalize_third_party_skill_name,
        "_skill_uninstall_sync": skill_runtime.skill_uninstall_sync,
        "_skills_run_sync": skill_runtime.skills_run_sync,
        "_skill_path_is_safe": skill_runtime.skill_path_is_safe,
    })

    skill_handler_ctx = env.SkillHandlerContext(
        require_auth=env.require_auth,
        record_request=env._record_request,
        cors_json_response=env._cors_json_response,
        executor=env._EXECUTOR,
        skills_list_with_cache=env._skills_list_sync_with_cache,
        skills_cache_reset=env._skills_cache_reset,
        skill_install_sync=registry["_skill_install_sync"],
        skill_uninstall_sync=registry["_skill_uninstall_sync"],
        skills_run_sync=lambda *args, **kwargs: registry["_skills_run_sync"](*args, **kwargs),
        skill_path_is_safe=registry["_skill_path_is_safe"],
        audit=env.audit,
        log_info=env.log.info,
    )
    skill_handlers = env.make_skill_handlers(skill_handler_ctx)
    env.export_handler_attrs(registry, skill_handlers, {"handle_v1_skills": "skills", "handle_v1_skills_install": "install", "handle_v1_skills_uninstall": "uninstall", "handle_v1_skills_run": "run", "handle_v1_skills_reload": "reload"})
    registry.update({"_skill_handler_ctx": skill_handler_ctx, "_skill_handlers": skill_handlers})


def _agentic_registry(env: RuntimeEnv, registry: dict[str, Any], module_globals: MutableMapping[str, Any]) -> None:
    """Planner, agentic (react/reflect) runtime and handlers."""
    def _agentic_app_config() -> dict[str, Any]:
        app_ref = module_globals.get("_app_ref")
        return app_ref.get(APP_CFG, {}) if app_ref else {}

    agentic_runtime_ctx = env.AgenticRuntimeContext(
        build_plan=env.build_plan,
        recall_sync=env._recall_sync,
        common_status=module_globals["common_status"],
        app_config=_agentic_app_config,
        doctor_sync=module_globals["_doctor_sync"],
        sysinfo_sync=module_globals["_sysinfo_sync"],
        tasks_list_sync=registry["_tasks_list_sync"],
        file_watch_list_sync=env._file_watch_list_sync,
        browser_head_sync=env._browser_head_sync,
    )
    agentic_runtime = env.make_agentic_runtime(agentic_runtime_ctx)
    registry.update({
        "_agentic_app_config": _agentic_app_config,
        "_agentic_runtime_ctx": agentic_runtime_ctx,
        "_agentic_runtime": agentic_runtime,
        "_react_sync": agentic_runtime.react_sync,
        "_reflect_sync": agentic_runtime.reflect_sync,
    })

    planner_handler_ctx = env.PlannerHandlerContext(
        require_auth=env.require_auth,
        record_request=env._record_request,
        cors_json_response=env._cors_json_response,
        build_plan=env.build_plan,
        audit=env.audit,
    )
    planner_handlers = env.make_planner_handlers(planner_handler_ctx)
    env.export_handler_attrs(registry, planner_handlers, {"handle_v1_plan": "plan"})
    registry.update({"_planner_handler_ctx": planner_handler_ctx, "_planner_handlers": planner_handlers})

    agentic_handler_ctx = env.AgenticHandlerContext(
        require_auth=env.require_auth,
        record_request=env._record_request,
        cors_json_response=env._cors_json_response,
        react_sync=registry["_react_sync"],
        reflect_sync=registry["_reflect_sync"],
        audit=env.audit,
    )
    agentic_handlers = env.make_agentic_handlers(agentic_handler_ctx)
    env.export_handler_attrs(registry, agentic_handlers, {"handle_v1_react": "react", "handle_v1_reflect": "reflect"})
    registry.update({"_agentic_handler_ctx": agentic_handler_ctx, "_agentic_handlers": agentic_handlers})


def _file_watch_registry(env: RuntimeEnv, registry: dict[str, Any]) -> None:
    """File-watch handlers."""
    file_watch_handler_ctx = env.FileWatchHandlerContext(
        require_auth=env.require_auth,
        record_request=env._record_request,
        cors_json_response=env._cors_json_response,
        app_cfg_key=APP_CFG,
        home=env.Path.home(),
        list_sync=env._file_watch_list_sync,
        add_sync=env._file_watch_add_sync,
        remove_sync=env._file_watch_remove_sync,
        utc_now=env.utc_now,
    )
    file_watch_handlers = env.make_file_watch_handlers(file_watch_handler_ctx)
    env.export_handler_attrs(registry, file_watch_handlers, {"handle_v1_watch_files": "watch_files"})
    registry.update({"_file_watch_handler_ctx": file_watch_handler_ctx, "_file_watch_handlers": file_watch_handlers})


def build_tasks_skills_resources_registries(module_globals: MutableMapping[str, Any]) -> dict[str, Any]:
    """Build task queue, skill and resource compatibility globals/handlers."""
    env = RuntimeEnv(module_globals)
    registry: dict[str, Any] = {}
    _task_registry(env, registry, module_globals)
    _relay_registry(env, registry, module_globals)
    _boe_registry(env, registry)
    _skill_registry(env, registry, module_globals)
    _agentic_registry(env, registry, module_globals)
    _file_watch_registry(env, registry)
    build_resource_registry(env, registry)
    build_mission_lifecycle_registry(env, registry)
    build_extension_bridge_registry(env, registry)
    return registry

"""Desktop input endpoint handlers."""
from __future__ import annotations

import asyncio
import shutil
from typing import Any

from aiohttp import web

from arena.desktop.availability import builder_refusal
from arena.desktop.input import build_click_command, build_key_command, build_mouse_command, build_type_command
from arena.handler_context import DesktopHandlerContext
from arena.handler_errors import BodyFieldError
from arena.handler_helpers import controlled, json_object_body
from arena.handler_params import body_float


async def _windows_mouse(ctx: DesktopHandlerContext, point: tuple[int, int], absolute: bool) -> web.Response:
    """Move the pointer through user32: to a position, or by a delta when not `absolute` (#617)."""
    from arena.desktop.backends import windows_input

    x, y = point
    try:
        await asyncio.get_running_loop().run_in_executor(None, lambda: windows_input.mouse_move(x, y, absolute))
    except Exception as exc:
        ctx.record_request(is_error=True, count_request=False)
        return ctx.cors_json_response({"ok": False, "error": f"Windows mouse move failed: {exc}"}, status=500)
    return ctx.cors_json_response({
        "ok": True, "x": x, "y": y, "absolute": absolute, "tool": "user32", "backend": "windows",
    })


async def _move_mouse(ctx: DesktopHandlerContext, request: web.Request) -> web.Response:
    """POST /v1/desktop/mouse: to a position, or by a delta when `absolute` is false."""
    ctx.control_record_agent_action()
    body = await json_object_body(request)
    x = body.get("x")
    y = body.get("y")
    if x is None or y is None:
        ctx.record_request(is_error=True, count_request=False)
        return ctx.cors_json_response({"ok": False, "error": "missing 'x' and/or 'y'"}, status=400)
    env = ctx.detect_desktop_env()
    absolute = bool(body.get("absolute", True))
    if env.get("has_win32_input"):
        return await _windows_mouse(ctx, (int(x), int(y)), absolute)

    cmd, tool, err = build_mouse_command(env=env, x=int(x), y=int(y), absolute=absolute)
    if err:
        refusal, status = builder_refusal(err)
        return ctx.cors_json_response(refusal, status=status)
    result = await ctx.desktop_exec(cmd, timeout=10)
    return ctx.cors_json_response({"ok": result.get("ok"), "x": int(x), "y": int(y), "absolute": absolute, "tool": tool})


def _why_not_typed(text: object) -> str | None:
    """Why the Windows backend cannot type this text, or None when it can."""
    from arena.desktop.backends.windows_typing import code_units

    try:
        code_units(text)
    except ValueError as exc:
        return str(exc)
    return None


async def _windows_type(ctx: DesktopHandlerContext, text: Any, asked: dict[str, Any]) -> web.Response:
    """Type through user32; text that cannot be typed is refused before anything is selected (#681)."""
    # Asked before Ctrl+A: a refusal that says "nothing was typed" must not
    # have selected the field's content first.
    refused = _why_not_typed(text)
    if refused:
        ctx.record_request(is_error=True, count_request=False)
        return ctx.cors_json_response({"ok": False, "error": refused}, status=400)

    def press() -> None:
        from arena.desktop.backends import windows as _win

        if asked["clear"]:
            # Ctrl+A then type — equivalent to the Linux "select all + type" combo.
            _win.key("a", modifiers=["ctrl"])
        # round(), not int(): int() truncates, so a 0.6 ms delay asked for by
        # a caller became 0 -- no delay at all -- and every fraction silently
        # lost precision. The Windows backend sleeps `delay_ms / 1000`, so the
        # nearest millisecond is the most it can honour (cubic).
        _win.type_text(text, delay_ms=round(asked["delay"]))

    try:
        await asyncio.get_running_loop().run_in_executor(None, press)
    except Exception as exc:
        ctx.record_request(is_error=True, count_request=False)
        return ctx.cors_json_response({"ok": False, "error": f"Windows type failed: {exc}"}, status=500)
    return ctx.cors_json_response({
        "ok": True, "text": text, "tool": "user32", "backend": "windows",
        "ensure_latin": asked["ensure_latin"], "layout_switched": False,
    })


def make_desktop_input_handlers(ctx: DesktopHandlerContext):
    async def _check_required_title(body):
        require_title = body.get("require_active_title")
        if require_title:
            active = await ctx.get_active_window()
            if active and require_title.lower() not in active.get("title", "").lower():
                return ctx.cors_json_response({
                    "ok": False,
                    "error": "input_guard_failed",
                    "message": "Active window does not match required title",
                    "active_window": active,
                    "required_title_contains": require_title,
                }, status=409)
        return None

    async def _win32_call(fn, *args, **kwargs):
        """Run a sync win32 backend call in the default executor."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, lambda: fn(*args, **kwargs))

    @controlled(ctx)
    async def handle_v1_desktop_click(request: web.Request) -> web.Response:
        body = await json_object_body(request)
        x = body.get("x")
        y = body.get("y")
        if x is None or y is None:
            ctx.record_request(is_error=True, count_request=False)
            return ctx.cors_json_response({"ok": False, "error": "missing 'x' and/or 'y' coordinates"}, status=400)
        guard = await _check_required_title(body)
        if guard:
            return guard
        ctx.control_record_agent_action()
        env = ctx.detect_desktop_env()

        # v4.81.0: native Windows path.
        if env.get("has_win32_input"):  # pragma: no cover
            try:
                from arena.desktop.backends import windows as _win
                await _win32_call(_win.click, int(x), int(y),
                                  button=body.get("button", "left"),
                                  double=body.get("double", False))
                return ctx.cors_json_response({
                    "ok": True, "x": int(x), "y": int(y),
                    "button": body.get("button", "left"),
                    "double": body.get("double", False),
                    "tool": "user32", "backend": "windows",
                })
            except Exception as exc:
                ctx.record_request(is_error=True, count_request=False)
                return ctx.cors_json_response({"ok": False, "error": f"Windows click failed: {exc}"}, status=500)

        cmd, tool, err = build_click_command(
            env=env,
            x=int(x),
            y=int(y),
            button=body.get("button", "left"),
            double=body.get("double", False),
            activate=body.get("activate", True),
            has_kdotool=shutil.which("kdotool") is not None,
        )
        if err:
            body_, status = builder_refusal(err)
            return ctx.cors_json_response(body_, status=status)
        result = await ctx.desktop_exec(cmd, timeout=10)
        if not result.get("ok"):
            ctx.record_request(is_error=True, count_request=False)
            return ctx.cors_json_response({"ok": False, "error": f"Click failed ({tool}): {result.get('stderr', result.get('error', ''))}"}, status=500)
        return ctx.cors_json_response({"ok": True, "x": int(x), "y": int(y), "button": body.get("button", "left"), "double": body.get("double", False), "tool": tool})

    @controlled(ctx)
    async def handle_v1_desktop_type(request: web.Request) -> web.Response:
        body = await json_object_body(request)
        guard = await _check_required_title(body)
        if guard:
            return guard
        ctx.control_record_agent_action()
        text = body.get("text")
        if text is None:
            ctx.record_request(is_error=True, count_request=False)
            return ctx.cors_json_response({"ok": False, "error": "missing 'text' parameter"}, status=400)
        # #272: `delay` is interpolated into a shell command string by
        # `build_type_command`, so a string like "1; id" was command
        # injection. `body_float` refuses a non-number with a 400 naming
        # the field, and rejects NaN and the infinities.
        #
        # Float rather than int: 12.5 is a delay callers actually send to
        # slow typing in timing-sensitive apps, and both xdotool and the
        # builder accept it. `body_int` would have answered 400 to a
        # request that works today -- a compatibility regression riding
        # along with a security fix (aikido, cubic).
        delay = body_float(body, "delay", default=50.0)
        if not 0 <= delay <= 10_000:
            # Bounds live here rather than in `body_float` because they
            # are this endpoint's, not the parser's: a delay of a billion
            # milliseconds is a wedged desktop, not a typing speed.
            #
            # The *raw* field goes to the error, not the parsed float:
            # BodyFieldError reports the JSON type, and `{"delay": "20000"}`
            # is a string the caller sent, however it parsed here (cubic).
            raise BodyFieldError(
                "delay", body.get("delay"),
                expected="a number between 0 and 10000")
        clear = body.get("clear", False)
        ensure_latin = body.get("ensure_latin", True)
        env = ctx.detect_desktop_env()

        # v4.81.0: native Windows path.
        if env.get("has_win32_input"):
            return await _windows_type(ctx, text, {"delay": delay, "clear": clear, "ensure_latin": ensure_latin})

        layout_switched = False
        if ensure_latin:
            try:
                res = await ctx.desktop_exec("qdbus6 org.kde.keyboard /Layouts setLayout 0 || qdbus org.kde.keyboard /Layouts setLayout 0", timeout=5)
                layout_switched = bool(res.get("ok"))
            except Exception:
                layout_switched = False
        cmd, tool, err = build_type_command(env=env, text=text, delay=delay, clear=clear)
        if err:
            body_, status = builder_refusal(err)
            return ctx.cors_json_response(body_, status=status)
        result = await ctx.desktop_exec(cmd, timeout=15)
        if not result.get("ok"):
            ctx.record_request(is_error=True, count_request=False)
            return ctx.cors_json_response({"ok": False, "error": f"Type failed ({tool}): {result.get('stderr', result.get('error', ''))}"}, status=500)
        return ctx.cors_json_response({"ok": True, "text": text, "tool": tool, "ensure_latin": ensure_latin, "layout_switched": layout_switched})

    @controlled(ctx)
    async def handle_v1_desktop_key(request: web.Request) -> web.Response:
        body = await json_object_body(request)
        guard = await _check_required_title(body)
        if guard:
            return guard
        ctx.control_record_agent_action()
        key = body.get("key")
        keys = body.get("keys")
        if not key and not keys:
            ctx.record_request(is_error=True, count_request=False)
            return ctx.cors_json_response({"ok": False, "error": "missing 'key' or 'keys' parameter"}, status=400)
        env = ctx.detect_desktop_env()

        # v4.81.0: native Windows path.
        if env.get("has_win32_input"):  # pragma: no cover
            try:
                from arena.desktop.backends import windows as _win
                # Normalise 'keys' into (key, modifiers). Accept 'Ctrl+O' or ['ctrl','o'].
                if keys:
                    if isinstance(keys, str):
                        parts = [p.strip() for p in keys.replace("-", "+").split("+") if p.strip()]
                    else:
                        parts = [str(p).strip() for p in keys if str(p).strip()]
                    if not parts:
                        return ctx.cors_json_response({"ok": False, "error": "empty 'keys' value"}, status=400)
                    main_key = parts[-1]
                    modifiers = parts[:-1]
                    key_label = "+".join(parts)
                else:
                    main_key = key
                    modifiers = []
                    key_label = key
                ok = await _win32_call(_win.key, main_key, modifiers=modifiers)
                if not ok:
                    return ctx.cors_json_response({"ok": False, "error": f"unknown key: {main_key}"}, status=400)
                return ctx.cors_json_response({"ok": True, "key": key_label, "tool": "user32", "backend": "windows"})
            except Exception as exc:
                ctx.record_request(is_error=True, count_request=False)
                return ctx.cors_json_response({"ok": False, "error": f"Windows key failed: {exc}"}, status=500)

        cmd, tool, err, key_label = build_key_command(env=env, key=key, keys=keys)
        if err:
            body_, status = builder_refusal(err)
            return ctx.cors_json_response(body_, status=status)
        result = await ctx.desktop_exec(cmd, timeout=10)
        if not result.get("ok"):
            ctx.record_request(is_error=True, count_request=False)
            return ctx.cors_json_response({"ok": False, "error": f"Key press failed ({tool}): {result.get('stderr', result.get('error', ''))}"}, status=500)
        return ctx.cors_json_response({"ok": True, "key": key_label, "tool": tool})

    @controlled(ctx)
    async def handle_v1_desktop_mouse(request: web.Request) -> web.Response:
        return await _move_mouse(ctx, request)

    return handle_v1_desktop_click, handle_v1_desktop_type, handle_v1_desktop_key, handle_v1_desktop_mouse

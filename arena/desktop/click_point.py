"""One way to click a point on the screen, for every route that clicks (#682)."""
# `desktop.click` had a native Windows branch; `desktop.click_text` and
# `desktop.text_action` with `action: "click"` did not. They found the text,
# then asked the Linux command builder for a click, and on Windows answered
# 503 "No click tool available (need ydotool or xdotool)" about a host whose
# `desktop.click` worked. The choice of how to click is made here, once, and
# the three routes ask this module.
from __future__ import annotations

import asyncio
import ctypes
import shutil
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from arena.desktop.availability import builder_refusal
from arena.desktop.input import build_click_command

if TYPE_CHECKING:
    from aiohttp import web

    from arena.handler_context import DesktopHandlerContext


@dataclass(frozen=True)
class Click:
    """A click to make: where, with which button, once or twice."""

    x: int
    y: int
    button: str = "left"
    double: bool = False
    #: Linux only: bring the window under the point forward first. On Windows
    #: the click itself does that.
    activate: bool = True


# What the backend's click is known to raise: a refusal by the system, a
# coordinate that is not a number or does not fit, and "not on this platform".
# Anything else is a defect of ours and goes to the server's error handler
# with its traceback, rather than being reported as a failed click.
_BACKEND_ERRORS = (OSError, ValueError, TypeError, ArithmeticError, RuntimeError, ctypes.ArgumentError)


async def _click_windows(click: Click) -> dict[str, Any]:
    from arena.desktop.backends import windows
    from arena.desktop.backends.windows_pointer import PointNotOnScreen

    cancelled = threading.Event()

    def press() -> None:
        with windows.click_cancel_scope(cancelled):
            windows.click(click.x, click.y, button=click.button, double=click.double)

    try:
        await asyncio.get_running_loop().run_in_executor(None, press)
    except asyncio.CancelledError:
        # Signal the worker thread immediately so it aborts before any pending button press (#722).
        cancelled.set()
        raise
    except windows.ClickCancelled as exc:
        return {"ok": False, "cancelled": True, "status": 499, "error": str(exc)}
    except PointNotOnScreen as exc:
        # The caller named a point no screen shows: its mistake, and nothing moved (#721).
        return {"ok": False, "status": 400, "error": str(exc)}
    except _BACKEND_ERRORS as exc:
        return {"ok": False, "status": 500, "error": f"Windows click failed: {exc}"}
    return {"ok": True, "tool": "user32", "backend": "windows"}


async def click_point(env: dict[str, Any], click: Click, desktop_exec: Any) -> dict[str, Any]:
    """Click through what this host has; return the tool used, or `ok: False` with `status` and the reason."""
    if env.get("has_win32_input"):
        return await _click_windows(click)
    cmd, tool, refused = build_click_command(
        env=env, x=click.x, y=click.y, button=click.button, double=click.double,
        activate=click.activate, has_kdotool=shutil.which("kdotool") is not None)
    if refused:
        body, status = builder_refusal(refused)
        return {**body, "status": status}
    result = await desktop_exec(cmd, timeout=10)
    if not result.get("ok"):
        reason = result.get("stderr", result.get("error", ""))
        return {"ok": False, "status": 500, "error": f"Click failed ({tool}): {reason}"}
    return {"ok": True, "tool": tool}


def click_failure(ctx: DesktopHandlerContext, done: dict[str, Any]) -> web.Response:
    """Answer for a click that was not made; a failure or a bad request, unlike a missing tool, is counted as an error."""
    body = {key: value for key, value in done.items() if key != "status"}
    if done["status"] in (400, 500):
        ctx.record_request(is_error=True, count_request=False)
    return ctx.cors_json_response(body, status=done["status"])

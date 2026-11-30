"""Desktop window action execution helpers."""
from __future__ import annotations

import asyncio
import os
import shlex
import shutil
from typing import Any

from arena.desktop.kwin_window_action import kwin_window_action_via_script
from arena.desktop.window_action_plans import PLANNED_ACTIONS, plan_window_action_geometry
from arena.desktop.window_catalog import find_window_by_id, list_desktop_windows

# The actions that hand `SetWindowPos` a rectangle (#622).
_SETS_A_RECTANGLE = frozenset({"move", "resize", "move_resize"})


async def perform_window_action(
    action: str,
    *,
    target_id: str,
    title_contains: str = "",
    target_title: str = "",
    x=None,
    y=None,
    width=None,
    height=None,
    target_display: str = "",
    verify: bool = True,
    verify_timeout_ms: int = 1000,
    desktop_exec,
    detect_env,
    kwin_windows_via_script,
) -> dict[str, Any]:
    action = str(action or "").strip().lower()
    before_listing = await list_desktop_windows(desktop_exec=desktop_exec, detect_env=detect_env, kwin_windows_via_script=kwin_windows_via_script)
    before = find_window_by_id(list(before_listing.get("windows") or []), target_id)
    env = detect_env()
    display_env = f'DISPLAY={os.environ.get("DISPLAY", ":0")}'
    backend = "none"
    backend_detail = None
    effective_action = action
    plan = None
    if action in PLANNED_ACTIONS:
        plan = plan_window_action_geometry(action, before=before, displays=list(before_listing.get("displays") or []), target_display=target_display)
        if not plan.get("ok"):
            return {"ok": False, "action": action, "target_id": target_id, **plan}
        effective_action = "move_resize"
        x, y, width, height = plan["x"], plan["y"], plan["width"], plan["height"]

    kwin_like_target = str(target_id).startswith("{") and str(target_id).endswith("}")
    if kwin_like_target or env.get("session_type") == "wayland":
        backend_detail = await kwin_window_action_via_script(effective_action, target_id, x=x, y=y, width=width, height=height, desktop_exec=desktop_exec)
        if backend_detail.get("ok"):
            backend = backend_detail.get("backend", "kwin_window_action")

    import sys
    if backend == "none" and sys.platform == "win32":
        try:
            import ctypes
            user32 = ctypes.windll.user32
            hwnd = int(target_id)
            if user32.IsWindow(hwnd):
                ok = False
                if effective_action == "minimize":
                    user32.ShowWindow(hwnd, 6) # SW_MINIMIZE
                    ok = bool(user32.IsIconic(hwnd))
                elif effective_action in {"restore", "unmaximize", "unfullscreen"}:
                    user32.ShowWindow(hwnd, 9) # SW_RESTORE
                    ok = not bool(user32.IsIconic(hwnd))
                elif effective_action in {"maximize", "fullscreen"}:
                    user32.ShowWindow(hwnd, 3) # SW_MAXIMIZE
                    ok = True
                elif effective_action == "close":
                    ok = bool(user32.PostMessageW(hwnd, 0x0010, 0, 0)) # WM_CLOSE
                elif effective_action in {"move", "resize", "move_resize"}:
                    import ctypes.wintypes as wt
                    rect = wt.RECT()
                    user32.GetWindowRect(hwnd, ctypes.byref(rect))
                    curr_x = rect.left
                    curr_y = rect.top
                    curr_w = rect.right - rect.left
                    curr_h = rect.bottom - rect.top

                    nx = int(curr_x if x is None else x)
                    ny = int(curr_y if y is None else y)
                    nw = int(curr_w if width is None else width)
                    nh = int(curr_h if height is None else height)

                    # SWP_NOZORDER = 0x0004, SWP_NOACTIVATE = 0x0010, SWP_SHOWWINDOW = 0x0040
                    flags = 0x0004 | 0x0010 | 0x0040
                    ok = bool(user32.SetWindowPos(hwnd, 0, nx, ny, nw, nh, flags))

                if ok or effective_action == "close":
                    backend = "windows_user32"
                    backend_detail = {"ok": True, "exit_code": 0, "stdout": "", "stderr": ""}
        except Exception as e:
            backend_detail = {"ok": False, "error": str(e)}

    if backend == "none" and shutil.which("wmctrl"):
        cmd = _wmctrl_command(effective_action, target_id, before, x=x, y=y, width=width, height=height, display_env=display_env)
        if cmd:
            result = await desktop_exec(cmd, timeout=5)
            if result.get("ok") and result.get("exit_code") == 0:
                backend = "wmctrl"
                backend_detail = result

    if backend == "none" and env.get("has_xdotool"):
        cmd = _xdotool_command(effective_action, target_id, before, x=x, y=y, width=width, height=height, display_env=display_env)
        if cmd:
            result = await desktop_exec(cmd, timeout=5)
            if result.get("ok") and result.get("exit_code") == 0:
                backend = "xdotool"
                backend_detail = result

    if backend == "none":
        return {"ok": False, "error": "window_action_failed", "message": f"No backend could execute action: {action}", "target_id": target_id, "action": action, "before": before, "status": 500}

    after = None
    verified = None
    window_rect = None
    if verify:
        await asyncio.sleep(max(0, int(verify_timeout_ms or 1000)) / 1000.0)
        after_listing = await list_desktop_windows(desktop_exec=desktop_exec, detect_env=detect_env, kwin_windows_via_script=kwin_windows_via_script)
        after = find_window_by_id(list(after_listing.get("windows") or []), target_id)
        window_rect = _rect_the_backend_set(backend, target_id, effective_action, (x, y, width, height))
        verified = _verify_action(action, before, _with_geometry(after, window_rect), x=x, y=y, width=width, height=height)
    planned = plan is not None
    return {
        "ok": bool(backend) and (verified is not False), "action": action, "effective_action": effective_action,
        "target_id": target_id, "title_contains": title_contains, "target_title": target_title, "tool": backend,
        "before": before, "after": after, "verified": verified, "window_rect": window_rect,
        "backend_detail": backend_detail,
        "planned_geometry": {"x": x, "y": y, "width": width, "height": height} if planned else None,
        "source_display": plan.get("source_display") if planned else None,
        "target_display": plan.get("target_display") if planned else None,
    }



def _rect_the_backend_set(backend: object, target_id: str, action: str, asked: tuple) -> dict[str, Any] | None:
    """The rectangle the backend was asked to set, as it is now, when a listing reports another one."""
    # `SetWindowPos` takes the outer rectangle of a window. A Windows listing
    # reports the DWM frame bounds, which leave out the invisible resize
    # border: 10 px on three sides of the window in #622. Comparing the
    # request with the listing said "not applied" about a window that was
    # exactly where it had been put.
    #
    # Only where numbers that were asked for are compared with it. Every other
    # check compares the listing before with the listing after, and one outer
    # rectangle among two visible ones reads as a window that grew or moved:
    # a maximize that did nothing, or a move with no numbers, was reported as
    # applied (review of #648).
    if backend != "windows_user32" or action not in _SETS_A_RECTANGLE:
        return None
    if all(number is None for number in asked):
        return None
    from arena.desktop.backends import _win32_windows

    try:
        return _win32_windows.outer_window_geometry(int(target_id))
    except ValueError:
        return None


def _with_geometry(window: dict[str, Any] | None, geometry: dict[str, Any] | None) -> dict[str, Any] | None:
    """`window` with `geometry` in place of its own; unchanged when there is none of either."""
    if not window or not geometry:
        return window
    return {**window, "geometry": geometry}


def _verify_action(action: str, before: dict[str, Any] | None, after: dict[str, Any] | None, *, x=None, y=None, width=None, height=None) -> bool:
    if action == "close":
        return after is None
    if not after:
        return False
    if action in PLANNED_ACTIONS:
        geometry = after.get("geometry") or {}
        checks = []
        if x is not None:
            checks.append(int(geometry.get("x", -1)) == int(x))
        if y is not None:
            checks.append(int(geometry.get("y", -1)) == int(y))
        if width is not None:
            checks.append(int(geometry.get("width", -1)) == int(width))
        if height is not None:
            checks.append(int(geometry.get("height", -1)) == int(height))
        return all(checks)
    if action == "minimize":
        return after.get("minimized") is True
    if action == "restore":
        return not after.get("minimized", False) and not after.get("full_screen", False) and not after.get("maximized", False)
    if action == "maximize":
        if after.get("maximized") is True or (after.get("maximized_horiz") and after.get("maximized_vert")):
            return True
        before_geom = (before or {}).get("geometry") or {}
        after_geom = after.get("geometry") or {}
        before_area = int(before_geom.get("width", 0)) * int(before_geom.get("height", 0))
        after_area = int(after_geom.get("width", 0)) * int(after_geom.get("height", 0))
        return after_area > before_area and (int(after_geom.get("x", 0)) <= int(before_geom.get("x", 0))) and (int(after_geom.get("y", 0)) <= int(before_geom.get("y", 0)))
    if action == "unmaximize":
        return not after.get("maximized", False) and not after.get("maximized_horiz", False) and not after.get("maximized_vert", False)
    if action == "fullscreen":
        return after.get("full_screen") is True
    if action == "unfullscreen":
        return after.get("full_screen") is False
    geometry = after.get("geometry") or {}
    checks = []
    if x is not None:
        checks.append(int(geometry.get("x", -1)) == int(x))
    if y is not None:
        checks.append(int(geometry.get("y", -1)) == int(y))
    if width is not None:
        checks.append(int(geometry.get("width", -1)) == int(width))
    if height is not None:
        checks.append(int(geometry.get("height", -1)) == int(height))
    return all(checks) if checks else after != before



def _wmctrl_command(action: str, target_id: str, before: dict[str, Any] | None, *, x=None, y=None, width=None, height=None, display_env: str) -> str | None:
    # #272: `_xdotool_command` below quotes its window id and this one did
    # not, so the two builders disagreed about whether a window id reaching
    # a shell is trusted. Window ids come from a listing rather than the
    # request body today, which is a property of the current callers, not
    # of this string -- the same reasoning that made `delay` injectable.
    target_id = shlex.quote(str(target_id))
    if action == "minimize":
        return f'{display_env} wmctrl -i -r {target_id} -b add,hidden 2>/dev/null'
    if action == "restore":
        return f'{display_env} wmctrl -i -r {target_id} -b remove,hidden,fullscreen,maximized_vert,maximized_horz 2>/dev/null'
    if action == "maximize":
        return f'{display_env} wmctrl -i -r {target_id} -b add,maximized_vert,maximized_horz 2>/dev/null'
    if action == "unmaximize":
        return f'{display_env} wmctrl -i -r {target_id} -b remove,maximized_vert,maximized_horz 2>/dev/null'
    if action == "fullscreen":
        return f'{display_env} wmctrl -i -r {target_id} -b add,fullscreen 2>/dev/null'
    if action == "unfullscreen":
        return f'{display_env} wmctrl -i -r {target_id} -b remove,fullscreen 2>/dev/null'
    if action == "close":
        return f'{display_env} wmctrl -i -c {target_id} 2>/dev/null'
    if action in {"move", "resize", "move_resize"}:
        g = (before or {}).get("geometry") or {}
        nx = int(g.get("x", 0) if x is None else x)
        ny = int(g.get("y", 0) if y is None else y)
        nw = int(g.get("width", 100) if width is None else width)
        nh = int(g.get("height", 100) if height is None else height)
        return f'{display_env} wmctrl -i -r {target_id} -e 0,{nx},{ny},{nw},{nh} 2>/dev/null'
    return None



def _xdotool_command(action: str, target_id: str, before: dict[str, Any] | None, *, x=None, y=None, width=None, height=None, display_env: str) -> str | None:
    wid = shlex.quote(str(target_id))
    if action == "minimize":
        return f'{display_env} xdotool windowminimize {wid} 2>/dev/null'
    if action == "restore":
        return f'{display_env} xdotool windowmap {wid} 2>/dev/null'
    if action == "maximize":
        return f'{display_env} xdotool windowstate --add MAXIMIZED_VERT --add MAXIMIZED_HORZ {wid} 2>/dev/null'
    if action == "unmaximize":
        return f'{display_env} xdotool windowstate --remove MAXIMIZED_VERT --remove MAXIMIZED_HORZ {wid} 2>/dev/null'
    if action == "close":
        return f'{display_env} xdotool windowclose {wid} 2>/dev/null'
    if action in {"move", "resize", "move_resize"}:
        g = (before or {}).get("geometry") or {}
        nx = int(g.get("x", 0) if x is None else x)
        ny = int(g.get("y", 0) if y is None else y)
        nw = int(g.get("width", 100) if width is None else width)
        nh = int(g.get("height", 100) if height is None else height)
        cmds = []
        if action in {"move", "move_resize"}:
            cmds.append(f'{display_env} xdotool windowmove {wid} {nx} {ny}')
        if action in {"resize", "move_resize"}:
            cmds.append(f'{display_env} xdotool windowsize {wid} {nw} {nh}')
        return " && ".join(cmds)
    return None


__all__ = ["perform_window_action"]

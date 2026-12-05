"""Interactive Input Helper: runs in the user's desktop session.

This is a standalone HTTP micro-server that accepts input commands from the
bridge (which runs in Session 0 on Windows) and executes them via SendInput
in the interactive session where real GUI windows live.

Usage:
    python helper_server.py [--port 19222] [--token SECRET]

The helper is intentionally tiny and dependency-free (stdlib + ctypes only).
It listens on 127.0.0.1 only — never exposed to the network.

Endpoints:
    GET  /health              — liveness probe
    POST /click               — {x, y, button?, double?}
    POST /move                — {x, y}
    POST /type                — {text, delay_ms?}
    POST /key                 — {name, modifiers?}
    POST /launch              — {path, args?}
    POST /send_chat_command   — {hwnd?, command, open_key?} — Minecraft/LWJGL chat
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hmac
import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

# ---------------------------------------------------------------------------
# Windows input constants
# ---------------------------------------------------------------------------
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_ABSOLUTE = 0x8000
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102

# Declared `Any`: on a non-Windows checkout this is None, which would make
# every later `user32.PostMessageW(...)` read as an attribute access on
# None. The helper only runs on Windows, and ctypes.windll has no useful
# static type regardless.
user32: Any = ctypes.windll.user32 if sys.platform == "win32" else None
if user32 is not None:  # pragma: no cover -- Windows only
    # A point by value and a handle back: the default int would cut the handle short on 64-bit (#727).
    user32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
    user32.MonitorFromPoint.restype = wt.HMONITOR


def _accepted(request: Any) -> bool:
    """Make one awareness request; a missing entry point counts as a refusal."""
    try:
        return bool(request())
    except (AttributeError, OSError):
        return False


def _shcore() -> Any:
    """Return shcore.dll, or None on a Windows older than 8.1."""
    try:
        return ctypes.WinDLL("shcore") if sys.platform == "win32" else None
    except OSError:
        return None


def dpi_awareness(user: Any) -> int | None:
    """Return what Windows reports: 2 per monitor, 1 system, 0 unaware, None if it cannot say."""
    try:
        context = user.GetThreadDpiAwarenessContext
        context.restype = ctypes.c_void_p  # a handle; the default int would cut it short on 64-bit
        return int(user.GetAwarenessFromDpiAwarenessContext(ctypes.c_void_p(context())))
    except (AttributeError, OSError):
        return None


# The bridge's Windows backend makes the same request (#513); the helper is a
# separate process and has to make its own. Unaware, it would place a click at
# 1.5 times the requested distance on a 150 % display. A refusal means the
# awareness was already set, so the next, older call is tried.
def declare_dpi_awareness(user: Any, shcore: Any) -> int | None:
    """Take click coordinates in physical pixels, as the bridge reports them."""
    # Newest first; any() stops at the first request Windows accepts.
    any(_accepted(request) for request in (
        lambda: user.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)),  # per monitor v2, Windows 10 1703+
        lambda: shcore.SetProcessDpiAwareness(2) == 0,  # per monitor, Windows 8.1+
        lambda: user.SetProcessDPIAware() != 0,  # one scale for all displays
    ))
    return dpi_awareness(user)


VK_MAP = {
    "return": 0x0D, "enter": 0x0D, "escape": 0x1B, "esc": 0x1B,
    "tab": 0x09, "space": 0x20, "backspace": 0x08, "delete": 0x2E,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74,
    "f6": 0x75, "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79,
    "f11": 0x7A, "f12": 0x7B,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "insert": 0x2D, "capslock": 0x14, "numlock": 0x90,
    "a": 0x41, "b": 0x42, "c": 0x43, "d": 0x44, "e": 0x45,
    "f": 0x46, "g": 0x47, "h": 0x48, "i": 0x49, "j": 0x4A,
    "k": 0x4B, "l": 0x4C, "m": 0x4D, "n": 0x4E, "o": 0x4F,
    "p": 0x50, "q": 0x51, "r": 0x52, "s": 0x53, "t": 0x54,
    "u": 0x55, "v": 0x56, "w": 0x57, "x": 0x58, "y": 0x59, "z": 0x5A,
    "0": 0x30, "1": 0x31, "2": 0x32, "3": 0x33, "4": 0x34,
    "5": 0x35, "6": 0x36, "7": 0x37, "8": 0x38, "9": 0x39,
    "/": 0xBF, "oem_2": 0xBF,
}


# ---------------------------------------------------------------------------
# ctypes structures for SendInput
# ---------------------------------------------------------------------------
def _secrets_equal(presented: object, expected: object) -> bool:
    """Constant-time compare that a hostile header cannot crash.

    Duplicated from `arena.auth.compare` on purpose: this file is a
    standalone script (`python helper_server.py`), started outside the
    package with no guarantee that `arena` is importable, so it must not
    grow a package dependency. Keep the two in sync.

    `hmac.compare_digest` rejects non-ASCII `str` with a TypeError, and
    `Authorization` is attacker-controlled -- on the bridge the same
    pattern turned anonymous requests into HTTP 500. Comparing UTF-8
    bytes is total and still timing-safe.
    """
    def _b(value: object) -> "bytes | None":
        if isinstance(value, bytes):
            return value
        if isinstance(value, str):
            return value.encode("utf-8", "surrogatepass")
        return None

    left, right = _b(presented), _b(expected)
    if left is None or right is None:
        return False
    return hmac.compare_digest(left, right)


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUTunion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("ii", _INPUTunion)]


def _send_input(*inputs):
    """Send the events; returns how many of them the system took."""
    n = len(inputs)
    arr = (INPUT * n)(*inputs)
    return user32.SendInput(n, arr, ctypes.sizeof(INPUT))


# ---------------------------------------------------------------------------
# Input actions
# ---------------------------------------------------------------------------

# `SetCursorPos` answers yes to a point it does not allow and puts the pointer
# on the nearest one it does: a point outside the screen becomes a point on its
# edge, a point outside the rectangle a program clipped the pointer to becomes
# a point inside it (measured for #721). `do_click` pressed there and answered
# ok with the point asked for (#727). The pointer is read back, the way
# arena/desktop/backends/windows_pointer.py does it for the bridge; this script
# runs on its own and cannot import that module.
#: How many times a look that differs is repeated, and how far apart, before the pointer counts as elsewhere: 50 ms.
SETTLE_LOOKS = 10
SETTLE_PAUSE_S = 0.005
#: `MonitorFromPoint`: answer nothing, rather than the nearest screen, for a point that is on none.
MONITOR_DEFAULTTONULL = 0
_BUTTON_FLAGS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


def _elsewhere(x: int, y: int) -> str | None:
    """Why the pointer is not on (x, y) at this look, or None when it is."""
    here = wt.POINT()
    if not user32.GetCursorPos(ctypes.byref(here)):
        return "the pointer position is not available to this process"
    if (here.x, here.y) != (x, y):
        return f"the pointer is at ({here.x}, {here.y}), not at ({x}, {y})"
    return None


def _pointer_now() -> str:
    """Where the pointer is, in words, for an answer that has to say where it stayed."""
    here = wt.POINT()
    if not user32.GetCursorPos(ctypes.byref(here)):
        return "the pointer position is not available to this process"
    return f"the pointer is at ({here.x}, {here.y})"


def _put_pointer(x: int, y: int) -> str | None:
    """Move the pointer to (x, y); why it is not there, or None when it is."""
    point = wt.POINT(x, y)
    # A number too large for the system's point is cut to its low bits by ctypes: that would be another point.
    if (point.x, point.y) != (x, y) or not user32.MonitorFromPoint(point, MONITOR_DEFAULTTONULL):
        return f"the point ({x}, {y}) is on no screen; the pointer was not moved"
    if not user32.SetCursorPos(x, y):
        # Both points: the one that was asked for and the one the pointer stayed on.
        return f"the system refused to move the pointer to ({x}, {y}); {_pointer_now()}"
    # The first look can be early: the pointer was still read at the point before for up to one frame.
    for _ in range(SETTLE_LOOKS):
        if _elsewhere(x, y) is None:
            return None
        time.sleep(SETTLE_PAUSE_S)
    return _elsewhere(x, y)


def _click_once(inp_down: Any, inp_up: Any) -> str | None:
    """Send one press and its release; what went wrong, or None when the system took both."""
    taken = _send_input(inp_down, inp_up)
    if taken == 0:
        # `SendInput` says how many events it took: none is a refusal, and ok would claim a click that was not made.
        return "the system took none of the click events: no button went down"
    if taken == 1 and _send_input(inp_up) != 1:
        return "the system took the press and not its release: the button may still be down"
    return None


def do_click(x: int, y: int, button: str = "left", double: bool = False) -> dict:
    """Click on (x, y); nothing is pressed unless the pointer is there (#727)."""
    asked = {"action": "click", "x": x, "y": y, "button": button, "double": double}
    # A name that is none of the three is refused before anything moves, not turned into a left click: the answer
    # would say "rightt" for a left click. A list or an object is no name either (it used to be a 500).
    pair = _BUTTON_FLAGS.get(button) if isinstance(button, str) else None
    if pair is None:
        return {"ok": False, **asked, "error": f"unsupported button: {button!r}; the pointer was not moved, nothing was pressed"}
    refused = _put_pointer(x, y)
    if not refused:
        time.sleep(0.03)  # the pause before the press, as before; the pointer can leave during it
        refused = _elsewhere(x, y)
    if refused:
        return {"ok": False, **asked, "error": f"{refused}; nothing was pressed"}
    down_flag, up_flag = pair
    inp_down = INPUT(type=INPUT_MOUSE)
    inp_down.ii.mi.dwFlags = down_flag
    inp_up = INPUT(type=INPUT_MOUSE)
    inp_up.ii.mi.dwFlags = up_flag
    failed = _click_once(inp_down, inp_up)
    if failed:
        return {"ok": False, **asked, "error": failed}

    if double:
        time.sleep(0.05)
        moved = _elsewhere(x, y)
        if moved:
            return {"ok": False, **asked, "clicks": 1, "error": f"{moved}; one click was made, the second was not"}
        failed = _click_once(inp_down, inp_up)
        if failed:
            return {"ok": False, **asked, "clicks": 1, "error": f"{failed}, on the second click; the first was made"}

    return {"ok": True, **asked}


def do_move(x: int, y: int) -> dict:
    """Move the pointer to (x, y); the answer is ok only when it is there (#727)."""
    refused = _put_pointer(x, y)
    if refused:
        return {"ok": False, "action": "move", "x": x, "y": y, "error": refused}
    return {"ok": True, "action": "move", "x": x, "y": y}


def _unicode_key(unit: int, flags: int) -> INPUT:
    """One key event that carries a UTF-16 code unit."""
    event = INPUT(type=INPUT_KEYBOARD)
    event.ii.ki.wScan = unit
    event.ii.ki.dwFlags = KEYEVENTF_UNICODE | flags
    return event


def _half_pair(text: str) -> str | None:
    """Why the text cannot be typed: half of a surrogate pair standing alone, or None."""
    # In a Python string a pair is one character above U+FFFF, so a character
    # in the surrogate range is always a half without its other half.
    for index, ch in enumerate(text):
        if 0xD800 <= ord(ch) <= 0xDFFF:
            return (f"'text' has half of a surrogate pair at index {index} (U+{ord(ch):04X}); "
                    "it is not a character, nothing was typed")
    return None


def _one_break_per_line_end(text: str) -> tuple[str, dict]:
    """The text with each CRLF as one LF, and what the answer says about it (#712)."""
    # An edit control takes CR and LF as an Enter each, so CRLF typed as it is
    # gives two line breaks. The caller is told how many pairs went as one key.
    pairs = text.count("\r\n")
    return text.replace("\r\n", "\n"), ({"crlf_collapsed": pairs} if pairs else {})


def _crlf_sent(text: str, sent: int) -> dict:
    """What a stopped answer says: the CRLF pairs among the first `sent` characters sent, a pair being one (#712)."""
    pairs, at = 0, 0
    for _ in range(sent):
        pair = text.startswith("\r\n", at)
        pairs += pair
        at += 2 if pair else 1
    return {"crlf_collapsed": pairs} if pairs else {}


def do_type(text: str, delay_ms: int = 5) -> dict:
    """Type the text; a character above U+FFFF goes as its surrogate pair (#681)."""
    # Asked about the whole text before the first key: the bridge's own route
    # refuses such text in the same words (windows_typing.code_units), and a
    # caller of this helper must not get "ok" for half a character (cubic).
    refused = _half_pair(text)
    if refused:
        return {"ok": False, "action": "type", "typed": 0, "length": len(text), "error": refused}
    normalized, told = _one_break_per_line_end(text)
    for index, ch in enumerate(normalized):
        raw = ch.encode("utf-16-le")
        units = [int.from_bytes(raw[at:at + 2], "little") for at in range(0, len(raw), 2)]
        events = [_unicode_key(unit, flags) for unit in units for flags in (0, KEYEVENTF_KEYUP)]
        taken = _send_input(*events)
        if taken != len(events):
            return {"ok": False, "action": "type", "typed": index, "length": len(normalized), **_crlf_sent(text, index),
                    "error": f"SendInput took {taken} of {len(events)} events at character {index + 1} of {len(normalized)}"}
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)
    return {"ok": True, "action": "type", "length": len(normalized), **told}


def do_key(name: str, modifiers: list[str] | None = None) -> dict:
    name_l = name.lower().strip()
    vk = VK_MAP.get(name_l)
    if vk is None and len(name_l) == 1:
        vks = user32.VkKeyScanW(ctypes.c_wchar(name_l))
        if vks != -1:
            vk = vks & 0xFF
    if vk is None:
        return {"ok": False, "error": f"unknown key: {name}"}

    mods = [VK_MAP[m.lower()] for m in (modifiers or []) if m.lower() in VK_MAP]

    # Press modifiers
    for mc in mods:
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.ii.ki.wVk = mc
        _send_input(inp)

    # Press key
    inp_down = INPUT(type=INPUT_KEYBOARD)
    inp_down.ii.ki.wVk = vk
    _send_input(inp_down)
    time.sleep(0.03)

    inp_up = INPUT(type=INPUT_KEYBOARD)
    inp_up.ii.ki.wVk = vk
    inp_up.ii.ki.dwFlags = KEYEVENTF_KEYUP
    _send_input(inp_up)

    # Release modifiers
    for mc in reversed(mods):
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.ii.ki.wVk = mc
        inp.ii.ki.dwFlags = KEYEVENTF_KEYUP
        _send_input(inp)

    return {"ok": True, "action": "key", "name": name, "modifiers": modifiers or []}


def do_launch(path: str, args: list[str] | None = None) -> dict:
    try:
        cmd = [path] + (args or [])
        proc = subprocess.Popen(cmd, creationflags=0x00000010)  # CREATE_NEW_CONSOLE
        return {"ok": True, "action": "launch", "path": path, "pid": proc.pid}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def do_send_chat_command(command: str, hwnd: int | None = None, open_key: str = "/") -> dict:
    """Send a command to a Minecraft/LWJGL window via the chat.

    1. Focus the window
    2. Press open_key (default /) to open command chat
    3. Type the command text via WM_CHAR
    4. Press Enter via WM_CHAR(13)
    """
    if hwnd is None:
        # Auto-find Minecraft window
        def find_mc():
            result = []
            def cb(h, _):
                if user32.IsWindowVisible(h):
                    buf = ctypes.create_unicode_buffer(256)
                    user32.GetWindowTextW(h, buf, 256)
                    if "Minecraft" in buf.value:
                        result.append(h)
                return True
            win_func = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
            WNDENUMPROC = win_func(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            user32.EnumWindows(WNDENUMPROC(cb), 0)
            return result[0] if result else None
        hwnd = find_mc()

    if not hwnd:
        return {"ok": False, "error": "Minecraft window not found"}

    # Focus window
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.2)

    # Press / key via SendInput to open command chat
    vk = VK_MAP.get(open_key, VK_MAP.get("/", 0xBF))
    inp_down = INPUT(type=INPUT_KEYBOARD)
    inp_down.ii.ki.wVk = vk
    inp_up = INPUT(type=INPUT_KEYBOARD)
    inp_up.ii.ki.wVk = vk
    inp_up.ii.ki.dwFlags = KEYEVENTF_KEYUP
    _send_input(inp_down, inp_up)
    time.sleep(0.4)

    # Type command text via SendInput UNICODE
    for ch in command:
        code = ord(ch)
        d = INPUT(type=INPUT_KEYBOARD)
        d.ii.ki.wScan = code
        d.ii.ki.dwFlags = KEYEVENTF_UNICODE
        u = INPUT(type=INPUT_KEYBOARD)
        u.ii.ki.wScan = code
        u.ii.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP
        _send_input(d, u)
        time.sleep(0.02)

    time.sleep(0.2)

    # Press Enter via SendInput
    enter_down = INPUT(type=INPUT_KEYBOARD)
    enter_down.ii.ki.wVk = 0x0D
    enter_up = INPUT(type=INPUT_KEYBOARD)
    enter_up.ii.ki.wVk = 0x0D
    enter_up.ii.ki.dwFlags = KEYEVENTF_KEYUP
    _send_input(enter_down, enter_up)

    return {"ok": True, "action": "send_chat_command", "command": command, "hwnd": hwnd}


# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------

_TOKEN = ""


class InputHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Suppress default logging
        pass

    def _check_auth(self) -> bool:
        # v4.164.0 (bug #54): this used to be `if not _TOKEN: return True`,
        # so a helper started without a token served every endpoint to
        # anything that could reach the port -- including POST /launch,
        # which runs an arbitrary executable in the user's interactive
        # desktop session. Verified by execution: with _TOKEN empty,
        # `POST /launch {"path": "/bin/true"}` reached subprocess.Popen
        # and only failed because CREATE_NEW_CONSOLE is Windows-only.
        #
        # "127.0.0.1 only" is not authentication. Any local process --
        # a browser tab running hostile JS against localhost, another
        # user on a shared box, anything -- can reach a loopback port.
        # The helper is precisely a remote-control surface for the
        # desktop, so an unauthenticated one is a local privilege
        # escalation waiting to happen.
        #
        # main() now refuses to start without a token, and this stays as
        # the second layer: if _TOKEN is somehow empty at request time,
        # refuse rather than wave the request through.
        if not _TOKEN:
            self.send_response(503)
            self.end_headers()
            self.wfile.write(
                b'{"ok":false,"error":"helper started without a token; '
                b'refusing all requests"}')
            return False
        auth = self.headers.get("Authorization", "")
        # Constant-time: a plain `==` leaks the shared secret one byte at
        # a time to anyone who can measure response latency, and this
        # token guards keystroke injection into the live desktop.
        if _secrets_equal(auth, f"Bearer {_TOKEN}"):
            return True
        self.send_response(401)
        self.end_headers()
        self.wfile.write(b'{"ok":false,"error":"unauthorized"}')
        return False

    def _json_response(self, data: dict, status: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        # Runs as a standalone script (python arena/input_helper/helper_server.py),
        # so `arena` is not importable here -- narrow the shape inline.
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        return data if isinstance(data, dict) else {}

    def do_GET(self):
        if not self._check_auth():
            return
        if self.path == "/health":
            self._json_response({
                "ok": True,
                "service": "arena-input-helper",
                "session": os.environ.get("SESSIONNAME", "unknown"),
                "pid": os.getpid(),
                # Absent from a helper older than #513, which takes
                # coordinates in logical pixels.
                "dpi_awareness": dpi_awareness(user32),
            })
            return
        self._json_response({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        if not self._check_auth():
            return
        try:
            body = self._read_json()
        except Exception:
            self._json_response({"ok": False, "error": "invalid JSON"}, 400)
            return

        path = self.path.rstrip("/")
        try:
            if path == "/click":
                result = do_click(
                    int(body["x"]), int(body["y"]),
                    button=body.get("button", "left"),
                    double=body.get("double", False),
                )
            elif path == "/move":
                result = do_move(int(body["x"]), int(body["y"]))
            elif path == "/type":
                result = do_type(
                    str(body.get("text", "")),
                    delay_ms=int(body.get("delay_ms", 5)),
                )
            elif path == "/key":
                result = do_key(
                    str(body.get("name", "")),
                    modifiers=body.get("modifiers"),
                )
            elif path == "/launch":
                result = do_launch(
                    str(body.get("path", "")),
                    args=body.get("args"),
                )
            elif path == "/send_chat_command":
                result = do_send_chat_command(
                    command=str(body.get("command", "")),
                    hwnd=body.get("hwnd"),
                    open_key=body.get("open_key", "/"),
                )
            else:
                self._json_response({"ok": False, "error": f"unknown endpoint: {path}"}, 404)
                return
            self._json_response(result)
        except Exception as e:
            self._json_response({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Arena Interactive Input Helper")
    parser.add_argument("--port", type=int, default=19222)
    parser.add_argument("--token", type=str, default="")
    args = parser.parse_args()

    global _TOKEN
    _TOKEN = args.token or os.environ.get("ARENA_INPUT_HELPER_TOKEN", "")

    # Fail closed at startup (bug #54). An unauthenticated helper hands
    # keyboard, mouse and process launch to any local caller, so refusing
    # to start is the only honest default -- printing
    # "Token: (none — unauthenticated)" and serving anyway was not a
    # warning, it was a footnote on an open door.
    if not _TOKEN:
        print("ERROR: no token. The helper injects keystrokes and launches "
              "processes in your desktop session; it will not run "
              "unauthenticated.", file=sys.stderr)
        print("  Pass --token SECRET, or set ARENA_INPUT_HELPER_TOKEN.",
              file=sys.stderr)
        print("  Generate one with: python -c \"import secrets; "
              "print(secrets.token_urlsafe(32))\"", file=sys.stderr)
        return 2

    if sys.platform == "win32":
        declare_dpi_awareness(user32, _shcore())

    server = HTTPServer(("127.0.0.1", args.port), InputHandler)
    print(f"Arena Input Helper listening on http://127.0.0.1:{args.port}")
    print(f"Session: {os.environ.get('SESSIONNAME', 'unknown')}, PID: {os.getpid()}")
    print(f"Token: {'*' * 8}...{_TOKEN[-4:]}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.shutdown()


if __name__ == "__main__":
    # Propagate the exit code: `main()` returns 2 when it refuses to
    # start without a token, and a supervisor that reads only the exit
    # status would otherwise treat that refusal as a clean shutdown.
    raise SystemExit(main())

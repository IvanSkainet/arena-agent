"""Standalone MCP tool dispatcher."""
from __future__ import annotations

from pathlib import Path as _Path

from arena.browser.navigation_policy import NavigationRejected, check_navigation
from arena.clipped_output import clipped
from arena.exec.request_shape import unusable_shell_command
from arena.files.sandbox import SENSITIVE_FILE_BASENAMES as _BLOCKED_BASENAMES, _sensitivity_error
from arena.home import agent_home
from arena.mcp.exec_answer import exec_answer
from arena.mcp.fs_write import store, wanted_bytes
from arena.mcp.standalone_common import (
    BIN,
    json,
    os,
    run_local,
    run_sd,
    shutil,
    sys,
    text_content,
    time,
)
from arena.mcp.tool_exec import bind_encoding, on_windows, run_exec_command, validated_encoding
from arena.mcp.tool_registry import MCP_TOOLS
from arena.util import under_root as _under_root

# The three imports above that are NOT the star import are deliberate: the path
# jail must not depend on names a `import *` might silently stop providing.


class PathJailError(Exception):
    """Raised when a tool argument points outside the user's home."""


def _jail(raw: str) -> str:
    """Resolve a caller-supplied path, refusing anything outside $HOME or the selected state home.

    This dispatcher backs the standalone HTTP/WebSocket MCP servers, which do
    not go through ``arena/mcp/tool_fs.py`` and therefore never inherited its
    jail. Until v4.155.0 fs.read/fs.write/fs.list here accepted absolute paths
    and ``../`` traversal outright -- reading /etc/hostname was a one-liner.
    CodeQL only surfaced it (py/path-injection) once E701 splitting put the
    open() on its own line, which is a fair reminder that a scanner's silence
    is not evidence.

    Mirrors the main dispatcher's rules: sensitive basenames are refused
    outright, and the resolved path must sit under the real home directory
    (resolve() first, so symlinks and ``..`` cannot escape).
    """
    if not raw:
        raise PathJailError("missing 'path' argument")
    expanded = os.path.expanduser(raw)
    if _Path(expanded).name in _BLOCKED_BASENAMES:
        raise PathJailError(f"accessing {_Path(expanded).name} is not allowed")
    resolved = _Path(expanded).resolve()
    _allowed_root(resolved)
    error = _sensitivity_error(_Path(expanded), _Path(resolved.anchor), action="accessing")
    if error is not None:
        raise PathJailError(error[0])
    return str(resolved)


def _allowed_root(resolved: _Path) -> _Path:
    for home in (_Path.home().resolve(), agent_home().resolve()):
        if not _under_root(resolved, home):
            continue
        try:
            resolved.relative_to(home)
        except ValueError:
            continue
        return home
    raise PathJailError("path outside home directory")

# v4.75.0: bare-name warnings removed. The v4.69.0
# deprecation window has expired; the bare names
# (ping / echo / exec / snapshot) are no longer
# accepted by the dispatcher. Clients that still
# send them will get a clean no-match (the dispatcher
# returns None and the bridge reports no-such-tool).


# v4.78.0: mem.set / mem.get removed. The v4.71.0
# deprecation window has expired; the bare forms are
# no longer accepted by the dispatcher. Clients that
# still send them will get a clean no-match (the
# dispatcher returns None and the bridge reports
# no-such-tool).


def _tool_exec_ping(args: dict) -> dict:
    return text_content("pong")


def _tool_exec_echo(args: dict) -> dict:
    return text_content(str(args.get("text", "")))


#: `cmd.exe /c` runs the first line and drops the rest without a word (#223), and this server has no script route.
_ONE_LINE = "cmd.exe would run the first line only, and this server has no script tool: send one command line per call"


def _unusable_cmd(cmd: object, windows: bool) -> str | None:
    """Why `cmd` is not a command line this server can run, or None."""
    if cmd and not isinstance(cmd, str):
        # A number or a list was an error before the shell was reached, and stays one: as text it would be run.
        return f"'cmd' must be a string, not {type(cmd).__name__}"
    # `bash` runs every line, so a newline is refused only where the rest would be dropped.
    return unusable_shell_command(cmd, when_empty="missing 'cmd' argument", newline=_ONE_LINE if windows else None)


def _tool_exec_exec(args: dict) -> dict:
    """Run a command line: through `cmd /d /s /c` on Windows, as the bridge's `exec.exec` does (#737), `bash -lc` elsewhere."""
    # It was `bash -lc` on every system. On Windows that is another shell where there is one, and no shell where not.
    cmd = args.get("cmd", "")
    windows = on_windows()
    unusable = _unusable_cmd(cmd, windows)
    # The catalogue is shared with the bridge and offers `encoding`: refused or honoured here too (#676).
    encoding, refused = validated_encoding(args.get("encoding"))
    error = f"ERROR: {unusable}" if unusable else refused
    if error:
        return {"isError": True, "content": [{"type": "text", "text": error}]}
    timeout = args.get("timeout", 60)
    if windows:
        return run_exec_command(cmd, timeout, run_sd, encoding)
    # As it was sent, not trimmed: a space at the end can be an escaped one.
    return text_content(exec_answer(bind_encoding(run_sd, encoding), ["bash", "-lc", cmd], timeout))


def _tool_fs_read(args: dict) -> dict:
    p = _jail(args["path"])
    with open(p, "rb") as f:
        data = f.read(args.get("max_bytes", 200000))
    return text_content(data.decode("utf-8", "replace"))


def _tool_fs_write(args: dict) -> dict:
    p = _jail(args["path"])
    # A refusal (WriteRefused) is answered by the boundary in call_tool, like PathJailError.
    return store(p, wanted_bytes("fs.write", args))


def _tool_fs_list(args: dict) -> dict:
    p = _jail(args["path"])
    return text_content(json.dumps(sorted(os.listdir(p))))


def _tool_browser_search(args: dict) -> dict:
    _rc, out, err = run_local([sys.executable, os.path.join(BIN, "py_browser.py"),
                                "search", args["query"], "--n", str(args.get("n", 5))],
                                timeout=30, utf8_child=True)
    return text_content(out or err)


def _tool_browser_read(args: dict) -> dict:
    _rc, out, err = run_local([sys.executable, os.path.join(BIN, "py_browser.py"),
                                "read", args["url"]], timeout=30, utf8_child=True)
    return text_content(out or err)


def _tool_browser_shot(args: dict) -> dict:
    try:
        shot_url = check_navigation(args.get("url"))
    except NavigationRejected as exc:
        return text_content(json.dumps({"ok": False, "error": str(exc)}))
    import platform
    import tempfile
    shots = str(agent_home() / "reports" / "shots")
    os.makedirs(shots, exist_ok=True)
    png = os.path.join(shots, f"mcp-{int(time.time())}.png")
    ud = os.path.join(tempfile.gettempdir(), f"cr-mcp-{os.getpid()}")
    chrome_candidates = [
            "chromium", "chrome", "google-chrome", "google-chrome-stable",
            "librewolf", "brave", "brave-browser", "firefox", "vivaldi", "yandex-browser", "opera", "tor-browser", "arc", "comet",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.join(os.path.expanduser("~"), "AppData", "Local", "Google", "Chrome", "Application", "chrome.exe"),
            r"C:\Program Files\LibreWolf\librewolf.exe",
            r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
            r"C:\Program Files\Mozilla Firefox\firefox.exe",
            r"C:\Program Files\Vivaldi\Application\vivaldi.exe",
            os.path.join(os.path.expanduser("~"), "AppData", "Local", "Yandex", "YandexBrowser", "Application", "browser.exe"),
            r"C:\Program Files\Yandex\YandexBrowser\Application\browser.exe",
            r"C:\Program Files\Opera\launcher.exe",
            os.path.join(os.path.expanduser("~"), "AppData", "Local", "Programs", "Opera", "launcher.exe"),
            r"C:\Program Files\Tor Browser\Browser\firefox.exe",
            os.path.join(os.path.expanduser("~"), "AppData", "Local", "Arc", "Arc.exe"),
            r"C:\Program Files\Comet\comet.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            "msedge.exe"
        ]
    if platform.system() == "Windows":
        chrome_candidates = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            "msedge.exe",
            "chrome.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files\Chromium\Application\chrome.exe",
            r"C:\Program Files\LibreWolf\librewolf.exe",
        ]
    chrome_exe = next((shutil.which(c) or (c if os.path.exists(c) else None) for c in chrome_candidates if shutil.which(c) or os.path.exists(c)), None) or "chrome.exe"
    rc, _out, _err = run_sd([chrome_exe, "--headless=new", "--no-sandbox", "--disable-gpu",
                            f"--user-data-dir={ud}", "--window-size=1366,768",
                            f"--screenshot={png}", shot_url], timeout=45)
    return text_content(json.dumps({"ok": rc == 0, "screenshot": png, "url": shot_url}))


def _tool_sys_status(args: dict) -> dict:
    _rc, out, err = run_local([os.path.join(BIN, "agentctl"), "sys", "status"], timeout=30)
    return text_content(out or err)


def _tool_skill_list(args: dict) -> dict:
    _rc, out, err = run_local([os.path.join(BIN, "agentctl"), "skill", "list"], timeout=15)
    return text_content(out or err)


def _tool_skill_run(args: dict) -> dict:
    sk = args.get("name", "")
    extra = args.get("args") or []
    rc, out, err = run_local([os.path.join(BIN, "agentctl"), "skill", "run", sk] + list(extra), timeout=300)
    return text_content(json.dumps({"exit": rc, **clipped("stdout", out, 15000), **clipped("stderr", err, 3000)}, ensure_ascii=False))


def _tool_hooks_list(args: dict) -> dict:
    _rc, out, err = run_local([sys.executable, os.path.join(BIN, "hooks_runner.py"), "list"], timeout=10)
    return text_content(out or err)


def _tool_exec_snapshot(args: dict) -> dict:
    _rc, out, err = run_local([os.path.join(BIN, "agentctl"), "skill", "run", "system/sys-snapshot"], timeout=60)
    return text_content(out or err)


def _tool_subagent_spawn(args: dict) -> dict:
    cmd_args = [sys.executable, os.path.join(BIN, "subagent.py"), "spawn", args.get("cmd", "")]
    if args.get("name"):
        cmd_args += ["--name", args["name"]]
    if args.get("wait", True):
        cmd_args += ["--wait"]
    cmd_args += ["--timeout", str(args.get("timeout", 300))]
    _rc, out, err = run_local(cmd_args, timeout=args.get("timeout", 300) + 30)
    return text_content(out or err)


def _tool_subagent_list(args: dict) -> dict:
    _rc, out, err = run_local([sys.executable, os.path.join(BIN, "subagent.py"), "list"], timeout=10)
    return text_content(out or err)


def _tool_memory_recall(args: dict) -> dict:
    cmd_args = [sys.executable, os.path.join(BIN, "memory_recall.py"), "recall", args.get("query", ""),
                "--top", str(args.get("top", 5))]
    _rc, out, err = run_local(cmd_args, timeout=15)
    return text_content(out or err)


def _tool_memory_digest(args: dict) -> dict:
    _rc, out, err = run_local([sys.executable, os.path.join(BIN, "memory_recall.py"), "digest"], timeout=15)
    return text_content(out or err)


_TOOL_HANDLERS = {
    "exec.ping": _tool_exec_ping,
    "exec.echo": _tool_exec_echo,
    "exec.exec": _tool_exec_exec,
    "fs.read": _tool_fs_read,
    "fs.write": _tool_fs_write,
    "fs.list": _tool_fs_list,
    "browser.search": _tool_browser_search,
    "browser.read": _tool_browser_read,
    "browser.shot": _tool_browser_shot,
    "sys.status": _tool_sys_status,
    "skill.list": _tool_skill_list,
    "skill.run": _tool_skill_run,
    "hooks.list": _tool_hooks_list,
    "exec.snapshot": _tool_exec_snapshot,
    "subagent.spawn": _tool_subagent_spawn,
    "subagent.list": _tool_subagent_list,
    "memory.recall": _tool_memory_recall,
    "memory.digest": _tool_memory_digest,
}
# What `tools/list` and `/health` of this server tell a client (#750): the
# entries of the bridge's catalogue this server has a handler for, in the order
# of the catalogue. A tool listed without a handler is answered "Unknown tool".
TOOLS = [tool for tool in MCP_TOOLS if tool["name"] in _TOOL_HANDLERS]


def call_tool(name: object, args: dict) -> dict:
    """Dispatch namespaced tools with one shared MCP error boundary."""
    try:
        handler = _TOOL_HANDLERS.get(name) if isinstance(name, str) else None
        if handler is not None:
            return handler(args)
    except Exception as e:
        return {"isError": True, "content": [{"type": "text", "text": f"ERROR: {type(e).__name__}: {e}"}]}
    return {"isError": True, "content": [{"type": "text", "text": f"Unknown tool: {name}"}]}

"""The MCP SDK is an extra: the bridge loads it on the first MCP request and says why when it cannot (#790)."""
from __future__ import annotations

import ast
import asyncio
import json
import os
import subprocess  # nosec B404 -- `sh` with the command under test and stand-in scripts, never input from outside
import sys
import types
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from arena import termux_requirements
from arena.handler_context import McpHandlerContext
from arena.mcp import sdk_gate
from arena.mcp.handlers import make_mcp_handlers

try:  # 3.11+ ships it; pre-3.11 interpreters install tomli instead
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - only before Python 3.11
    import tomli as tomllib

REPO = Path(__file__).resolve().parents[1]
QUOTE = '"' if os.name == "nt" else "'"  # cmd.exe knows double quotes only; a POSIX shell expands `$` inside them.
ENDPOINTS = [("POST", "/mcp", "mcp_post"), ("DELETE", "/mcp", "mcp_delete"), ("GET", "/sse", "sse"), ("POST", "/messages", "sse_messages")]


def _ctx() -> McpHandlerContext:
    return McpHandlerContext(
        require_auth=lambda request: None, record_request=mock.Mock(),
        cors_json_response=lambda body, status=200: web.json_response(body, status=status),
        handle_rpc=lambda message: None, log_error=mock.Mock(), executor=None,
    )


def _answers(ctx: McpHandlerContext, calls: list[tuple[str, str, str]]) -> list[web.StreamResponse]:
    async def main() -> list[web.StreamResponse]:
        handlers = make_mcp_handlers(ctx)
        return [await getattr(handlers, name)(make_mocked_request(method, path)) for method, path, name in calls]

    return asyncio.run(main())


def _body(response: Any) -> dict[str, Any]:
    return json.loads(response.body)


@pytest.fixture(name="no_sdk")
def _no_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_gate, "SDK_MODULE", "arena.mcp.there_is_no_such_module")
    monkeypatch.setattr(sdk_gate, "installed_sdk_version", lambda: None)


@pytest.fixture(name="other_sdk")
def _other_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    # A module that imports and has no `SdkMcp` stands for an SDK release whose API is different.
    monkeypatch.setattr(sdk_gate, "SDK_MODULE", "json")
    monkeypatch.setattr(sdk_gate, "installed_sdk_version", lambda: "1.28.1")


class _FakeSdk:
    built = 0

    def __init__(self, ctx: McpHandlerContext) -> None:
        """Count how many times the gate builds the server."""
        type(self).built += 1

    async def streamable(self, request: web.Request) -> web.Response:
        return web.Response(text="streamable")

    async def streamable_delete(self, request: web.Request) -> web.Response:
        return web.Response(text="streamable_delete")

    async def sse_stream(self, request: web.Request) -> web.Response:
        return web.Response(text="sse_stream")

    async def sse_message(self, request: web.Request) -> web.Response:
        return web.Response(text="sse_message")


@pytest.fixture(name="fake_sdk")
def _fake_sdk(monkeypatch: pytest.MonkeyPatch) -> type[_FakeSdk]:
    monkeypatch.setattr(_FakeSdk, "built", 0)
    monkeypatch.setitem(sys.modules, "arena_fake_sdk_790", types.SimpleNamespace(SdkMcp=_FakeSdk))
    monkeypatch.setattr(sdk_gate, "SDK_MODULE", "arena_fake_sdk_790")
    return _FakeSdk


@pytest.mark.parametrize("call", ENDPOINTS)
def test_without_the_sdk_every_mcp_endpoint_answers_503(no_sdk: None, call: tuple[str, str, str]) -> None:
    """Each of the four routes refuses; none of them raises into a 500."""
    assert _answers(_ctx(), [call])[0].status == 503


def test_the_refusal_is_a_json_rpc_error_that_says_the_sdk_is_not_installed(no_sdk: None) -> None:
    """The message states what happened and what the bridge needs."""
    error = _body(_answers(_ctx(), ENDPOINTS[:1])[0])["error"]
    assert error["code"] == -32000
    assert "the MCP SDK is not installed" in error["message"]
    assert sdk_gate.SDK_REQUIREMENTS[0] in error["message"]


@pytest.fixture(name="nothing_objects")
def _nothing_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    # The owner's own Python can hold a tool that needs another SDK; these tests describe one that does not.
    monkeypatch.setattr(sdk_gate.hostplatform, "is_termux", lambda: False)
    monkeypatch.setattr(sdk_gate.sdk_conflict, "conflicts", lambda version: [])


def test_the_refusal_carries_the_command_that_installs_every_pin(no_sdk: None, nothing_objects: None) -> None:
    """A client, or an agent reading the answer, can act on `data` without guessing."""
    error = _body(_answers(_ctx(), ENDPOINTS[:1])[0])["error"]
    data = error["data"]
    assert data["found"] is None
    assert data["needs"] == sdk_gate.SDK_REQUIREMENTS[0]
    assert all(f'"{pin}"' in data["install"] for pin in sdk_gate.SDK_REQUIREMENTS)
    assert data["reason"].startswith("ModuleNotFoundError")
    assert data["conflicts"] == []
    expected = (
        "Run this command in cmd.exe (in PowerShell, prefix it with &), then restart the bridge: "
        if os.name == "nt"
        else "Run this command, then restart the bridge: "
    )
    assert expected in error["message"]


def test_the_command_names_the_interpreter_of_the_bridge_and_the_script_that_checks_first(nothing_objects: None) -> None:
    """`python` on PATH is often another interpreter, and a bare `pip install` would replace another tool's SDK."""
    script = REPO / "scripts" / "mcp_sdk_conflict.py"
    assert sdk_gate.install_command().startswith(f'{QUOTE}{sys.executable}{QUOTE} {QUOTE}{script}{QUOTE} --install "')
    assert script.is_file()


def test_an_install_without_the_scripts_directory_runs_the_module(nothing_objects: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A wheel has no `scripts/`; the same code is reachable as a module there."""
    monkeypatch.setattr(sdk_gate.sdk_conflict, "__file__", str(tmp_path / "site" / "arena" / "sdk_conflict.py"))
    assert sdk_gate.install_command().startswith(f'{QUOTE}{sys.executable}{QUOTE} -m arena.sdk_conflict --install "')


def test_a_tool_that_needs_another_sdk_is_named_and_the_refusal_does_not_say_to_install_over_it(
    no_sdk: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On such a host the repair is an interpreter for the bridge alone, and the answer has to say so."""
    held_by = ["other-tool 1.0 requires mcp==1.28.1"]
    monkeypatch.setattr(sdk_gate.hostplatform, "is_termux", lambda: False)
    monkeypatch.setattr(sdk_gate.sdk_conflict, "conflicts", lambda version: held_by if version == "2.3.0" else [])
    error = _body(_answers(_ctx(), ENDPOINTS[:1])[0])["error"]
    assert error["data"]["conflicts"] == held_by
    assert held_by[0] in error["message"]
    assert "would break that tool" in error["message"]
    assert "then restart the bridge" not in error["message"]
    assert error["message"].endswith(error["data"]["install"])
    # The command is the last thing in this answer too: on Windows it says which shell runs it as it is.
    assert ("this command, run in cmd.exe (in PowerShell, prefix it with &), installs nothing" in error["message"]) == (os.name == "nt")
    assert ("this command installs nothing" in error["message"]) == (os.name != "nt")


def test_in_termux_the_refusal_names_the_installer_not_pip(no_sdk: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A plain `pip install` there has no Rust for two dependencies and checks no hashes; the installer does both."""
    monkeypatch.setattr(sdk_gate.hostplatform, "is_termux", lambda: True)
    error = _body(_answers(_ctx(), ENDPOINTS[:1])[0])["error"]
    installer = REPO / "scripts" / "install_termux.sh"
    expected = f"ARENA_LITE=0 ARENA_BRIDGE_DIR='{REPO}' ARENA_MCP_PYTHON='{sys.executable}' bash '{installer}'"
    assert error["data"]["install"] == expected
    assert error["message"].endswith(expected)
    assert "pip install" not in error["message"]
    assert installer.is_file()


def test_in_termux_the_command_names_the_interpreter_of_the_bridge_that_refused(no_sdk: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Termux installer installs into the `python3` on PATH. A bridge in a venv is another Python and says which."""
    monkeypatch.setattr(sdk_gate.hostplatform, "is_termux", lambda: True)
    monkeypatch.setattr(sdk_gate.sys, "executable", "/data/data/com.termux/files/home/venv/bin/python")
    command = _body(_answers(_ctx(), ENDPOINTS[:1])[0])["error"]["data"]["install"]
    assert " ARENA_MCP_PYTHON='/data/data/com.termux/files/home/venv/bin/python' bash " in command


def test_in_termux_an_install_without_the_installer_beside_it_still_names_its_interpreter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A wheel has no `scripts/` beside the package: the command is the relative one, and it still says which Python."""
    (tmp_path / "arena").mkdir()
    monkeypatch.setattr(sdk_gate.sdk_conflict, "__file__", str(tmp_path / "arena" / "sdk_conflict.py"))
    monkeypatch.setattr(sdk_gate.hostplatform, "is_termux", lambda: True)
    monkeypatch.setattr(sdk_gate.sys, "executable", "/data/venv/bin/python")
    assert sdk_gate.install_command() == "ARENA_LITE=0 ARENA_MCP_PYTHON='/data/venv/bin/python' bash scripts/install_termux.sh"


@pytest.mark.parametrize(("command", "says"), [
    ('"C:\\Python314\\python.exe" "C:\\arena\\scripts\\mcp_sdk_conflict.py" --install', "(in PowerShell, prefix it with &)"),
    ('"C:\\Users\\A$demo\\python.exe" "C:\\arena\\scripts\\mcp_sdk_conflict.py" --install', "(not in PowerShell, which would change the $ or ` in its paths)"),
    ('"C:\\Users\\a`b\\python.exe" -m arena.sdk_conflict --install', "(not in PowerShell, which would change the $ or ` in its paths)"),
])
def test_on_windows_a_path_that_powershell_would_change_is_given_to_cmd_only(command: str, says: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """PowerShell expands `$name` and a backtick inside double quotes: `A$demo` would arrive as `A`. cmd.exe does not."""
    with monkeypatch.context() as windows:
        windows.setattr(sdk_gate.os, "name", "nt")
        plain, conflict = sdk_gate._what_to_do([], command), sdk_gate._what_to_do(["serena-agent 1.6.1 requires mcp==1.28.1"], command)
    assert f"Run this command in cmd.exe {says}, then restart the bridge" == plain
    assert f"this command, run in cmd.exe {says}, installs nothing and says why" in conflict


def test_the_refusal_chooses_its_shell_words_from_the_command_it_gives(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sentence about cmd.exe and PowerShell is written for the command in the same answer, not for an empty one."""
    seen = []
    monkeypatch.setattr(sdk_gate, "install_command", lambda: "THE-COMMAND")
    monkeypatch.setattr(sdk_gate, "_what_to_do", lambda held_by, command: seen.append(command) or "Do this")
    error = sdk_gate.unavailable(ImportError("no SDK"))["error"]
    assert seen == ["THE-COMMAND"]
    assert error["message"].endswith("Do this: THE-COMMAND")


AWKWARD = "arena$HOME `id` it's \\n here"  # What a POSIX shell would expand or end a word at, inside double quotes or outside.


@pytest.mark.skipif(os.name == "nt", reason="the POSIX form of the command; cmd.exe has its own quoting")
@pytest.mark.parametrize("termux", [True, False])
def test_a_checkout_whose_path_the_shell_would_expand_reaches_the_command_whole(termux: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run through `sh`, not compared: the script that the command names says where it is and what it was given."""
    checkout = tmp_path / AWKWARD
    (checkout / "scripts").mkdir(parents=True)
    (checkout / "arena").mkdir()
    (checkout / "scripts" / "install_termux.sh").write_text('printf "%s\\n" "$0" "$ARENA_BRIDGE_DIR" "$ARENA_MCP_PYTHON"\n', encoding="utf-8")
    (checkout / "scripts" / "mcp_sdk_conflict.py").write_text("import sys\nprint(*sys.argv, sep='\\n')\n", encoding="utf-8")
    monkeypatch.setattr(sdk_gate.sdk_conflict, "__file__", str(checkout / "arena" / "sdk_conflict.py"))
    monkeypatch.setattr(sdk_gate.hostplatform, "is_termux", lambda: termux)
    # In Termux the interpreter is only named, so it can be awkward too; elsewhere it is the one that runs.
    python = str(checkout / "python") if termux else sys.executable
    monkeypatch.setattr(sdk_gate.sys, "executable", python)
    # `sh` from PATH with the command under test and stand-in scripts this test wrote. Running it IS the test.
    command = ["sh", "-c", sdk_gate.install_command()]
    # nosemgrep: dangerous-subprocess-use-audit -- the command under test, which names stand-in scripts this test wrote
    ran = subprocess.run(  # nosec B603 B607 -- `sh` from PATH is the shell the command is written for; no outside input
        command, capture_output=True, text=True, timeout=60, cwd=str(tmp_path), check=False)
    assert ran.returncode == 0, ran.stderr
    script = str(checkout.resolve() / "scripts" / ("install_termux.sh" if termux else "mcp_sdk_conflict.py"))
    given = [str(checkout.resolve()), python] if termux else ["--install", *sdk_gate.SDK_REQUIREMENTS]
    assert ran.stdout.splitlines() == [script, *given]


def test_an_sdk_with_another_api_is_named_with_its_version(other_sdk: None) -> None:
    """An older SDK that another tool installed is reported, not mistaken for a missing one."""
    error = _body(_answers(_ctx(), ENDPOINTS[:1])[0])["error"]
    assert "the installed MCP SDK 1.28.1 cannot be used" in error["message"]
    assert error["data"]["found"] == "1.28.1"
    assert error["data"]["reason"].startswith("AttributeError")


def _cannot_start(ctx: McpHandlerContext) -> None:
    raise RuntimeError("the session manager could not be built")


def test_an_sdk_that_fails_in_any_other_way_is_the_refusal_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not only import and API errors: a pinned SDK whose server cannot be built answers 503 with the reason, not 500."""
    monkeypatch.setitem(sys.modules, "arena_broken_sdk_790", types.SimpleNamespace(SdkMcp=_cannot_start))
    monkeypatch.setattr(sdk_gate, "SDK_MODULE", "arena_broken_sdk_790")
    monkeypatch.setattr(sdk_gate, "installed_sdk_version", lambda: "2.3.0")
    answer = _answers(_ctx(), ENDPOINTS[:1])[0]
    assert answer.status == 503
    assert _body(answer)["error"]["data"]["reason"] == "RuntimeError: the session manager could not be built"


def test_the_reason_is_logged_once_however_many_requests_are_refused(no_sdk: None) -> None:
    """The failed load is remembered: the import is not retried and the log is not flooded."""
    ctx = _ctx()
    answers = _answers(ctx, ENDPOINTS)
    assert [answer.status for answer in answers] == [503, 503, 503, 503]
    assert ctx.log_error.call_count == 1


def test_the_sdk_server_is_built_once_and_each_route_reaches_its_own_transport(fake_sdk: type[_FakeSdk]) -> None:
    """Four requests share one server, and no route is wired to another route's method."""
    answers = _answers(_ctx(), ENDPOINTS)
    assert [answer.text for answer in answers] == ["streamable", "streamable_delete", "sse_stream", "sse_message"]
    assert fake_sdk.built == 1


def test_building_the_handlers_loads_nothing(fake_sdk: type[_FakeSdk]) -> None:
    """Startup wires the routes; the SDK is touched only by a request."""
    make_mcp_handlers(_ctx())
    assert fake_sdk.built == 0


def _imported(node: ast.AST) -> list[str]:
    """The absolute module names that one import statement names."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    absolute = isinstance(node, ast.ImportFrom) and node.level == 0
    return [node.module] if absolute and node.module else []


def _static_imports(path: Path) -> set[str]:
    return {name for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) for name in _imported(node)}


def _reaches_the_sdk(path: Path) -> bool:
    return any(name == "mcp" or name.startswith("mcp.") or name == sdk_gate.SDK_MODULE for name in _static_imports(path))


def test_only_the_sdk_server_module_imports_the_sdk() -> None:
    """An `import mcp` anywhere else in the package would bring back the bridge that cannot start without it."""
    offenders = sorted(str(path.relative_to(REPO)) for path in (REPO / "arena").rglob("*.py") if _reaches_the_sdk(path))
    assert offenders == ["arena/mcp/sdk_server.py".replace("/", os.sep)]


def test_the_sdk_pins_are_the_same_everywhere_and_not_a_core_dependency() -> None:
    """The extra, `full`, the installer list, the phone lock and the refusal text name one release."""
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extras = project["optional-dependencies"]
    installer = (REPO / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert extras["mcp"] == list(sdk_gate.SDK_REQUIREMENTS)
    assert set(sdk_gate.SDK_REQUIREMENTS) <= set(extras["full"])
    assert set(sdk_gate.SDK_REQUIREMENTS) <= set(installer)
    assert not [line for line in project["dependencies"] if line.startswith(("mcp", "python-multipart"))]
    assert "mcp==" + termux_requirements.PINNED["mcp"] == sdk_gate.SDK_REQUIREMENTS[0]


def test_the_installed_version_is_read_from_the_metadata_of_the_distribution(monkeypatch: pytest.MonkeyPatch) -> None:
    """The refusal reports what is installed without importing it; an absent distribution is None."""
    asked: list[str] = []

    def version(name: str) -> str:
        asked.append(name)
        return "1.28.1"

    def absent(name: str) -> str:
        raise sdk_gate.importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(sdk_gate.importlib.metadata, "version", version)
    assert sdk_gate.installed_sdk_version() == "1.28.1"
    assert asked == ["mcp"]
    monkeypatch.setattr(sdk_gate.importlib.metadata, "version", absent)
    assert sdk_gate.installed_sdk_version() is None

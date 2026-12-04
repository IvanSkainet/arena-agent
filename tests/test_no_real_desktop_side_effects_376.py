"""Running the suite must not disturb the machine it runs on (#376, #378).

The dispatch contract test calls every declared MCP tool with `{}`, and
`sys.notify` is one of them. Its handler called the module-level
`send_notification` it had imported, so a full local run fired a real
Windows toast -- attributed to "Windows PowerShell", because
`arena/system/notification.py` deliberately uses PowerShell's registered
AppUserModelID (an arbitrary one is dropped silently by Windows, so that
part is correct for the product and only wrong in a test).

Two things made it survive:

* `McpToolContext` already carried `send_notification_sync`, and the
  contract test already substituted it -- the handler just did not use
  it, so the substitution looked effective and was not.
* CI is headless Linux, where there is no toast service and nothing
  visibly happens. The defect was only observable on a developer
  desktop, which is exactly where it was reported from.

These tests pin the property rather than the wiring: no test may reach a
real notification API, and the tool must route through the context.
"""
from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL_MISC = REPO_ROOT / "arena" / "mcp" / "tool_misc.py"

def _reaches_notifier(tree: ast.AST) -> list[str]:
    """Every import in `tree` that can reach `arena.system.notification`.

    Matching only `from arena.system.notification import ...` was not
    enough (review): `import arena.system.notification as _n` and
    `from arena.system import notification` both bypassed it, and a
    handler could then call the real notifier while still making a
    decorative `ctx.send_notification_sync` call to satisfy the check
    below. Verified -- that exact shape passed all four tests and still
    showed a toast.
    """
    found: list[str] = []
    for node in ast.walk(tree):
        found += _notifier_imports(node)
    return found


_NOTIFIER_MODULE = "arena.system.notification"


def _notifier_imports(node: ast.AST) -> list[str]:
    """The notifier modules one import statement brings into scope."""
    return [name for name in _imported_names(node)
            if name == _NOTIFIER_MODULE]


def _imported_names(node: ast.AST) -> list[str]:
    """Every dotted module path an import statement could refer to.

    For `from X import a, b` that is `X`, `X.a` and `X.b`, because
    `from arena.system import notification` reaches the notifier just as
    surely as importing it by its full path does.
    """
    if isinstance(node, ast.Import):
        return [a.name for a in node.names]
    if isinstance(node, ast.ImportFrom):
        module = node.module or ""
        return [module] + [f"{module}.{a.name}" for a in node.names]
    return []


def _calls_attribute(tree: ast.AST, attr: str) -> bool:
    """True if `<something>.<attr>(...)` is called anywhere in `tree`."""
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == attr
        for node in ast.walk(tree)
    )


def test_sys_notify_goes_through_the_context_not_a_module_import() -> None:
    """The structural guard, and the deterministic one.

    A behavioural check needs a desktop session to observe, so on a
    headless runner it proves nothing -- which is how this shipped. The
    call site is checkable exactly, so it is checked exactly.
    """
    tree = ast.parse(TOOL_MISC.read_text(encoding="utf-8"))

    reached = _reaches_notifier(tree)
    assert not reached, (
        f"tool_misc imports the notifier directly again ({reached}); the "
        "context substitution then has no effect and the suite shows real "
        "toasts (#376)"
    )

    assert _calls_attribute(tree, "send_notification_sync"), (
        "nothing calls ctx.send_notification_sync -- sys.notify is either "
        "gone or has stopped routing through the injectable seam"
    )


def test_the_dispatch_contract_substitution_actually_reaches_the_handler(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The control: the seam must be usable, not merely present.

    Drives the real dispatcher the way the contract test does and
    asserts the injected notifier -- not the OS -- received the call.
    Without this, the structural test above is satisfied by a handler
    that takes the context and ignores it.
    """
    from arena.mcp import tool_misc
    from arena.system import notification

    seen: list[tuple[str, str]] = []
    real_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        notification, "send_notification",
        lambda t, m: real_calls.append((t, m)) or {"ok": False})

    class _Ctx:
        def send_notification_sync(self, title: str, message: str) -> dict:
            seen.append((title, message))
            return {"ok": True, "method": "injected"}

        def play_beep_sync(self, *a, **k) -> dict:
            return {}

    result = tool_misc.handle_misc_tool(
        "sys.notify", {"title": "t", "message": "m"},
        ctx=_Ctx(), run_local=None)

    assert seen == [("t", "m")], (
        "the handler bypassed the injected notifier, so a test that "
        "substitutes it still reaches the real desktop")
    assert result is not None
    # Calling the injected notifier *and* the real one would satisfy the
    # assertion above while still lighting up the desktop (review), so
    # the real entry point is watched for the duration of the call.
    assert real_calls == [], (
        f"the handler also called the real notifier {real_calls}; the "
        "injected seam is decorative")


def _substitutes_the_notifier(tree: ast.AST) -> bool:
    """True if the module replaces the notifier or one of its backends.

    Looks for the assignment, not for the word. The first version of
    this guard accepted any file that *mentioned* a backend name, which
    a file can do in a comment while calling the live notifier two lines
    later -- demonstrated, it passed (review).
    """
    return any(
        _replaces_by_call(node) or _replaces_by_assignment(node)
        for node in ast.walk(tree)
    )


_NOTIFIER_NAMES = frozenset({
    "send_notification", "notify_windows", "notify_linux",
    "notify_macos", "notify_android", "send_notification_sync",
})


def _replaces_by_call(node: ast.AST) -> bool:
    """`monkeypatch.setattr(..., "notify_linux", ...)` or `patch("...")`."""
    if not isinstance(node, ast.Call):
        return False
    return any(
        isinstance(arg, ast.Constant) and isinstance(arg.value, str)
        and arg.value.rsplit(".", 1)[-1] in _NOTIFIER_NAMES
        for arg in node.args
    )


def _replaces_by_assignment(node: ast.AST) -> bool:
    """`notification.send_notification = ...`"""
    if not isinstance(node, ast.Assign):
        return False
    return any(
        isinstance(tgt, ast.Attribute) and tgt.attr in _NOTIFIER_NAMES
        for tgt in node.targets
    )


def _calls_send_notification(tree: ast.AST) -> bool:
    """True if `send_notification(...)` is called, however it is spelled."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == "send_notification":
            return True
        if isinstance(func, ast.Attribute) and func.attr == "send_notification":
            return True
    return False


def test_no_test_calls_the_real_notifier_unsubstituted() -> None:
    """No test may call `send_notification` without replacing the backend.

    Two earlier versions of this guard were too loose, both caught in
    review:

    * a plain grep for `notify-send` flagged
      `test_android_is_linux_v4_169_11.py`, which is a *correct* test
      that monkeypatches every backend and merely names those strings as
      expected return values;
    * matching the substitution by text accepted a file that mentioned a
      backend in a comment while calling the live notifier.

    So both halves are read from the AST now. It also walks
    subdirectories: `tests/e2e/` was invisible to `glob`, which is where
    a live-bridge test is most likely to reach a real desktop.
    """
    offenders = []
    for path in sorted((REPO_ROOT / "tests").rglob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:                       # pragma: no cover
            continue
        if _calls_send_notification(tree) and not _substitutes_the_notifier(tree):
            offenders.append(str(path.relative_to(REPO_ROOT)))

    assert not offenders, (
        "these tests call send_notification with the real platform "
        "backends live; they pop a toast on whoever runs the suite:\n  "
        + "\n  ".join(offenders))


# Everything that can move or synthesise pointer input. Both the raw
# Win32 entry points and the backend wrappers that call them, because a
# test reaches the pointer through either (review).
# Names that can only mean the physical pointer. `click` is deliberately
# absent: CDP and Playwright both have a `click`, and neither touches the
# system cursor -- including it made the guard fire on browser tests that
# move nothing (checked against tests/e2e and the CDP handlers).
_POINTER_APIS = frozenset({
    "SetCursorPos", "mouse_event", "SendInput",   # raw user32
    "mouse_move", "do_move", "do_click",          # desktop backend / helper
    "system_driver",                              # the real SendInput driver (#616)
})

# Backend objects whose `.click()` really does drive the hardware. Scoped
# by receiver so `page.click(...)` stays out of it.
_POINTER_RECEIVERS = frozenset({
    "win_backend", "windows", "_win", "user32", "helper_server",
})


def _is_pointer_call(node: ast.AST) -> bool:
    """True if `node` is a call that can move or click the real pointer.

    Matches the bare name too, so `from ... import mouse_move` followed
    by `mouse_move(x, y)` is not a way around the guard.
    """
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr in _POINTER_APIS:
            return True
        receiver = getattr(func.value, "id", "")
        return func.attr == "click" and receiver in _POINTER_RECEIVERS
    return isinstance(func, ast.Name) and func.id in _POINTER_APIS


def _finally_statements(node: ast.AST) -> Iterator[ast.stmt]:
    """Every statement in a `finally:` block under `node`."""
    for child in ast.walk(node):
        if isinstance(child, ast.Try):
            yield from child.finalbody


def _teardown_calls(node: ast.AST) -> Iterator[ast.Call]:
    """Every call inside a `finally:` block under `node`.

    Two flat generators rather than one triple-nested loop: CodeScene
    reads three levels as Deep Nested Complexity even when each level is
    a single statement (learned the same way in #366).
    """
    for stmt in _finally_statements(node):
        for child in ast.walk(stmt):
            if isinstance(child, ast.Call):
                yield child


def _restores_the_saved_position(func: ast.AST) -> bool:
    """True if this function's `finally:` puts the pointer back.

    Two things are required, both from review. The restore has to be in
    *this* function -- a file-wide search let one compliant test cover
    for a leaking one -- and it has to pass along a value the function
    captured earlier, not just call a pointer API with fresh
    coordinates, which would be a second teleport rather than a restore.
    """
    saved = _assigned_names(func)
    return any(
        _is_pointer_call(call)
        and any(_mentions_a_saved_name(arg, saved) for arg in call.args)
        for call in _teardown_calls(func)
    )


def _assigned_names(func: ast.AST) -> set[str]:
    """Every local name the function assigns to."""
    return {
        target.id
        for node in ast.walk(func) if isinstance(node, ast.Assign)
        for target in node.targets if isinstance(target, ast.Name)
    }


def _mentions_a_saved_name(arg: ast.expr, saved: set[str]) -> bool:
    """True if `arg` reads one of the names the function saved."""
    return any(
        isinstance(node, ast.Name) and node.id in saved
        for node in ast.walk(arg)
    )


def _live_calls(func: ast.AST) -> Iterator[ast.AST]:
    """Calls that actually execute, skipping `pytest.raises` bodies.

    `test_stub_calls_raise_notimplementederror_on_non_windows` calls
    every backend entry point inside `with pytest.raises(...)` precisely
    to prove they refuse off Windows. Those calls move nothing, and
    counting them made the guard demand a restore from a test that never
    touches the pointer.
    """
    guarded = _ids_inside_raises_blocks(func)
    for node in ast.walk(func):
        if id(node) not in guarded:
            yield node


def _ids_inside_raises_blocks(func: ast.AST) -> set[int]:
    """`id()` of every node nested in a `with pytest.raises(...)` body."""
    guarded: set[int] = set()
    for block in _raises_blocks(func):
        for stmt in block.body:
            guarded.update(id(child) for child in ast.walk(stmt))
    return guarded


def _raises_blocks(func: ast.AST) -> Iterator[ast.With]:
    """Every `with pytest.raises(...):` in the function."""
    for node in ast.walk(func):
        if isinstance(node, ast.With) and _is_raises_block(node):
            yield node


def _is_raises_block(node: ast.With) -> bool:
    """True for `with pytest.raises(...):`."""
    for item in node.items:
        call = item.context_expr
        if isinstance(call, ast.Call):
            func = call.func
            if isinstance(func, ast.Attribute) and func.attr == "raises":
                return True
            if isinstance(func, ast.Name) and func.id == "raises":
                return True
    return False


def _test_files() -> list[Path]:
    """Every test module in the tree, this one excluded."""
    return [p for p in sorted((REPO_ROOT / "tests").rglob("test_*.py"))
            if p.name != Path(__file__).name]


def _parsed(path: Path) -> ast.AST:
    """The module's AST, or an empty one if it does not parse."""
    try:
        return ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:                           # pragma: no cover
        return ast.Module(body=[], type_ignores=[])


# The modules whose `user32` the backend's `click` and `mouse_move` go through,
# by the names the tests import them under.
_BACKENDS_WITH_USER32 = frozenset({"windows", "win_backend", "_win"})


def _is_fixture(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True for a function under `@pytest.fixture`, with or without arguments."""
    targets = [dec.func if isinstance(dec, ast.Call) else dec for dec in func.decorator_list]
    return any(getattr(target, "attr", getattr(target, "id", "")) == "fixture" for target in targets)


def _fixture_name(func: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """The name tests ask for it by: `name=` of the decorator, or the function's own."""
    for dec in func.decorator_list:
        for keyword in getattr(dec, "keywords", []):
            if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                return str(keyword.value.value)
    return func.name


def _is_setattr_call(node: ast.AST) -> bool:
    """`<something>.setattr(...)`."""
    func = getattr(node, "func", None)
    return isinstance(node, ast.Call) and isinstance(func, ast.Attribute) and func.attr == "setattr"


def _replaces_backend_user32(node: ast.AST) -> bool:
    """`monkeypatch.setattr(windows, "user32", stand_in)`: the backend by name, the attribute by its literal."""
    if not _is_setattr_call(node):
        return False
    owner, name = (*getattr(node, "args", ()), None, None)[:2]
    return getattr(owner, "id", "") in _BACKENDS_WITH_USER32 and isinstance(name, ast.Constant) and name.value == "user32"


# A function or a lambda written inside a fixture runs when something calls
# it, if anything does: its `yield` is not the fixture's, and a replacement
# in it is not made by the fixture's setup. A class body does run where it
# stands (second review of #726). A generator expression runs when something
# iterates it; only its first iterable is evaluated where it is written
# (third review).
#
# This reads syntax, not a run: a replacement under a condition that turns
# out false, or one undone before the test, still counts. The guard is for a
# test that reaches the real pointer by oversight, not for a fixture written
# to get past it.
_RUNS_LATER = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _runs_with(func: ast.AST) -> Iterator[ast.AST]:
    """The nodes that run when `func` runs: its body without what functions, lambdas and generator expressions in it put off."""
    waiting = list(ast.iter_child_nodes(func))
    while waiting:
        node = waiting.pop()
        yield node
        if isinstance(node, ast.GeneratorExp):
            waiting.append(node.generators[0].iter)
        elif not isinstance(node, _RUNS_LATER):
            waiting.extend(ast.iter_child_nodes(node))


# What a fixture does after its `yield` happens after the test: a replacement
# there covers nothing the test did (review of #726).
def _replaces_before_the_test(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True if the fixture itself replaces the backend's `user32` above its first `yield`, or has none."""
    own = list(_runs_with(func))
    first_yield = min((node.lineno for node in own if isinstance(node, (ast.Yield, ast.YieldFrom))), default=None)
    rows = [node.lineno for node in own if _replaces_backend_user32(node)]
    return any(first_yield is None or row < first_yield for row in rows)


# A test of `windows.click` against a stand-in screen moves nothing, on Linux
# or on a Windows desktop, and has no position to put back (#721). The
# replacement has to be the fixture's own `setattr` on the backend, for the
# same reason as with the notifier above: a word in a comment is not a
# replacement.
def _stand_in_fixtures(tree: ast.AST) -> set[str]:
    """Fixtures of this module that put a stand-in where the backend's `user32` is."""
    return {
        _fixture_name(func)
        for func in ast.walk(tree)
        if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_fixture(func)
        and _replaces_before_the_test(func)
    }


def _goes_through_the_backend(node: ast.AST) -> bool:
    """`windows.click(...)` or `windows.mouse_move(...)`: a call that reaches the pointer through the backend's `user32` only."""
    func = getattr(node, "func", None)
    return (isinstance(func, ast.Attribute) and func.attr in ("click", "mouse_move")
            and getattr(func.value, "id", "") in _BACKENDS_WITH_USER32)


# With a stand-in fixture among the arguments the calls through the backend
# are out; a raw `SetCursorPos`, the input helper and the `SendInput` driver
# have a `user32` of their own and still count.
def _moves_the_real_pointer(func: ast.FunctionDef | ast.AsyncFunctionDef, stand_ins: set[str]) -> bool:
    """True if a call in `func` can reach the real pointer."""
    arguments = {arg.arg for arg in (*func.args.args, *func.args.kwonlyargs)}
    covered = bool(arguments & stand_ins)
    return any(_is_pointer_call(node) and not (covered and _goes_through_the_backend(node)) for node in _live_calls(func))


def _leaking_pointer_functions(tree: ast.AST) -> Iterator[str]:
    """Names of functions that move the pointer without restoring it."""
    stand_ins = _stand_in_fixtures(tree)
    for func in ast.walk(tree):
        # Async too: an `async def` test is an AsyncFunctionDef and was
        # invisible to this walk entirely (review).
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _moves_the_real_pointer(func, stand_ins):
            continue
        if not _restores_the_saved_position(func):
            yield func.name


def test_a_test_that_moves_the_real_pointer_puts_it_back() -> None:
    """Moving the mouse mid-run is the user's machine, not the suite's.

    `test_live_cursor_move_and_read_roundtrip` jumped the pointer to an
    absolute (500, 500) and left it there (#378). CI could not see it --
    the Windows runners have no interactive session -- so it was only
    ever visible to whoever ran the suite on a desktop, which is who
    reported it.

    The live backend tests are worth keeping: they are the only thing
    exercising the real round trip. What they must not do is finish with
    the pointer somewhere else.
    """
    offenders = []
    for path in _test_files():
        for func in _leaking_pointer_functions(_parsed(path)):
            offenders.append(f"{path.relative_to(REPO_ROOT)}::{func}")

    assert not offenders, (
        "these tests move the real mouse pointer without restoring the "
        "saved position in a finally; the pointer ends the run wherever "
        "they left it:\n  " + "\n  ".join(offenders))


_STAND_IN = """
import pytest
from arena.desktop.backends import windows
from arena.input_helper import helper_server

@pytest.fixture(name="screen")
def _screen(monkeypatch):
    monkeypatch.setattr(windows, "user32", object())

@pytest.fixture
def other(monkeypatch):
    # windows, "user32": a word in a comment is not a replacement
    monkeypatch.setattr(windows, "_IS_WINDOWS", True)

@pytest.fixture
def elsewhere(monkeypatch):
    monkeypatch.setattr(helper_server, "user32", object())

def helper(monkeypatch):
    monkeypatch.setattr(windows, "user32", object())

@pytest.fixture
def bare(monkeypatch):
    monkeypatch.setattr(win_backend, "user32", object())

@pytest.fixture(scope="function")
def scoped(monkeypatch):
    monkeypatch.setattr(_win, "user32", object())

@pytest.fixture
def looks():
    inspect.getattr_static(windows, "user32", None)

@pytest.fixture
def late(monkeypatch):
    yield
    monkeypatch.setattr(windows, "user32", object())

@pytest.fixture
def between(monkeypatch, request):
    if request.param:
        yield 1
        monkeypatch.setattr(windows, "user32", object())
    else:
        yield 2

@pytest.fixture
def early(monkeypatch):
    monkeypatch.setattr(windows, "user32", object())
    yield
    monkeypatch.undo()

@pytest.fixture
def nested(monkeypatch):
    def events():
        yield 1
    monkeypatch.setattr(windows, "user32", object())
    yield events

@pytest.fixture
def handed(monkeypatch):
    def replace():
        monkeypatch.setattr(windows, "user32", object())
    return replace

@pytest.fixture
def handed_async(monkeypatch):
    async def replace():
        monkeypatch.setattr(windows, "user32", object())
    return replace

@pytest.fixture
def handed_lambda(monkeypatch):
    return lambda: monkeypatch.setattr(windows, "user32", object())

@pytest.fixture
def put_off(monkeypatch):
    pending = (monkeypatch.setattr(windows, "user32", object()) for _ in [0])
    yield pending

@pytest.fixture
def first_iterable(monkeypatch):
    return (n for n in [monkeypatch.setattr(windows, "user32", object())])

@pytest.fixture
def second_iterable(monkeypatch):
    return (n for m in [0] for n in [monkeypatch.setattr(windows, "user32", object())])

@pytest.fixture
def in_a_list(monkeypatch):
    return [monkeypatch.setattr(windows, "user32", object()) for _ in [0]]

@pytest.fixture
def in_a_class(monkeypatch):
    class Later:
        monkeypatch.setattr(windows, "user32", object())
        def go(self):
            yield 1
    yield Later

def test_covered_click(screen):
    windows.click(1, 2)

def test_covered_move(screen):
    windows.mouse_move(1, 2)

def test_covered_by_keyword(*, screen):
    windows.click(1, 2)

def test_covered_by_a_bare_fixture(bare):
    win_backend.click(1, 2)

def test_covered_by_a_scoped_fixture(scoped):
    _win.mouse_move(1, 2)

def test_another_name_on_the_backend(screen):
    windows.system_driver()

def test_with_a_fixture_that_replaces_after_the_test(late):
    windows.click(1, 2)

def test_with_a_fixture_that_replaces_between_two_yields(between):
    windows.click(1, 2)

def test_covered_by_a_fixture_that_yields(early):
    windows.click(1, 2)

def test_covered_by_a_fixture_with_a_generator_inside(nested):
    windows.click(1, 2)

def test_with_a_fixture_that_hands_out_the_replacement(handed):
    windows.click(1, 2)

def test_with_a_fixture_that_hands_out_the_replacement_as_a_coroutine(handed_async):
    windows.click(1, 2)

def test_with_a_fixture_that_hands_out_the_replacement_as_a_lambda(handed_lambda):
    windows.click(1, 2)

def test_with_a_fixture_that_puts_the_replacement_off_in_a_generator_expression(put_off):
    windows.mouse_move(1, 2)

def test_covered_by_the_first_iterable_of_a_generator_expression(first_iterable):
    windows.click(1, 2)

def test_with_a_replacement_in_a_later_iterable_of_a_generator_expression(second_iterable):
    windows.click(1, 2)

def test_covered_by_a_list_comprehension_that_runs_in_the_fixture(in_a_list):
    windows.click(1, 2)

def test_covered_by_a_class_body_that_runs_in_the_fixture(in_a_class):
    windows.click(1, 2)

def test_with_a_fixture_that_only_reads(looks):
    windows.click(1, 2)

def test_by_the_function_name(_screen):
    windows.click(1, 2)

def test_without_the_fixture():
    windows.click(1, 2)

def test_with_a_fixture_that_replaces_something_else(other):
    windows.mouse_move(1, 2)

def test_with_a_fixture_for_another_module(elsewhere):
    windows.click(1, 2)

def test_with_a_plain_function_of_that_name(helper):
    windows.click(1, 2)

def test_raw_call_beside_the_fixture(screen):
    windows.user32.SetCursorPos(1, 2)

def test_the_helper_beside_the_fixture(screen):
    helper_server.do_click(1, 2)

def test_another_route_beside_the_fixture(screen):
    windows_input.mouse_move(1, 2, absolute=False)
"""


def test_a_stand_in_for_the_backend_user32_is_not_the_real_pointer() -> None:
    """Only the calls through the backend are let off, and only by the fixture that replaces its `user32` (#721)."""
    assert sorted(_leaking_pointer_functions(ast.parse(_STAND_IN))) == [
        "test_another_name_on_the_backend",
        "test_another_route_beside_the_fixture",
        "test_by_the_function_name",
        "test_raw_call_beside_the_fixture",
        "test_the_helper_beside_the_fixture",
        "test_with_a_fixture_for_another_module",
        "test_with_a_fixture_that_hands_out_the_replacement",
        "test_with_a_fixture_that_hands_out_the_replacement_as_a_coroutine",
        "test_with_a_fixture_that_hands_out_the_replacement_as_a_lambda",
        "test_with_a_fixture_that_only_reads",
        "test_with_a_fixture_that_puts_the_replacement_off_in_a_generator_expression",
        "test_with_a_fixture_that_replaces_after_the_test",
        "test_with_a_fixture_that_replaces_between_two_yields",
        "test_with_a_fixture_that_replaces_something_else",
        "test_with_a_plain_function_of_that_name",
        "test_with_a_replacement_in_a_later_iterable_of_a_generator_expression",
        "test_without_the_fixture",
    ]


def test_the_probe_that_found_this_is_not_left_behind() -> None:
    """The investigation plugin was a branch-local tool, not a fixture.

    It patched `subprocess.run` globally, which broke anyio's backend
    import on Windows the first time and made a dead run look like a
    clean one. Useful once; dangerous to leave loadable.

    Checked on disk rather than with `git ls-files`: a test that shells
    out to git has to join the git budget in `test_git_budget.py`, and
    spending that budget on one existence check is not worth it.
    """
    assert not (REPO_ROOT / "tests" / "conftest_sideeffect_probe.py").exists(), (
        "the side-effect probe is still in the tree; it globally replaces "
        "subprocess.run and must not be loadable by an ordinary run")

"""Eight modules export every name that does not start with two underscores; the list is now written out (#563)."""
# They used `__all__ = [name for name in globals() if not name.startswith("__")]`, which no checker can follow
# (pyrefly: unresolvable-dunder-all). The lists are static now. What keeps them true is this file: each module is
# imported alone in a fresh interpreter and its `__all__` is compared with the old rule, name for name.
from __future__ import annotations

import ast
import json
import subprocess  # nosec B404 -- starts this interpreter with code written in this file
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULES = {
    "arena.browser.cdp_client.common": "arena/browser/cdp_client/common.py",
    "arena.compat_surface": "arena/compat_surface/__init__.py",
    "arena.inventory.probe_common": "arena/inventory/probe_common.py",
    "arena.runtime_deps": "arena/runtime_deps/__init__.py",
    "arena.runtime_deps.core": "arena/runtime_deps/core.py",
    "arena.runtime_deps.domains": "arena/runtime_deps/domains.py",
    "arena.runtime_deps.observability_system_wiring": "arena/runtime_deps/observability_system_wiring.py",
    "arena.runtime_deps.stdlib": "arena/runtime_deps/stdlib.py",
}
PROBE = (
    "import json, {module} as m\n"
    "print(json.dumps([sorted(set(m.__all__)), sorted(n for n in vars(m) if not n.startswith('__'))]))\n"
)


def _python(code: str) -> str:
    """Run code in an interpreter of its own, where nothing is imported yet; return what it printed."""
    # nosemgrep: dangerous-subprocess-use-audit -- fixed argv (this interpreter and code from this file), no shell, no input
    done = subprocess.run(  # nosec B603 -- fixed argv, no shell
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout


def _in_a_fresh_interpreter(module: str) -> tuple[list[str], list[str]]:
    exported, by_rule = json.loads(_python(PROBE.format(module=module)).strip().splitlines()[-1])
    return exported, by_rule


@pytest.mark.parametrize("module", sorted(MODULES))
def test_the_list_is_every_name_without_two_leading_underscores(module):
    exported, by_rule = _in_a_fresh_interpreter(module)
    missing = sorted(set(by_rule) - set(exported))
    extra = sorted(set(exported) - set(by_rule))
    assert (missing, extra) == ([], []), (
        f"{MODULES[module]}: __all__ is out of step with the module.\n"
        f"  add to __all__: {missing}\n  remove from __all__ (not defined): {extra}")


def _is_dunder_all(target: ast.expr) -> bool:
    return isinstance(target, ast.Name) and target.id == "__all__"


def _is_list_of_names(value: ast.expr) -> bool:
    if not isinstance(value, ast.List):
        return False
    return all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in value.elts)


def _is_the_list_of_a_module(value: ast.expr) -> bool:
    if not isinstance(value, ast.Attribute):
        return False
    return value.attr == "__all__" and isinstance(value.value, ast.Name)


def _assigned(node: ast.Assign) -> str:
    if not any(_is_dunder_all(target) for target in node.targets):
        return ""
    return "list of names" if _is_list_of_names(node.value) else "computed"


def _extended(node: ast.AugAssign) -> str:
    if not _is_dunder_all(node.target):
        return ""
    return "another module's list" if _is_the_list_of_a_module(node.value) else "computed"


def _imported(node: ast.ImportFrom) -> str:
    return "another module's list" if any(alias.name == "__all__" for alias in node.names) else ""


_FORM_OF = {ast.Assign: _assigned, ast.AugAssign: _extended, ast.ImportFrom: _imported}


def _forms(tree: ast.Module) -> list[str]:
    """How each top-level statement that sets `__all__` writes it."""
    found = [_FORM_OF[type(node)](node) for node in tree.body if type(node) in _FORM_OF]
    return [form for form in found if form]


@pytest.mark.parametrize("module", sorted(MODULES))
def test_the_list_is_written_so_a_checker_can_follow_it(module):
    forms = _forms(ast.parse((ROOT / MODULES[module]).read_text(encoding="utf-8")))
    assert forms, f"{MODULES[module]} has no __all__"
    assert "computed" not in forms, f"{MODULES[module]}: __all__ is computed at import time again: {forms}"


def test_a_private_name_still_comes_through_the_star_import():
    """The point of the old rule: `import *` also carries names with one leading underscore."""
    exported, _ = _in_a_fresh_interpreter("arena.compat_surface")
    private = [name for name in exported if name.startswith("_")]
    assert len(private) > 50, private
    code = f"from arena.compat_surface import *\nassert {private[0]!r} in dir() and {private[-1]!r} in dir()\n"
    _python(code)

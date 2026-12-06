"""#753, CodeQL alert 647: nothing `arena/observability/redact.py` assigns is named like a secret."""
# A secret-shaped variable NAME makes what is assigned to it a taint source for
# `py/clear-text-logging-sensitive-data`. The registry of literals was
# `_LITERAL_SECRETS`: the query followed the kind stored in it into
# `<redacted:{kind}>` and reported the OUTPUT of `redact_string` as a secret where
# it reached `sys.stderr.write`, which is where the standalone MCP server logs the
# redacted ids of lost answers. The pattern is the one
# `tests/test_pinned_pip_v4_169_25.py` holds the function names of the alert gate to.
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from arena.observability import redact

SHAPED = re.compile(r"secret|token|password|passwd|credential|api_?key|private_?key|access_?key", re.IGNORECASE)


def assigned(source: str) -> list[str]:
    """The names assigned in the source that a name-based scanner reads as sensitive data."""
    stored = (node.id for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store))
    return sorted({name for name in stored if SHAPED.search(name)})


def test_nothing_the_redactor_assigns_is_named_like_a_secret() -> None:
    assert assigned(Path(redact.__file__).read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(("source", "found"), [
    ("_LITERAL_SECRETS = {}\n", ["_LITERAL_SECRETS"]),
    ("for secret, kind in ():\n    pass\n", ["secret"]),
    ("apiKey: str = ''\nwith open(p) as Token:\n    pass\n", ["Token", "apiKey"]),
    ("_LITERAL_KINDS = {}\nfor literal, kind in ():\n    pass\n", []),
])
def test_the_check_sees_a_module_name_a_loop_target_and_mixed_case(source: str, found: list[str]) -> None:
    assert assigned(source) == found

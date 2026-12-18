"""The sensitivity rule the REST file routes use, for the MCP ``fs.*`` tools (#405).

The bridge's MCP file tools compared the name the caller sent with
``SENSITIVE_FILE_BASENAMES`` and went no further. Two things got past that:

* a file in a credential directory whose own name is ordinary
  (``~/.ssh/authorized_keys``, ``~/.aws/credentials``, ``~/.config/gh/hosts.yml``);
* a link with an ordinary name that points at a listed file
  (``notes.txt`` -> ``.env``).

The REST validators and the standalone MCP server refuse both, because they
ask ``arena.files.sandbox`` about the resolved path. This module asks the
same question in the same way, so the three surfaces cannot drift apart.
"""

from __future__ import annotations

from pathlib import Path

from arena.files.sandbox import _sensitivity_error


def refusal(raw: Path, action: str = "accessing") -> str | None:
    """Why this path is off-limits, in the words of the shared rule; None when it is not.

    ``raw`` is the path as the caller sent it (after ``~`` expansion), not the
    resolved one: the rule looks at both the name that was asked for and the
    name it resolves to. Every resolved component is checked, from the
    filesystem root down, as the standalone server does.

    A path that cannot be resolved is refused. Before the check existed such
    a path raised out of the handler; an answer that names the path is the
    more useful of the two ways to say no.
    """
    try:
        base = Path(raw.resolve().anchor)
        error = _sensitivity_error(raw, base, action=action)
    except (OSError, RuntimeError):
        return f"{action} {raw.name} is not allowed"
    return None if error is None else error[0]

"""Boundary-only compatibility exports for historical unified_bridge imports.

Runtime composition imports ``arena.runtime_deps`` directly.  This package exists
only for external code that deliberately wants the old broad import surface.
"""
from __future__ import annotations

# The star import and `__all__` beside it: the same surface, name for name.
from arena.runtime_deps import *  # noqa: F401,F403
from arena.runtime_deps import __all__  # noqa: F401

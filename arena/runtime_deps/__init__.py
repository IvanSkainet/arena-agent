"""Runtime dependency namespace for the unified_bridge compatibility facade.

The production modules live in focused ``arena/<domain>`` packages.  This
namespace exists so the thin ``unified_bridge.py`` facade can assemble its
runtime and historical re-export surface without becoming a giant import block.
"""
from __future__ import annotations

from arena.runtime_deps import core, domains, observability_system_wiring, stdlib
from arena.runtime_deps.core import *  # noqa: F401,F403
from arena.runtime_deps.domains import *  # noqa: F401,F403
from arena.runtime_deps.observability_system_wiring import *  # noqa: F401,F403
from arena.runtime_deps.stdlib import *  # noqa: F401,F403

# Everything the four modules export, and the modules themselves. Written so that a
# checker can follow it; tests/test_static_dunder_all_563.py holds it to the old rule
# (every name of the module that does not start with two underscores).
__all__ = ["core", "domains", "observability_system_wiring", "stdlib"]
__all__ += core.__all__
__all__ += domains.__all__
__all__ += observability_system_wiring.__all__
__all__ += stdlib.__all__

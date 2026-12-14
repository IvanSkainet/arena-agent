#!/usr/bin/env python3
"""Name what the MCP SDK pin would break here: exit 3 when anything, 1 when there is no pin to check. `--install <pin>...` installs when nothing."""
from __future__ import annotations

import sys
from pathlib import Path


def main() -> int:
    """Resolve the source checkout and delegate to the implementation."""
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    from arena.sdk_conflict import main as run

    return run()


if __name__ == "__main__":
    sys.exit(main())

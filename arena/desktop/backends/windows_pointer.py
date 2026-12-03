# Putting the pointer on a point on Windows (#721).
#
# `click` and `mouse_move` called `SetCursorPos` and did not look at what came
# of it. Windows moves the pointer to the nearest point it allows and answers
# yes: a point outside the screen becomes a point on its edge, a point outside
# the rectangle a program has clipped the pointer to becomes a point inside
# it. The click then went to that other point and the route answered
# `ok: true` with the point that was asked for.
#
# So the answer is not what is checked. The pointer is read back, and it is
# where it was asked to be or the caller gets an error and nothing is pressed.
#
# Two things measured on a 2560x1440 screen at 150 % and 144 Hz decide how:
#
# * The comparison is exact. The pointer came back on the asked pixel for 727
#   points out of 727; there is no grid to allow for.
# * The first look can be early. When a move follows another one closely, the
#   pointer was still read at the earlier point once in a few hundred moves,
#   and was on the asked point 6.7 to 7.1 ms later every time (54 of 54):
#   one frame of that screen. So a look that differs is repeated for a few
#   frames of a slower screen before it counts.
"""Put the pointer on a point on Windows, or say where it is instead."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import time
from typing import Any

#: How many times a look that differs is repeated, and how far apart, before the pointer counts as elsewhere: 50 ms, three frames at 60 Hz.
SETTLE_LOOKS = 10
SETTLE_PAUSE_S = 0.005


def pointer_position(user32: Any) -> tuple[int, int]:
    """Where the pointer is, in the coordinates `SetCursorPos` takes."""
    here = wt.POINT()
    if not user32.GetCursorPos(ctypes.byref(here)):
        raise OSError("the pointer position is not available to this process")
    return (int(here.x), int(here.y))


def require_pointer_at(user32: Any, x: int, y: int) -> None:
    """Raise `OSError` unless the pointer is on (x, y)."""
    here = pointer_position(user32)
    if here != (x, y):
        raise OSError(f"the pointer is at ({here[0]}, {here[1]}), not at ({x}, {y})")


def put_pointer(user32: Any, x: int, y: int) -> None:
    """Move the pointer to (x, y); raise `OSError` unless it is there within a few frames."""
    if not user32.SetCursorPos(x, y):
        raise OSError(f"the system refused to move the pointer to ({x}, {y})")
    for _ in range(SETTLE_LOOKS):
        if pointer_position(user32) == (x, y):
            return
        time.sleep(SETTLE_PAUSE_S)
    require_pointer_at(user32, x, y)

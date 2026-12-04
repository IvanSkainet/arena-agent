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
#
# Review of #726 added three things. A point that is on no screen is the
# caller's mistake and is refused before anything moves (`PointNotOnScreen`,
# which the routes answer with 400); what is left for `OSError` is a pointer
# the system or a person kept elsewhere. A refused move says where the pointer
# is. And the looks do not stop at the first press: `require_pointer_stayed`
# is called before the release and before the second click of two. If that
# look itself fails, the error says the same thing about how far the click
# had got.
#
# A look and the event after it are two calls, and the pointer can move
# between them; no number of looks closes that. What the looks give is that
# such a click is not reported as made.
"""Put the pointer on a point on Windows, or say where it is instead."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import time
from typing import Any

#: How many times a look that differs is repeated, and how far apart, before the pointer counts as elsewhere: 50 ms, three frames at 60 Hz.
SETTLE_LOOKS = 10
SETTLE_PAUSE_S = 0.005
#: `MonitorFromPoint`: answer nothing, rather than the nearest screen, for a point that is on none.
MONITOR_DEFAULTTONULL = 0


class PointNotOnScreen(ValueError):
    """The point asked for is on no screen: nothing was moved and nothing was pressed."""


def require_on_a_screen(user32: Any, x: int, y: int) -> None:
    """Raise `PointNotOnScreen` unless some screen shows (x, y)."""
    point = wt.POINT(x, y)
    # A number too large for the system's point is cut to its low bits by ctypes: that would be another point.
    if (point.x, point.y) != (x, y) or not user32.MonitorFromPoint(point, MONITOR_DEFAULTTONULL):
        raise PointNotOnScreen(f"the point ({x}, {y}) is on no screen")


def pointer_position(user32: Any) -> tuple[int, int]:
    """Where the pointer is, in the coordinates `SetCursorPos` takes."""
    here = wt.POINT()
    if not user32.GetCursorPos(ctypes.byref(here)):
        raise OSError("the pointer position is not available to this process")
    return (here.x, here.y)


def require_pointer_at(user32: Any, x: int, y: int) -> None:
    """Raise `OSError` unless the pointer is on (x, y)."""
    here = pointer_position(user32)
    if here != (x, y):
        raise OSError(f"the pointer is at ({here[0]}, {here[1]}), not at ({x}, {y})")


def require_pointer_stayed(user32: Any, point: tuple[int, int], when: str) -> None:
    """Raise `OSError` unless the pointer is still on `point`; `when` says how far the click had got."""
    # Only what was seen: where the pointer was at this look. Whether it left before the press
    # reached the system or after is not known (measured: both happen).
    try:
        here = pointer_position(user32)
    except OSError as exc:
        # A look that failed says how far the click had got too: without it this error
        # reads like the one before any press (second review of #726).
        raise OSError(f"the pointer position was not available {when}") from exc
    if here != point:
        raise OSError(f"the pointer was at ({here[0]}, {here[1]}), not at ({point[0]}, {point[1]}), {when}")


def _where_it_is(user32: Any) -> str:
    try:
        here = pointer_position(user32)
    except OSError:
        return "its position is not available either"
    return f"it is at ({here[0]}, {here[1]})"


def put_pointer(user32: Any, x: int, y: int) -> None:
    """Move the pointer to (x, y); `PointNotOnScreen` if no screen shows it, `OSError` unless it is there within a few frames."""
    require_on_a_screen(user32, x, y)
    if not user32.SetCursorPos(x, y):
        raise OSError(f"the system refused to move the pointer to ({x}, {y}); {_where_it_is(user32)}")
    for _ in range(SETTLE_LOOKS):
        if pointer_position(user32) == (x, y):
            return
        time.sleep(SETTLE_PAUSE_S)
    require_pointer_at(user32, x, y)

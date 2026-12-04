"""A click on Windows is made where it was asked for, or not at all (#721)."""
# `windows.click` called `SetCursorPos` and pressed, whatever became of the pointer. Windows answers yes to a point it
# does not allow and puts the pointer on the nearest one it does: measured on the owner's host, (3060, 50) on a 2560
# wide screen became (2559, 50), and with the pointer clipped to a rectangle a click asked for at (1531, 545) arrived
# at (790, 545) while the route answered `ok: true, x: 1531`. `_Screen` stands in for `user32` and does the same.
from __future__ import annotations

import asyncio
import ctypes.wintypes as wt
import dataclasses

import pytest

from arena.desktop.backends import windows, windows_pointer
from arena.desktop.click_point import Click, click_failure, click_point

LEFT, RIGHT, MIDDLE = (0x0002, 0x0004), (0x0008, 0x0010), (0x0020, 0x0040)


@dataclasses.dataclass
class _Faults:
    """What goes wrong on the stand-in screen when a test says so."""

    refuses: bool = False            # SetCursorPos answers no and moves nothing
    blind: bool = False              # GetCursorPos answers no
    hand: tuple | None = None        # where a person puts the pointer during a pause of the click
    hand_on: int = 0                 # which pause: 0 before the press, 1 button down, 2 between two clicks, 3 button down again
    blind_on: int | None = None      # the pause from which GetCursorPos answers no
    early: int = 0                   # how many looks after a move still show the point before it (measured: up to one frame)


@dataclasses.dataclass
class _Seen:
    """What the stand-in screen was asked for."""

    asked: list = dataclasses.field(default_factory=list)
    presses: list = dataclasses.field(default_factory=list)
    slept: list = dataclasses.field(default_factory=list)
    screen_asked_with: list = dataclasses.field(default_factory=list)


class _Screen:
    """A 2560x1440 screen that starts at `left`; the pointer goes to the nearest allowed point and the answer is yes."""

    def __init__(self, left=0):
        self.bounds = (left, 0, left + 2559, 1439)
        self.clip = None        # (left, top, right, bottom), inclusive: what a program clipped the pointer to
        self.faults = _Faults()
        self.seen = _Seen()
        self._before = None
        self.at = (5, 5)

    def MonitorFromPoint(self, point, flags):
        """A handle for a point of the screen; for any other, nothing when asked with 0 and the nearest screen otherwise."""
        self.seen.screen_asked_with.append(flags)
        left, top, right, bottom = self.bounds
        on_it = point.x in range(left, right + 1) and point.y in range(top, bottom + 1)
        return 0x10001 if on_it or flags else None

    def SetCursorPos(self, x, y):
        self.seen.asked.append((x, y))
        if self.faults.refuses:
            return 0
        left, top, right, bottom = self.clip or self.bounds
        self._before, self.at = self.at, (min(max(x, left), right), min(max(y, top), bottom))
        return 1

    def GetCursorPos(self, reference):
        if self.faults.blind:
            return 0
        shown = self.at
        if self.faults.early:
            self.faults.early, shown = self.faults.early - 1, self._before
        reference._obj.x, reference._obj.y = shown
        return 1

    def mouse_event(self, flags, *_rest):
        self.seen.presses.append((flags, self.at))

    def sleep(self, seconds):
        self.seen.slept.append(seconds)
        if seconds < 0.03:
            return      # a look repeated while the pointer settles, not a pause of the click
        pause = sum(1 for one in self.seen.slept if one >= 0.03) - 1
        if self.faults.hand is not None and pause == self.faults.hand_on:
            self.at = self.faults.hand
        if pause == self.faults.blind_on:
            self.faults.blind = True


@pytest.fixture(name="screen")
def _screen(monkeypatch):
    screen = _Screen()
    monkeypatch.setattr(windows, "_IS_WINDOWS", True)
    monkeypatch.setattr(windows, "user32", screen)
    monkeypatch.setattr("time.sleep", screen.sleep)
    return screen


def test_a_click_on_the_screen_is_pressed_and_released_on_the_point(screen):
    windows.click(300, 400)
    assert screen.seen.presses == [(LEFT[0], (300, 400)), (LEFT[1], (300, 400))]
    assert screen.seen.asked == [(300, 400)]
    assert screen.seen.slept == [0.03, 0.03]


def test_a_double_click_is_two_presses_on_the_point(screen):
    windows.click(300, 400, double=True)
    assert [flags for flags, _at in screen.seen.presses] == [LEFT[0], LEFT[1], LEFT[0], LEFT[1]]
    assert {at for _flags, at in screen.seen.presses} == {(300, 400)}
    assert screen.seen.slept == [0.03, 0.03, 0.05, 0.03]


@pytest.mark.parametrize(("button", "flags"), [("left", LEFT), ("right", RIGHT), ("middle", MIDDLE)])
def test_the_button_asked_for_is_the_button_pressed(screen, button, flags):
    windows.click(10, 20, button=button)
    assert screen.seen.presses == [(flags[0], (10, 20)), (flags[1], (10, 20))]


@pytest.mark.parametrize(("asked", "lands"), [
    ((3060, 50), (2559, 50)), ((2560, 1440), (2559, 1439)), ((-1, 100), (0, 100)), ((50, 1940), (50, 1439)), ((10 ** 6, 10 ** 6), (2559, 1439)),
])
def test_a_point_outside_the_screen_is_refused_before_anything_moves(screen, asked, lands):
    """Windows would put the pointer on `lands` and answer yes; the point is refused before it is asked."""
    with pytest.raises(windows_pointer.PointNotOnScreen, match=rf"^the point \({asked[0]}, {asked[1]}\) is on no screen$"):
        windows.click(*asked)
    assert (screen.seen.presses, screen.seen.asked, screen.seen.slept) == ([], [], [])
    assert screen.at == (5, 5), f"not moved to {lands}, where Windows would have put it"
    assert screen.seen.screen_asked_with == [0], "asked for nothing, not for the nearest screen"


@pytest.mark.parametrize("asked", [(2 ** 64 + 300, 400), (300, 2 ** 64 + 400), (-2 ** 64 + 300, 400), (2 ** 200 + 300, 2 ** 200 + 400)])
def test_a_number_too_large_for_a_point_is_not_cut_to_a_point_of_the_screen(screen, asked):
    """A number is cut to its low bits by ctypes (32 on Windows, 64 where these tests run): it would be asked about as (300, 400), a point of the screen."""
    cut = wt.POINT(*asked)
    assert (cut.x, cut.y) == (300, 400), "the stand-in for what Windows does with 2**32 + 300"
    with pytest.raises(windows_pointer.PointNotOnScreen, match="is on no screen"):
        windows.click(*asked)
    assert (screen.seen.presses, screen.seen.asked) == ([], [])


def test_not_being_on_a_screen_is_the_callers_mistake_and_not_a_failure_of_the_system():
    assert issubclass(windows_pointer.PointNotOnScreen, ValueError)
    assert not issubclass(windows_pointer.PointNotOnScreen, OSError)


def test_a_pointer_clipped_by_a_program_is_an_error_and_nothing_is_pressed(screen):
    screen.clip = (351, 385, 790, 724)
    with pytest.raises(OSError, match=r"the pointer is at \(790, 545\), not at \(1531, 545\)"):
        windows.click(1531, 545)
    assert screen.seen.presses == []


def test_a_point_inside_the_clip_is_clicked(screen):
    screen.clip = (351, 385, 790, 724)
    windows.click(790, 385)
    assert [at for _flags, at in screen.seen.presses] == [(790, 385)] * 2


def test_a_refused_move_is_an_error_even_when_the_pointer_is_already_on_the_point(screen):
    screen.at, screen.faults.refuses = (300, 400), True
    with pytest.raises(OSError, match=r"^the system refused to move the pointer to \(300, 400\); it is at \(300, 400\)$"):
        windows.click(300, 400)
    assert screen.seen.presses == []


def test_a_refused_move_says_where_the_pointer_is(screen):
    screen.faults.refuses = True
    with pytest.raises(OSError, match=r"^the system refused to move the pointer to \(300, 400\); it is at \(5, 5\)$"):
        windows.click(300, 400)


def test_a_refused_move_with_a_pointer_that_cannot_be_read_says_both(screen):
    screen.faults.refuses = screen.faults.blind = True
    with pytest.raises(OSError, match=r"^the system refused to move the pointer to \(300, 400\); its position is not available either$"):
        windows.click(300, 400)
    assert screen.seen.presses == []


def test_a_pointer_moved_away_during_the_pause_is_an_error_and_nothing_is_pressed(screen):
    screen.faults.hand = (301, 400)
    with pytest.raises(OSError, match=r"the pointer is at \(301, 400\), not at \(300, 400\)"):
        windows.click(300, 400)
    assert screen.seen.presses == []
    assert screen.seen.slept == [0.03]


# --- after the first press (review of #726) ------------------------------------
# The look before the press says nothing about the release, or about the second
# click of two. The release and the second click are preceded by a look; a
# button that is down comes up whatever the look finds, and the error says how
# far the click had got. On the host the press itself once arrived on the other
# point (the pointer moved between the look and the press): the error is the same.


def test_a_pointer_moved_while_the_button_is_down_is_an_error_after_the_release(screen):
    screen.faults.hand, screen.faults.hand_on = (301, 400), 1
    with pytest.raises(OSError, match=r"^the pointer was at \(301, 400\), not at \(300, 400\), when the button came up$"):
        windows.click(300, 400)
    assert screen.seen.presses == [(LEFT[0], (300, 400)), (LEFT[1], (301, 400))], "pressed on the point, and released: no button is left down"


def test_a_pointer_moved_during_the_first_of_two_clicks_stops_before_the_second(screen):
    screen.faults.hand, screen.faults.hand_on = (300, 401), 1
    with pytest.raises(OSError, match=r"^the pointer was at \(300, 401\), not at \(300, 400\), when the button came up; the second click was not made$"):
        windows.click(300, 400, double=True)
    assert screen.seen.presses == [(LEFT[0], (300, 400)), (LEFT[1], (300, 401))]
    assert screen.seen.slept == [0.03, 0.03]


def test_a_pointer_moved_between_two_clicks_is_an_error_and_the_second_is_not_made(screen):
    screen.faults.hand, screen.faults.hand_on = (900, 90), 2
    with pytest.raises(OSError, match=r"^the pointer was at \(900, 90\), not at \(300, 400\), after the first click; the second click was not made$"):
        windows.click(300, 400, double=True)
    assert screen.seen.presses == [(LEFT[0], (300, 400)), (LEFT[1], (300, 400))]
    assert screen.seen.slept == [0.03, 0.03, 0.05]


def test_a_pointer_moved_during_the_second_click_is_an_error_after_its_release(screen):
    screen.faults.hand, screen.faults.hand_on = (299, 400), 3
    with pytest.raises(OSError, match=r"^the pointer was at \(299, 400\), not at \(300, 400\), when the button came up for the second click$"):
        windows.click(300, 400, double=True)
    assert [flags for flags, _at in screen.seen.presses] == [LEFT[0], LEFT[1], LEFT[0], LEFT[1]]
    assert [at for _flags, at in screen.seen.presses] == [(300, 400)] * 3 + [(299, 400)]


# How far the click had got when the pointer could not be read: the pause, the words, the events sent.
_BLIND_DOUBLE = [
    (0, "the pointer position is not available to this process", 0),
    (1, "the pointer position was not available when the button came up; the second click was not made", 2),
    (2, "the pointer position was not available after the first click; the second click was not made", 2),
    (3, "the pointer position was not available when the button came up for the second click", 4),
]


@pytest.mark.parametrize(("pause", "words", "sent"), _BLIND_DOUBLE)
def test_a_pointer_that_cannot_be_read_says_how_far_two_clicks_had_got(screen, pause, words, sent):
    """A button that went down comes up, and the error is not the one from before any press (review of #726)."""
    screen.faults.blind_on = pause
    with pytest.raises(OSError) as caught:
        windows.click(300, 400, button="right", double=True)
    assert str(caught.value) == words
    assert [flags for flags, _at in screen.seen.presses] == [RIGHT[0], RIGHT[1]] * (sent // 2)


def test_a_pointer_that_cannot_be_read_with_the_button_down_says_the_click_was_sent(screen):
    screen.faults.blind_on = 1
    with pytest.raises(OSError) as caught:
        windows.click(300, 400)
    assert str(caught.value) == "the pointer position was not available when the button came up"
    assert isinstance(caught.value.__cause__, OSError)
    assert [flags for flags, _at in screen.seen.presses] == [LEFT[0], LEFT[1]]


@pytest.mark.parametrize("early", [1, 2, 10])
def test_a_pointer_still_read_at_the_earlier_point_for_a_few_looks_is_waited_for(screen, early):
    """Measured: after two moves close together the pointer was read at the earlier point for up to one frame."""
    screen.faults.early = early
    windows.click(300, 400)
    assert [at for _flags, at in screen.seen.presses] == [(300, 400)] * 2
    assert screen.seen.slept == [0.005] * early + [0.03, 0.03]


def test_a_pointer_still_elsewhere_after_all_the_looks_is_an_error(screen):
    screen.faults.early = 11
    with pytest.raises(OSError, match=r"the pointer is at \(5, 5\), not at \(300, 400\)"):
        windows.click(300, 400)
    assert screen.seen.presses == []
    assert screen.seen.slept == [0.005] * 10


def test_a_pointer_that_cannot_be_read_is_an_error_and_nothing_is_pressed(screen):
    screen.faults.blind = True
    with pytest.raises(OSError, match="the pointer position is not available"):
        windows.click(300, 400)
    assert screen.seen.presses == []


def test_a_point_on_a_monitor_to_the_left_is_clicked(screen):
    screen.bounds = (-1920, 0, 2559, 1439)
    windows.click(-1900, 30)
    assert [at for _flags, at in screen.seen.presses] == [(-1900, 30)] * 2


def test_a_coordinate_with_a_fraction_is_cut_once_and_compared_as_cut(screen):
    windows.click(100.9, 50.2)
    assert screen.seen.asked == [(100, 50)]
    assert [at for _flags, at in screen.seen.presses] == [(100, 50)] * 2


def test_the_edges_of_the_screen_are_points_of_the_screen(screen):
    for point in ((0, 0), (2559, 0), (0, 1439), (2559, 1439)):
        windows.click(*point)
    assert len(screen.seen.presses) == 8


# --- mouse_move -------------------------------------------------------------


def test_a_move_on_the_screen_moves_and_presses_nothing(screen):
    windows.mouse_move(700, 800)
    assert screen.at == (700, 800)
    assert (screen.seen.presses, screen.seen.slept) == ([], [])


def test_a_move_to_a_point_outside_the_screen_is_refused_and_moves_nothing(screen):
    with pytest.raises(windows_pointer.PointNotOnScreen, match=r"^the point \(3060, 50\) is on no screen$"):
        windows.mouse_move(3060, 50)
    assert (screen.at, screen.seen.asked, screen.seen.slept) == ((5, 5), [], [])


def test_a_move_to_a_point_the_pointer_is_clipped_away_from_is_an_error(screen):
    screen.clip = (351, 385, 790, 724)
    with pytest.raises(OSError, match=r"the pointer is at \(790, 545\), not at \(1531, 545\)"):
        windows.mouse_move(1531, 545)
    assert screen.seen.slept == [0.005] * 10, "ten more looks 5 ms apart"


def test_a_move_waits_for_a_pointer_still_read_at_the_earlier_point(screen):
    screen.faults.early = 3
    windows.mouse_move(700, 800)
    assert screen.seen.slept == [0.005] * 3


def test_a_refused_move_is_an_error(screen):
    screen.faults.refuses = True
    with pytest.raises(OSError, match=r"the system refused to move the pointer to \(700, 800\); it is at \(5, 5\)"):
        windows.mouse_move(700, 800)
    assert screen.at == (5, 5)


def test_a_move_cuts_a_fraction_once(screen):
    windows.mouse_move(700.7, 800.2)
    assert (screen.seen.asked, screen.at) == ([(700, 800)], (700, 800))


def test_the_absolute_move_of_the_mouse_route_goes_through_the_same_check(screen):
    from arena.desktop.backends import windows_input

    with pytest.raises(windows_pointer.PointNotOnScreen, match=r"the point \(3060, 50\) is on no screen"):
        windows_input.mouse_move(3060, 50)
    screen.clip = (351, 385, 790, 724)
    with pytest.raises(OSError, match=r"the pointer is at \(790, 545\), not at \(1531, 545\)"):
        windows_input.mouse_move(1531, 545)


# --- the pieces --------------------------------------------------------------


def test_the_position_is_read_as_a_pair_of_integers():
    screen = _Screen()
    screen.at = (12, 34)
    assert windows_pointer.pointer_position(screen) == (12, 34)


def test_require_pointer_at_passes_on_the_point_and_names_both_points_otherwise():
    screen = _Screen()
    screen.at = (12, 34)
    windows_pointer.require_pointer_at(screen, 12, 34)
    for wrong in ((13, 34), (12, 35)):
        with pytest.raises(OSError, match=rf"the pointer is at \(12, 34\), not at \({wrong[0]}, {wrong[1]}\)"):
            windows_pointer.require_pointer_at(screen, *wrong)


# --- what the caller of the route is told ------------------------------------


async def _no_shell(_cmd, timeout=None):
    raise AssertionError("no command is run on Windows")


def test_the_click_route_answers_400_for_a_point_on_no_screen(screen):
    done = asyncio.run(click_point({"has_win32_input": True}, Click(3060, 50), _no_shell))
    assert done == {"ok": False, "status": 400, "error": "the point (3060, 50) is on no screen"}
    assert (screen.seen.presses, screen.at) == ([], (5, 5))


def test_the_click_route_answers_500_with_both_points_for_a_pointer_kept_elsewhere(screen):
    screen.clip = (351, 385, 790, 724)
    done = asyncio.run(click_point({"has_win32_input": True}, Click(1531, 545), _no_shell))
    assert done == {"ok": False, "status": 500, "error": "Windows click failed: the pointer is at (790, 545), not at (1531, 545)"}
    assert screen.seen.presses == []


def test_the_click_route_answers_500_and_says_how_far_the_click_got_when_the_pointer_was_elsewhere(screen):
    screen.faults.hand, screen.faults.hand_on = (301, 400), 1
    done = asyncio.run(click_point({"has_win32_input": True}, Click(300, 400), _no_shell))
    assert done == {"ok": False, "status": 500, "error": (
        "Windows click failed: the pointer was at (301, 400), not at (300, 400), when the button came up")}


class _Answers:
    """What a route needs of its context, kept: the answer and whether it was counted as an error."""

    def __init__(self):
        self.counted = []

    def record_request(self, **how):
        self.counted.append(how)

    def cors_json_response(self, body, status=200):
        return (status, body)


@pytest.mark.parametrize("status", [400, 500])
def test_a_click_that_was_refused_or_failed_is_counted_as_an_error(status):
    ctx = _Answers()
    assert click_failure(ctx, {"ok": False, "status": status, "error": "why"}) == (status, {"ok": False, "error": "why"})
    assert ctx.counted == [{"is_error": True, "count_request": False}]


def test_a_click_no_tool_could_make_is_not_counted_as_an_error():
    ctx = _Answers()
    assert click_failure(ctx, {"ok": False, "status": 503, "error": "no tool"})[0] == 503
    assert ctx.counted == []


def test_the_mouse_route_answers_400_for_a_point_on_no_screen_and_500_for_a_pointer_kept_elsewhere(screen):
    from arena.desktop.input_handlers import _windows_mouse

    ctx = _Answers()
    assert asyncio.run(_windows_mouse(ctx, (3060, 50), True)) == (400, {"ok": False, "error": "the point (3060, 50) is on no screen"})
    screen.clip = (351, 385, 790, 724)
    assert asyncio.run(_windows_mouse(ctx, (1531, 545), True)) == (
        500, {"ok": False, "error": "Windows mouse move failed: the pointer is at (790, 545), not at (1531, 545)"})
    assert ctx.counted == [{"is_error": True, "count_request": False}] * 2
    screen.clip = None
    assert (asyncio.run(_windows_mouse(ctx, (700, 800), True))[0], screen.at) == (200, (700, 800))


def test_the_click_route_still_answers_ok_for_a_point_on_the_screen(screen):
    done = asyncio.run(click_point({"has_win32_input": True}, Click(300, 400), _no_shell))
    assert done == {"ok": True, "tool": "user32", "backend": "windows"}
    assert [at for _flags, at in screen.seen.presses] == [(300, 400)] * 2

"""The input helper and the sequence driver press where they were asked to, or not at all (#727)."""
# The #721 defect in two more places. `helper_server.do_click` and `do_move` called `SetCursorPos` and did not look at
# what came of it; `WindowsInputDriver.move_to` raised only when it answered no. Windows answers yes to a point it does
# not allow and puts the pointer on the nearest one it does, so the press went there and the answer named the point
# asked for. `_Screen` (from the tests of #721) stands in for `user32` and does the same.
#
# The helper is asked through its request handler, the way the bridge asks it, with the screen in place of its
# `user32`: nothing here reaches a real pointer.
from __future__ import annotations

import io
import json
import secrets
import types
from typing import Any

import pytest

from arena.desktop.backends import windows_input, windows_pointer
from arena.desktop.input_sequence import Guard, StepRefused
from arena.input_helper import helper_server
from tests._input_sequence_support import Clock, run
from tests.test_click_pointer_reached_721 import LEFT, MIDDLE, RIGHT, _Screen

#: Made anew for each run: the helper answers nobody without one, and none is written here.
TOKEN = secrets.token_hex(8)


class _HelperScreen(_Screen):
    """The screen with the helper's `SendInput`: each event is noted with where the pointer is."""

    #: How many events each call takes, call by call; a call past the end of the list takes all it is given.
    takes: tuple[int, ...] = ()
    calls = 0

    def SendInput(self, count: int, events: Any, _size: int) -> int:
        """Take every event, or as many as `takes` says for this call."""
        taken = self.takes[self.calls] if self.calls < len(self.takes) else count
        self.calls += 1
        self.seen.presses.extend((events[at].ii.mi.dwFlags, self.at) for at in range(taken))
        return taken


class _DriverScreen(_Screen):
    """The screen with the driver's `SendInput`: one event at a time, noted with where the pointer is."""

    def SendInput(self, count: int, pointer: Any, _size: int) -> int:
        """Take the event."""
        self.seen.presses.append((pointer._obj.u.mi.dwFlags, self.at))
        return count

    def GetForegroundWindow(self) -> int:
        """Some window."""
        return 42

    def GetWindowTextW(self, _hwnd: int, buffer: Any, _size: int) -> None:
        """The title the guard of these tests asks for."""
        buffer.value = "Game"


class _Wire:
    """The two halves of a connection for one request: the handler reads the request from it and writes its answer to it."""

    def __init__(self, request: bytes) -> None:
        """Hold the request; the answer starts empty."""
        self._request = io.BytesIO(request)
        self.answer = io.BytesIO()

    def makefile(self, *_args: Any, **_kwargs: Any) -> io.BytesIO:
        """The reading half."""
        return self._request

    def sendall(self, data: bytes) -> None:
        """The writing half."""
        self.answer.write(data)


def _ask(path: str, body: dict) -> tuple[int, dict]:
    """The status and the answer of the helper for one request, sent as the bytes a client would send."""
    raw = json.dumps(body).encode()
    head = f"POST {path} HTTP/1.1\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: {len(raw)}\r\n\r\n".encode()
    wire = _Wire(head + raw)
    helper_server.InputHandler(wire, ("127.0.0.1", 0), None)  # type: ignore[arg-type]
    status_line, _, rest = wire.answer.getvalue().partition(b"\r\n")
    return int(status_line.split()[1]), json.loads(rest.partition(b"\r\n\r\n")[2].decode())


@pytest.fixture(name="desk")
def _desk(monkeypatch: pytest.MonkeyPatch) -> _HelperScreen:
    """The helper with a stand-in screen where its `user32` is, and the screen's clock where its `time` is."""
    screen = _HelperScreen()
    monkeypatch.setattr(helper_server, "user32", screen)
    monkeypatch.setattr(helper_server, "time", types.SimpleNamespace(sleep=screen.sleep))
    monkeypatch.setattr(helper_server, "_TOKEN", TOKEN)
    return screen


# --- the helper: click ---------------------------------------------------------------------------------------------


def test_the_helper_clicks_on_the_point_and_answers_as_before(desk: _HelperScreen) -> None:
    status, answer = _ask("/click", {"x": 300, "y": 400})
    assert (status, answer) == (200, {"ok": True, "action": "click", "x": 300, "y": 400, "button": "left", "double": False})
    assert desk.seen.presses == [(LEFT[0], (300, 400)), (LEFT[1], (300, 400))]
    assert desk.seen.asked == [(300, 400)]
    assert desk.seen.slept == [0.03]


@pytest.mark.parametrize(("button", "flags"), [("left", LEFT), ("right", RIGHT), ("middle", MIDDLE)])
def test_the_helper_presses_the_button_asked_for(
    desk: _HelperScreen, button: str, flags: tuple[int, int],
) -> None:
    """Each of the three names presses its own button."""
    _status, answer = _ask("/click", {"x": 10, "y": 20, "button": button})
    assert answer["ok"] is True
    assert desk.seen.presses == [(flags[0], (10, 20)), (flags[1], (10, 20))]


@pytest.mark.parametrize("button", ["fourth", "rightt", ["left"], {"name": "left"}])
def test_the_helper_refuses_a_button_it_does_not_know(desk: _HelperScreen, button: object) -> None:
    """A name that is none of the three used to be a left click with the answer echoing the name; a list or an object, a 500."""
    status, answer = _ask("/click", {"x": 10, "y": 20, "button": button})
    assert status == 200
    assert answer == {
        "ok": False, "action": "click", "x": 10, "y": 20, "button": button, "double": False,
        "error": f"unsupported button: {button!r}; the pointer was not moved, nothing was pressed",
    }
    assert (desk.at, desk.seen.asked, desk.seen.screen_asked_with, desk.seen.presses) == ((5, 5), [], [], [])


def test_the_helper_says_no_button_went_down_when_the_system_takes_no_event(desk: _HelperScreen) -> None:
    """#747 for the click: `SendInput` says how many events it took, and the helper answered ok without reading it."""
    desk.takes = (0,)
    _status, answer = _ask("/click", {"x": 300, "y": 400})
    assert answer == {
        "ok": False, "action": "click", "x": 300, "y": 400, "button": "left", "double": False,
        "error": "the system took none of the click events: no button went down",
    }
    assert (desk.seen.presses, desk.calls) == ([], 1)


def test_the_helper_sends_the_release_again_when_the_system_took_only_the_press(desk: _HelperScreen) -> None:
    """A button left down drags whatever the user touches next: the release is asked for once more, and that is a click."""
    desk.takes = (1,)
    _status, answer = _ask("/click", {"x": 300, "y": 400})
    assert answer["ok"] is True
    assert desk.seen.presses == [(LEFT[0], (300, 400)), (LEFT[1], (300, 400))]
    assert desk.calls == 2


def test_the_helper_says_the_button_may_be_down_when_the_system_never_takes_the_release(desk: _HelperScreen) -> None:
    desk.takes = (1, 0)
    _status, answer = _ask("/click", {"x": 300, "y": 400, "button": "right"})
    assert answer["ok"] is False
    assert answer["error"] == "the system took the press and not its release: the button may still be down"
    assert desk.seen.presses == [(RIGHT[0], (300, 400))]


@pytest.mark.parametrize(("takes", "problem", "presses"), [
    ((2, 0), "the system took none of the click events: no button went down", 2),
    ((2, 1, 0), "the system took the press and not its release: the button may still be down", 3),
])
def test_the_helper_says_which_click_of_two_the_system_did_not_take(
    desk: _HelperScreen, takes: tuple[int, ...], problem: str, presses: int,
) -> None:
    desk.takes = takes
    _status, answer = _ask("/click", {"x": 300, "y": 400, "double": True})
    assert answer == {
        "ok": False, "action": "click", "x": 300, "y": 400, "button": "left", "double": True, "clicks": 1,
        "error": f"{problem}, on the second click; the first was made",
    }
    assert len(desk.seen.presses) == presses


def test_the_helper_makes_two_clicks_on_the_point_when_asked_for_a_double(desk: _HelperScreen) -> None:
    _status, answer = _ask("/click", {"x": 300, "y": 400, "double": True})
    assert answer == {"ok": True, "action": "click", "x": 300, "y": 400, "button": "left", "double": True}
    assert desk.seen.presses == [(LEFT[0], (300, 400)), (LEFT[1], (300, 400))] * 2
    assert desk.seen.slept == [0.03, 0.05]


@pytest.mark.parametrize(("asked", "lands"), [((3060, 50), (2559, 50)), ((-1, 100), (0, 100)), ((50, 1940), (50, 1439))])
def test_the_helper_refuses_a_click_outside_the_screen_before_anything_moves(
    desk: _HelperScreen, asked: tuple[int, int], lands: tuple[int, int],
) -> None:
    """Measured for the issue: the helper pressed on `lands` and answered ok with the point asked for."""
    status, answer = _ask("/click", {"x": asked[0], "y": asked[1]})
    assert status == 200
    assert answer == {
        "ok": False, "action": "click", "x": asked[0], "y": asked[1], "button": "left", "double": False,
        "error": f"the point ({asked[0]}, {asked[1]}) is on no screen; the pointer was not moved; nothing was pressed",
    }
    assert (desk.seen.presses, desk.seen.asked, desk.seen.slept) == ([], [], [])
    assert desk.at == (5, 5), f"not moved to {lands}, where Windows would have put it"
    assert desk.seen.screen_asked_with == [0], "asked for nothing, not for the nearest screen"


def test_the_helper_does_not_cut_a_number_too_large_for_a_point_to_a_point_of_the_screen(desk: _HelperScreen) -> None:
    """Such a number is cut to its low bits by ctypes: it would be asked about as (300, 400)."""
    _status, answer = _ask("/click", {"x": 2 ** 64 + 300, "y": 400})
    assert answer["ok"] is False
    assert answer["error"].startswith(f"the point ({2 ** 64 + 300}, 400) is on no screen")
    assert (desk.seen.presses, desk.seen.asked) == ([], [])


def test_the_helper_does_not_press_where_a_program_keeps_the_pointer(desk: _HelperScreen) -> None:
    """Measured for the issue: with the pointer clipped, a click asked for at (1531, 545) went to (790, 545)."""
    desk.clip = (351, 385, 790, 724)
    _status, answer = _ask("/click", {"x": 1531, "y": 545})
    assert answer == {
        "ok": False, "action": "click", "x": 1531, "y": 545, "button": "left", "double": False,
        "error": "the pointer is at (790, 545), not at (1531, 545); nothing was pressed",
    }
    assert desk.seen.presses == []
    assert desk.seen.slept == [helper_server.SETTLE_PAUSE_S] * helper_server.SETTLE_LOOKS, "every look was made before giving up"


def test_the_helper_clicks_a_point_inside_the_clip(desk: _HelperScreen) -> None:
    desk.clip = (351, 385, 790, 724)
    _status, answer = _ask("/click", {"x": 500, "y": 500})
    assert answer["ok"] is True
    assert desk.seen.presses == [(LEFT[0], (500, 500)), (LEFT[1], (500, 500))]


@pytest.mark.parametrize("at", [(300, 400), (5, 5)])
def test_the_helper_says_so_when_the_system_refuses_the_move_and_where_the_pointer_stayed(
    desk: _HelperScreen, at: tuple[int, int],
) -> None:
    """Even with the pointer already on the point: a refusal is not an arrival."""
    desk.at = at
    desk.faults.refuses = True
    _status, answer = _ask("/click", {"x": 300, "y": 400})
    assert answer["ok"] is False
    assert answer["error"] == f"the system refused to move the pointer to (300, 400); the pointer is at ({at[0]}, {at[1]}); nothing was pressed"
    assert desk.seen.presses == []


def test_the_helper_says_so_when_the_system_refuses_the_move_and_the_pointer_cannot_be_read(desk: _HelperScreen) -> None:
    desk.faults.refuses = True
    desk.faults.blind = True
    _status, answer = _ask("/move", {"x": 300, "y": 400})
    assert answer["error"] == "the system refused to move the pointer to (300, 400); the pointer position is not available to this process"


@pytest.mark.parametrize("early", [1, helper_server.SETTLE_LOOKS])
def test_the_helper_waits_for_a_pointer_still_read_at_the_point_before(desk: _HelperScreen, early: int) -> None:
    """Measured on the host for #721: a look straight after the move can show the earlier point for a frame."""
    desk.faults.early = early
    _status, answer = _ask("/click", {"x": 300, "y": 400})
    assert answer["ok"] is True
    assert desk.seen.slept == [helper_server.SETTLE_PAUSE_S] * early + [0.03]
    assert desk.seen.presses == [(LEFT[0], (300, 400)), (LEFT[1], (300, 400))]


def test_the_helper_gives_up_on_a_pointer_still_elsewhere_after_all_the_looks(desk: _HelperScreen) -> None:
    desk.faults.early = helper_server.SETTLE_LOOKS + 1
    _status, answer = _ask("/click", {"x": 300, "y": 400})
    assert answer["ok"] is False
    assert answer["error"] == "the pointer is at (5, 5), not at (300, 400); nothing was pressed"
    assert desk.seen.presses == []


def test_the_helper_does_not_press_when_it_cannot_read_the_pointer(desk: _HelperScreen) -> None:
    desk.faults.blind = True
    _status, answer = _ask("/click", {"x": 300, "y": 400})
    assert answer["ok"] is False
    assert answer["error"] == "the pointer position is not available to this process; nothing was pressed"
    assert desk.seen.presses == []


@pytest.mark.parametrize("hand", [(301, 400), (300, 401)])
def test_the_helper_does_not_press_when_the_pointer_left_during_the_pause_before_the_press(
    desk: _HelperScreen, hand: tuple[int, int],
) -> None:
    """One pixel aside or one pixel down: the comparison is exact, as measured for #721."""
    desk.faults.hand = hand
    _status, answer = _ask("/click", {"x": 300, "y": 400})
    assert answer["ok"] is False
    assert answer["error"] == f"the pointer is at ({hand[0]}, {hand[1]}), not at (300, 400); nothing was pressed"
    assert desk.seen.presses == []
    assert desk.seen.slept == [0.03]


def test_the_helper_does_not_make_the_second_click_when_the_pointer_left_between_the_two(desk: _HelperScreen) -> None:
    desk.faults.hand, desk.faults.hand_on = (301, 400), 1
    _status, answer = _ask("/click", {"x": 300, "y": 400, "double": True})
    assert answer == {
        "ok": False, "action": "click", "x": 300, "y": 400, "button": "left", "double": True, "clicks": 1,
        "error": "the pointer is at (301, 400), not at (300, 400); one click was made, the second was not",
    }
    assert desk.seen.presses == [(LEFT[0], (300, 400)), (LEFT[1], (300, 400))]


def test_the_helper_says_one_click_was_made_when_it_cannot_read_the_pointer_between_the_two(desk: _HelperScreen) -> None:
    desk.faults.blind_on = 1
    _status, answer = _ask("/click", {"x": 300, "y": 400, "double": True})
    assert answer["clicks"] == 1
    assert answer["error"] == "the pointer position is not available to this process; one click was made, the second was not"
    assert len(desk.seen.presses) == 2


# --- the helper: move ----------------------------------------------------------------------------------------------


def test_the_helper_moves_the_pointer_and_presses_nothing(desk: _HelperScreen) -> None:
    status, answer = _ask("/move", {"x": 300, "y": 400})
    assert (status, answer) == (200, {"ok": True, "action": "move", "x": 300, "y": 400})
    assert (desk.at, desk.seen.presses, desk.seen.slept) == ((300, 400), [], [])


def test_the_helper_refuses_a_move_outside_the_screen_and_moves_nothing(desk: _HelperScreen) -> None:
    _status, answer = _ask("/move", {"x": 3060, "y": 50})
    refusal = "the point (3060, 50) is on no screen; the pointer was not moved"
    assert answer == {"ok": False, "action": "move", "x": 3060, "y": 50, "error": refusal}
    assert (desk.at, desk.seen.asked) == ((5, 5), [])


def test_the_helper_says_where_the_pointer_is_when_a_program_keeps_it_from_the_point(desk: _HelperScreen) -> None:
    desk.clip = (351, 385, 790, 724)
    _status, answer = _ask("/move", {"x": 1531, "y": 545})
    refusal = "the pointer is at (790, 545), not at (1531, 545)"
    assert answer == {"ok": False, "action": "move", "x": 1531, "y": 545, "error": refusal}


def test_the_helper_waits_for_an_early_look_on_a_move_too(desk: _HelperScreen) -> None:
    desk.faults.early = 2
    _status, answer = _ask("/move", {"x": 300, "y": 400})
    assert answer["ok"] is True
    assert desk.seen.slept == [helper_server.SETTLE_PAUSE_S] * 2


def test_the_helper_looks_as_often_and_as_far_apart_as_the_bridge_does() -> None:
    """The helper cannot import `windows_pointer`; the two numbers are written twice and must stay the same."""
    assert (helper_server.SETTLE_LOOKS, helper_server.SETTLE_PAUSE_S) == (windows_pointer.SETTLE_LOOKS, windows_pointer.SETTLE_PAUSE_S)
    assert helper_server.MONITOR_DEFAULTTONULL == windows_pointer.MONITOR_DEFAULTTONULL


# --- the sequence driver --------------------------------------------------------------------------------------------


@pytest.fixture(name="stage")
def _stage(monkeypatch: pytest.MonkeyPatch) -> _DriverScreen:
    """A stand-in screen for a driver made in the test; the looks of `put_pointer` sleep on the screen's clock."""
    screen = _DriverScreen()
    monkeypatch.setattr(windows_pointer.time, "sleep", screen.sleep)
    return screen


def test_the_driver_puts_the_cursor_on_the_point(stage: _DriverScreen) -> None:
    windows_input.WindowsInputDriver(stage).move_to(1208, 976)
    assert (stage.at, stage.seen.asked, stage.seen.presses) == ((1208, 976), [(1208, 976)], [])


def test_the_driver_sets_the_cursor_under_the_lock_a_relative_move_holds(stage: _DriverScreen, monkeypatch: pytest.MonkeyPatch) -> None:
    """A relative move reads the cursor and writes it back under `_CURSOR`; an absolute move between the two would lose the delta."""
    held = []
    set_cursor = stage.SetCursorPos
    monkeypatch.setattr(stage, "SetCursorPos", lambda x, y: held.append(windows_input._CURSOR.locked()) or set_cursor(x, y))
    windows_input.WindowsInputDriver(stage).move_to(300, 400)
    assert (held, stage.at) == ([True], (300, 400))
    assert not windows_input._CURSOR.locked()


def test_the_driver_refuses_a_point_outside_the_screen_and_moves_nothing(stage: _DriverScreen) -> None:
    driver = windows_input.WindowsInputDriver(stage)
    with pytest.raises(StepRefused, match=r"^the point \(3060, 50\) is on no screen; the cursor was not moved$"):
        driver.move_to(3060, 50)
    assert (stage.at, stage.seen.asked) == ((5, 5), [])


def test_the_driver_says_where_the_cursor_is_when_a_program_keeps_it_from_the_point(stage: _DriverScreen) -> None:
    stage.clip = (351, 385, 790, 724)
    driver = windows_input.WindowsInputDriver(stage)
    with pytest.raises(OSError, match=r"^the pointer is at \(790, 545\), not at \(1531, 545\)$"):
        driver.move_to(1531, 545)


def test_the_driver_waits_for_a_cursor_still_read_at_the_point_before(stage: _DriverScreen) -> None:
    stage.faults.early = 3
    windows_input.WindowsInputDriver(stage).move_to(300, 400)
    assert stage.seen.slept == [windows_pointer.SETTLE_PAUSE_S] * 3


def test_the_driver_says_so_when_the_system_refuses_the_move(stage: _DriverScreen) -> None:
    stage.faults.refuses = True
    driver = windows_input.WindowsInputDriver(stage)
    with pytest.raises(OSError, match=r"^the system refused to move the pointer to \(10, 20\); it is at \(5, 5\)$"):
        driver.move_to(10, 20)


@pytest.mark.parametrize(("clip", "asked", "error", "message"), [
    ((351, 385, 790, 724), (1531, 545), "input_failed", "the pointer is at (790, 545), not at (1531, 545)"),
    # The caller's mistake, not a failure of the system: the route answers it with 400 (review of #746).
    (None, (3060, 50), "step_refused", "the point (3060, 50) is on no screen; the cursor was not moved"),
])
def test_a_sequence_stops_at_a_move_that_did_not_arrive_and_presses_nothing(
    stage: _DriverScreen, clip: tuple | None, asked: tuple[int, int], error: str, message: str,
) -> None:
    """Measured for the issue: `move_to` then `click` pressed on the edge of the clip, or of the screen, with no error."""
    stage.clip = clip
    steps = [{"do": "move_to", "x": asked[0], "y": asked[1]}, {"do": "click", "button": "left"}]
    result, _driver, _clock = run(steps, windows_input.WindowsInputDriver(stage), clock=Clock(), guard=Guard("Game"))
    assert (result["ok"], result["error"], result["message"]) == (False, error, message)
    assert (result["steps_done"], result["steps_total"]) == (0, 2)
    assert stage.seen.presses == []


def test_a_sequence_clicks_after_a_move_that_arrived(stage: _DriverScreen) -> None:
    steps = [{"do": "move_to", "x": 300, "y": 400}, {"do": "click", "button": "left"}]
    result, _driver, _clock = run(steps, windows_input.WindowsInputDriver(stage), clock=Clock(), guard=Guard("Game"))
    assert (result["ok"], result["steps_done"]) == (True, 2)
    assert stage.seen.presses == [(LEFT[0], (300, 400)), (LEFT[1], (300, 400))]


def test_a_relative_move_arrives_by_the_delta(stage: _DriverScreen) -> None:
    stage.at = (100, 100)
    windows_input.WindowsInputDriver(stage).shift_cursor(10, -5)
    assert stage.at == (110, 95)


def test_a_relative_move_off_the_screen_is_the_callers_mistake_and_moves_nothing(stage: _DriverScreen) -> None:
    """It used to stop at the edge and answer ok with the delta asked for."""
    stage.at = (2550, 100)
    driver = windows_input.WindowsInputDriver(stage)
    with pytest.raises(windows_pointer.PointNotOnScreen, match=r"^the point \(2570, 100\) is on no screen$"):
        driver.shift_cursor(20, 0)
    assert (stage.at, stage.seen.asked) == ((2550, 100), [])
    assert not windows_input._CURSOR.locked()


def test_a_relative_move_a_program_cut_short_is_an_error_that_names_both_points(stage: _DriverScreen) -> None:
    stage.at = (780, 500)
    stage.clip = (351, 385, 790, 724)
    driver = windows_input.WindowsInputDriver(stage)
    with pytest.raises(OSError, match=r"^the pointer is at \(790, 500\), not at \(800, 500\)$"):
        driver.shift_cursor(20, 0)
    assert not windows_input._CURSOR.locked()

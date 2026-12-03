"""A path the filesystem refuses for its length is a 400, not a 500 (#650)."""
# Found by the fuzzing gate (#258) on a pull request that did not touch files:
# `GET /v1/download?path=<256 bytes>` answered 500 with `OSError: [Errno 36]
# File name too long`. `Path.exists()` answers False for a path that is not
# there and raises for one that cannot be there.
#
# Four shapes, each measured against the validators before the change:
#
# * a last component one byte over the limit of a file name;
# * a directory component over that limit;
# * a long name under a parent that does not exist yet -- the filesystem says
#   "not found" there, so create and upload accepted the path and failed later;
# * a path whose components are all short and whose whole length is over the
#   limit of a path.
from __future__ import annotations

import asyncio
import errno
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import quote

import pytest

from arena.files import sandbox
from arena.files.sandbox import TOO_LONG_ERROR, resolve_home_path
from arena.resources import mission_identifier
from arena.resources.mission_identifier import NAME_MAX_UNITS
from tests._live_bridge import auth_header, error_type_of, json_payload, running_client

TOKEN = "t" * 43

ONE_OVER = "a" * (NAME_MAX_UNITS + 1)
AT_THE_LIMIT = "a" * NAME_MAX_UNITS
# 5 600 characters in components of two: over the path limit of Linux (4 096),
# macOS (1 024) and of Windows without long paths, and under the 8 190 bytes
# aiohttp allows a request line.
DEEP = "ab/" * 1866 + "f"

TOO_LONG = {
    "last component": ONE_OVER,
    "directory component": ONE_OVER + "/f.txt",
    "under a missing parent": "missing-650/" + ONE_OVER,
    "whole path": DEEP,
}

# Method, route, and what the body holds besides the path. A route that has
# `{path}` takes the path in the query; the others take it in the body.
PATH_ENDPOINTS = (
    ("PATCH", "/v1/fs/edit", {"find": "a", "replace": "b"}),
    ("POST", "/v1/fs/view", {}),
    ("POST", "/v1/fs/create", {"content": "x"}),
    ("POST", "/v1/upload?path={path}", {"content": "x"}),
    ("GET", "/v1/download?path={path}", None),
    # The watch goes through the same check. It answered 4xx before this
    # change too ("watch path is not usable (OSError)", and 404 for a long name
    # under a missing parent); it now gives the same answer as the others.
    ("POST", "/v1/watch/files", {}),
)
ROUTES = [route for _, route, _ in PATH_ENDPOINTS]
# On Windows this path is not refused for its length (the run of `76185e98`),
# and create and upload then fail on the 1 866 directories to make: #662.
ONE_LIMIT_FOR_A_PATH = pytest.mark.skipif(os.name == "nt", reason="the path limit of Windows depends on a host setting")
SHAPES = [pytest.param(shape, marks=ONE_LIMIT_FOR_A_PATH) if shape == "whole path" else shape for shape in TOO_LONG]


def _body(route: str, fields: dict | None, path: str) -> dict | None:
    if fields is None or "{path}" in route:
        return fields
    return {"path": path, **fields}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("endpoint", PATH_ENDPOINTS, ids=ROUTES)
def test_a_path_that_is_too_long_is_a_4xx(tmp_path: Path, endpoint: tuple, shape: str) -> None:
    """Every route that takes a path refuses it, and says nothing of the machinery."""
    method, route, fields = endpoint
    path = TOO_LONG[shape]
    address = route.replace("{path}", quote(path, safe="/"))
    asyncio.run(_is_refused(tmp_path, method, address, _body(route, fields, path)))


async def _is_refused(tmp_path: Path, method: str, route: str, body: dict | None) -> None:
    async with running_client(tmp_path, TOKEN) as client:
        response = await client.request(method, route, headers=auth_header(TOKEN), json=body)
        payload = await json_payload(response)

    assert response.status < 500, payload
    assert payload["ok"] is False
    assert error_type_of(payload) is None, payload
    assert "File name too long" not in str(payload), payload
    if os.name != "nt":  # the limits of Windows are counted otherwise; there only "not a 5xx" is claimed
        assert (response.status, payload["error"]) == (400, TOO_LONG_ERROR)


def test_the_refusal_says_what_is_wrong() -> None:
    """The wording is all the caller gets to correct the request by, so it is pinned."""
    assert TOO_LONG_ERROR == "path is not a usable path (a name in it, or the whole path, is too long)"


def _resolved(home: Path, target: str) -> tuple:
    """What the resolver says about `target` with `home` as the only root."""
    return resolve_home_path(target, root=home, home=home)


@pytest.mark.parametrize("shape", ["last component", "directory component", "under a missing parent"])
def test_a_name_over_the_limit_is_refused_with_the_reason(tmp_path: Path, shape: str) -> None:
    """Also under a parent that is not there, where the filesystem itself would only say "not found"."""
    assert _resolved(tmp_path, TOO_LONG[shape]) == (None, TOO_LONG_ERROR, 400)


def test_a_name_at_the_limit_is_a_path_like_any_other(tmp_path: Path) -> None:
    """One unit fewer is a name the filesystem takes, and the resolver takes it."""
    assert _resolved(tmp_path, AT_THE_LIMIT) == (tmp_path / AT_THE_LIMIT, None, 200)


# --- the filesystem is asked, not a count (review of #660) -----------------
#
# The first version counted 255 bytes a name. That refused names the
# filesystem takes: 200 bytes that are not text are 200 bytes on disk and 600
# in the count. Which names a host takes is the host's to say, so each test
# below first asks the filesystem and then expects the resolver to agree.
NAMES = {
    "ascii 255": "a" * 255,
    "ascii 256": "a" * 256,
    "two-byte letters, 128": "\u00e9" * 128,
    "cjk 85, 255 bytes": "\u4e2d" * 85,
    "cjk 86, 258 bytes": "\u4e2d" * 86,
    "cjk 100": "\u4e2d" * 100,
    "emoji 63, 252 bytes": "\U0001f600" * 63,
    "emoji 64, 256 bytes": "\U0001f600" * 64,
    "bytes that are not text, 200": "\udc80" * 200,
    "bytes that are not text, 255": "\udc80" * 255,
    "bytes that are not text, 256": "\udc80" * 256,
}
COUNTED_ON_WINDOWS = pytest.mark.skipif(os.name == "nt", reason="on Windows the names are counted, not asked about")
NEEDS_LINKS = pytest.mark.skipif(os.name == "nt", reason="making a link needs a privilege on Windows")
REFUSED = (None, TOO_LONG_ERROR, 400)


def _the_filesystem_refuses(directory: Path, name: str) -> bool:
    """Whether this host refuses to make a file of this name for its length; other refusals skip the test."""
    probe = directory / "asked-650"
    probe.mkdir()
    try:
        (probe / name).write_bytes(b"")
    except OSError as exc:
        if exc.errno != errno.ENAMETOOLONG:
            pytest.skip(f"this filesystem refuses the name for another reason: errno {exc.errno} ({exc.strerror})")
        return True
    return False


@COUNTED_ON_WINDOWS
@pytest.mark.parametrize("label", list(NAMES))
def test_the_resolver_refuses_the_names_the_filesystem_refuses_and_no_others(tmp_path: Path, label: str) -> None:
    name = NAMES[label]
    refused = _the_filesystem_refuses(tmp_path, name)

    # The message of a failure names the place, not the name: a name of bytes
    # that are not text, printed as it is, is output that is not UTF-8, and
    # mutmut 2.5.1 stops reading there and never ends (measured on this file).
    places = {"alone": name, "under a missing directory": "missing-650/" + name}
    places["a directory under a missing one"] = "missing-650/deeper/" + name + "/f.txt"
    for place, target in places.items():
        assert _resolved(tmp_path, target) == (REFUSED if refused else (tmp_path / target, None, 200)), place


# `_component_units` is the count mission names are checked with (#286); the
# first version of this change used it for paths. Asked in the review: is its
# unit the unit of macOS? This says what the host of the run says.
@COUNTED_ON_WINDOWS
@pytest.mark.parametrize("label", [label for label in NAMES if "not text" not in label])
def test_what_the_count_of_mission_names_says_about_this_filesystem(tmp_path: Path, label: str) -> None:
    name = NAMES[label]
    refused = _the_filesystem_refuses(tmp_path, name)
    counted_as_too_long = mission_identifier._component_units(name) > NAME_MAX_UNITS

    if counted_as_too_long != refused:
        verdict = "refuses" if refused else "takes"
        pytest.xfail(f"measured: this filesystem {verdict} {label!r}; the count for mission names says the opposite")


def test_the_names_are_asked_about_in_the_nearest_directory_that_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every question to the filesystem, in order: the path, its parents up to one that exists, each name there."""
    there = tmp_path / "there"
    there.mkdir()
    asked: list[Path] = []
    lstat = os.lstat

    def recording(path: Path) -> os.stat_result:
        asked.append(path)
        return lstat(path)

    monkeypatch.setattr(sandbox.os, "lstat", recording)

    assert sandbox._too_long_for_the_filesystem(there / "m1" / "m2" / "f") is False
    up = [there / "m1" / "m2" / "f", there / "m1" / "m2", there / "m1", there]
    assert asked == [*up, there / "m1", there / "m2", there / "f"]


def test_a_path_that_is_there_is_asked_about_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Path] = []
    lstat = os.lstat

    def recording(path: Path) -> os.stat_result:
        asked.append(path)
        return lstat(path)

    monkeypatch.setattr(sandbox.os, "lstat", recording)

    assert sandbox._too_long_for_the_filesystem(tmp_path) is False
    assert asked == [tmp_path]


def test_a_filesystem_that_knows_no_directory_at_all_still_gets_an_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The walk up has an end whatever `lstat` says on the way."""
    def nothing_is_there(path: Path) -> None:
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(path))

    monkeypatch.setattr(sandbox.os, "lstat", nothing_is_there)

    assert sandbox._too_long_for_the_filesystem(tmp_path / "a" / "b") is False
    assert sandbox._too_long_for_the_filesystem(Path("only-a-name-650")) is False


def test_what_lstat_says_is_read_as_its_errno(tmp_path: Path) -> None:
    assert sandbox._lstat_errno(tmp_path) is None
    assert sandbox._lstat_errno(tmp_path / "absent-650") == errno.ENOENT


@NEEDS_LINKS
def test_a_path_that_a_link_makes_long_is_refused_though_it_resolves_to_a_short_one(tmp_path: Path) -> None:
    """The path as asked is what the later checks hand to the filesystem, so it is asked about too."""
    os.symlink(".", tmp_path / "s")
    around = "s/" * 2100 + "f.txt"

    assert (tmp_path / around).resolve() == tmp_path / "f.txt"
    assert _resolved(tmp_path, around) == REFUSED


# A link inside the root to a name that is too long: `lstat` of the link is
# fine, and following it is what raised in the validators (review of #660;
# over HTTP download, view, edit and create answered 500).
LINK_TARGETS = {"a long name": "b" * 300, "a long name under a missing parent": "missing-650/" + "b" * 300}


@NEEDS_LINKS
@pytest.mark.parametrize("leads_to", list(LINK_TARGETS))
def test_a_link_to_a_name_that_is_too_long_is_refused(tmp_path: Path, leads_to: str) -> None:
    os.symlink(LINK_TARGETS[leads_to], tmp_path / "link-650")

    assert _resolved(tmp_path, "link-650") == REFUSED


@NEEDS_LINKS
def test_a_link_to_a_usable_name_is_a_path_like_any_other(tmp_path: Path) -> None:
    (tmp_path / "present-650.txt").write_text("x", encoding="utf-8")
    os.symlink("present-650.txt", tmp_path / "to-a-file-650")
    os.symlink("absent-650.txt", tmp_path / "to-nothing-650")

    assert _resolved(tmp_path, "to-a-file-650") == (tmp_path / "to-a-file-650", None, 200)
    assert _resolved(tmp_path, "to-nothing-650") == (tmp_path / "to-nothing-650", None, 200)


@NEEDS_LINKS
@pytest.mark.parametrize("endpoint", PATH_ENDPOINTS, ids=ROUTES)
def test_a_link_to_a_name_that_is_too_long_is_a_400_on_every_route(tmp_path: Path, endpoint: tuple) -> None:
    method, route, fields = endpoint
    body = _body(route, fields, "link-650")
    asyncio.run(_link_is_refused(tmp_path, method, route.replace("{path}", "link-650"), body))


async def _link_is_refused(tmp_path: Path, method: str, route: str, body: dict | None) -> None:
    async with running_client(tmp_path, TOKEN) as client:
        os.symlink("b" * 300, tmp_path / "link-650")
        response = await client.request(method, route, headers=auth_header(TOKEN), json=body)
        payload = await json_payload(response)

    assert (response.status, payload) == (400, {"ok": False, "error": TOO_LONG_ERROR})


# --- a path that is off-limits is not asked about (review of #660) ---------
#
# Under `.ssh` every route refuses with 403 whatever is there. Asked about its
# length, such a path was "too long" with nothing in the way and "not a
# directory" with a file in the way, so 400 or 403 told a caller whether
# `.ssh/known_hosts` is a file. Measured on `bbc9ac74`, on all six routes.
IN_THE_WAY = ("nothing", "a file", "a directory")
OFF_LIMITS = ".ssh/known_hosts/" + ONE_OVER


def _put_in_the_way(home: Path, what: str) -> None:
    (home / ".ssh").mkdir()
    if what == "a file":
        (home / ".ssh" / "known_hosts").write_bytes(b"")
    if what == "a directory":
        (home / ".ssh" / "known_hosts").mkdir()


@pytest.mark.parametrize("what", IN_THE_WAY)
def test_a_path_that_is_off_limits_is_not_refused_for_its_length(tmp_path: Path, what: str) -> None:
    """It is handed on as it was before the length was looked at; the sensitivity check refuses it."""
    _put_in_the_way(tmp_path, what)

    assert _resolved(tmp_path, OFF_LIMITS) == (tmp_path / OFF_LIMITS, None, 200)


@pytest.mark.parametrize("error", [OSError("gone"), RuntimeError("symlink loop")])
def test_a_path_that_cannot_be_examined_for_sensitivity_is_still_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Whether it is off-limits is then for the sensitivity check to fail on; here it is not."""
    def cannot_examine(path: Path, base: Path) -> None:
        raise error

    monkeypatch.setattr(sandbox, "_off_limits_as", cannot_examine)

    assert sandbox._is_off_limits(tmp_path / "f.txt") is False
    assert _resolved(tmp_path, ONE_OVER) == REFUSED
    assert _resolved(tmp_path, "f.txt") == (tmp_path / "f.txt", None, 200)


async def _answer_with_in_the_way(home: Path, what: str, request: tuple) -> tuple:
    method, route, body = request
    _put_in_the_way(home, what)
    async with running_client(home, TOKEN) as client:
        response = await client.request(method, route, headers=auth_header(TOKEN), json=body)
        return response.status, await json_payload(response)


@pytest.mark.parametrize("endpoint", PATH_ENDPOINTS, ids=ROUTES)
def test_the_answer_for_an_off_limits_path_does_not_say_what_is_there(tmp_path: Path, endpoint: tuple) -> None:
    method, route, fields = endpoint
    request = (method, route.replace("{path}", OFF_LIMITS), _body(route, fields, OFF_LIMITS))
    answers = []
    for number, what in enumerate(IN_THE_WAY):
        home = tmp_path / str(number)
        home.mkdir()
        answers.append(asyncio.run(_answer_with_in_the_way(home, what, request)))

    status, payload = answers[0]
    assert answers == [answers[0]] * 3
    refusal = payload["error"].split(" ", 1)[1]
    assert (status, payload["ok"], refusal) == (403, False, "files under .ssh/ is not allowed")


# --- Windows: the names are counted ----------------------------------------
#
# NTFS takes 255 UTF-16 units a name, and does not answer ENAMETOOLONG for a
# longer one. The count is a function of the path alone, so it runs anywhere.

@pytest.fixture(name="counting_as_windows")
def _counting_as_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "_on_windows", lambda: True)
    monkeypatch.setattr(mission_identifier, "_on_windows", lambda: True)


@pytest.mark.usefixtures("counting_as_windows")
def test_on_windows_a_name_is_counted_in_utf16_units() -> None:
    at_the_limit = "\U0001f600" * 127 + "x"
    one_over = "\U0001f600" * 128

    assert sandbox._a_name_is_over_the_count(PureWindowsPath("C:/dir") / at_the_limit / "f.txt") is False
    assert sandbox._a_name_is_over_the_count(PureWindowsPath("C:/dir") / one_over / "f.txt") is True
    assert sandbox._a_name_is_over_the_count(PureWindowsPath("C:/") / one_over) is True


@pytest.mark.usefixtures("counting_as_windows")
def test_the_server_and_share_of_a_unc_path_are_not_a_name() -> None:
    anchor = "//" + "s" * 200 + "/" + "h" * 80

    assert len(PureWindowsPath(anchor + "/f.txt").anchor) > NAME_MAX_UNITS
    assert sandbox._a_name_is_over_the_count(PureWindowsPath(anchor + "/f.txt")) is False
    assert sandbox._a_name_is_over_the_count(PureWindowsPath(anchor + "/" + ONE_OVER)) is True


def test_a_path_with_no_anchor_has_its_first_name_counted() -> None:
    assert sandbox._a_name_is_over_the_count(PurePosixPath(ONE_OVER) / "f.txt") is True
    assert sandbox._a_name_is_over_the_count(PurePosixPath(AT_THE_LIMIT) / "f.txt") is False
    assert sandbox._a_name_is_over_the_count(PurePosixPath("/") / ONE_OVER) is True


def test_the_count_refuses_on_windows_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With a filesystem that refuses nothing, only the count is left; off Windows it is not asked."""
    monkeypatch.setattr(sandbox.os, "lstat", lambda path: None)
    monkeypatch.setattr(sandbox, "_on_windows", lambda: False)
    assert sandbox._too_long_for_the_filesystem(tmp_path / ONE_OVER) is False

    monkeypatch.setattr(sandbox, "_on_windows", lambda: True)
    assert sandbox._too_long_for_the_filesystem(tmp_path / ONE_OVER) is True
    assert sandbox._too_long_for_the_filesystem(tmp_path / AT_THE_LIMIT) is False


@ONE_LIMIT_FOR_A_PATH
def test_a_whole_path_over_the_limit_is_refused_by_asking_the_filesystem(tmp_path: Path) -> None:
    """No component is long; only `lstat` knows that the path is."""
    assert max(len(part) for part in Path(DEEP).parts) == 2

    assert _resolved(tmp_path, DEEP) == (None, TOO_LONG_ERROR, 400)


def test_a_path_that_is_not_there_is_still_a_path(tmp_path: Path) -> None:
    """A path that is not found is not one that is too long: the checks after the resolver answer it."""
    assert _resolved(tmp_path, "absent-650.txt") == (tmp_path / "absent-650.txt", None, 200)


def test_a_file_that_is_there_is_still_a_path(tmp_path: Path) -> None:
    """The question to the filesystem succeeds and refuses nothing."""
    (tmp_path / "present-650.txt").write_text("x", encoding="utf-8")

    assert _resolved(tmp_path, "present-650.txt") == (tmp_path / "present-650.txt", None, 200)


def test_only_the_length_is_refused_here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A path that may not be looked at goes on to the checks that decide about it."""
    def no_permission(_path: object) -> None:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(sandbox.os, "lstat", no_permission)

    assert _resolved(tmp_path, "guarded-650.txt") == (tmp_path / "guarded-650.txt", None, 200)


def test_the_filesystem_saying_too_long_is_enough(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever the limit on this host is, its refusal by that name is the answer."""
    def too_long(_path: object) -> None:
        raise OSError(errno.ENAMETOOLONG, "File name too long")

    monkeypatch.setattr(sandbox.os, "lstat", too_long)

    assert _resolved(tmp_path, "short-650.txt") == (None, TOO_LONG_ERROR, 400)

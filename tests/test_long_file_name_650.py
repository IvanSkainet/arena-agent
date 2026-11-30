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
from pathlib import Path
from urllib.parse import quote

import pytest

from arena.files import sandbox
from arena.files.sandbox import TOO_LONG_ERROR, resolve_home_path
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
    """The components are measured, so the answer does not wait for the filesystem."""
    assert _resolved(tmp_path, TOO_LONG[shape]) == (None, TOO_LONG_ERROR, 400)


def test_a_name_at_the_limit_is_a_path_like_any_other(tmp_path: Path) -> None:
    """One unit fewer is a name the filesystem takes, and the resolver takes it."""
    assert _resolved(tmp_path, AT_THE_LIMIT) == (tmp_path / AT_THE_LIMIT, None, 200)


@pytest.mark.skipif(os.name == "nt", reason="NTFS counts UTF-16 units: 128 of them is a short name there")
def test_the_limit_is_counted_in_bytes_where_the_filesystem_counts_bytes(tmp_path: Path) -> None:
    """128 characters of two bytes each are 256 bytes, one over."""
    wide = "\u00e9" * 128

    assert _resolved(tmp_path, wide) == (None, TOO_LONG_ERROR, 400)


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

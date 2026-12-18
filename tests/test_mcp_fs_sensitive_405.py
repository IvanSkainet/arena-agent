"""The MCP ``fs.*`` tools refuse what the REST routes and the standalone server refuse (#405).

Before the fix the bridge's MCP file tools compared the name the caller sent
with ``SENSITIVE_FILE_BASENAMES`` and nothing else, so two kinds of path got
through: a file with an ordinary name inside a credential directory, and a
link with an ordinary name that points at a listed file.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest

from arena.mcp import fs_policy, standalone_tools
from arena.mcp.tool_fs import handle_fs_tool
from arena.mcp.tool_fs_search import handle_fs_search_tool
from arena.mcp.tool_fs_tree_diff import handle_fs_tree_diff_tool
from arena.util import under_root

PRIVATE = "private-line"

CREDENTIAL_FILES = (
    ".ssh/authorized_keys",
    ".aws/credentials",
    ".gnupg/pubring.kbx",
    ".docker/config.json",
    ".kube/config",
    ".config/gh/hosts.yml",
    ".config/git/credentials",
    ".mozilla/firefox/profile/logins.json",
    ".config/google-chrome/Default/Login Data",
    "work/.ssh/deploy_key.pub",
    "autonomy/posture.json",
)

ORDINARY_FILES = (
    "notes/ssh.txt",
    ".config/htop/htoprc",
    "projects/aws/readme.md",
    "ssh/known_hosts",
)

READERS = ("fs.read", "fs.view")
WRITERS = ("fs.write", "fs.write_base64", "fs.edit", "fs.create")


class _Ctx:
    """The one thing the handlers ask of the bridge: the real containment check."""

    @staticmethod
    def under_root(path: Path, root: Path) -> bool:
        return under_root(path, root)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home directory of our own, with credential files and ordinary ones in it."""
    root = (tmp_path / "home").resolve()
    for rel in CREDENTIAL_FILES + ORDINARY_FILES:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{PRIVATE} {rel}\n", encoding="utf-8")
    (root / ".env").write_text(f"{PRIVATE} .env\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: root))
    monkeypatch.setenv("ARENA_HOME", str(root / ".arena"))
    return root


def _link(link: Path, target: Path) -> None:
    """Make a symbolic link, or skip the test where the account may not."""
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symbolic links are not available here: {exc}")


def _arguments(tool: str, path: Path) -> dict:
    """Arguments that make ``tool`` do its work on ``path`` when nothing refuses."""
    if tool == "fs.write":
        return {"path": str(path), "content": "replaced"}
    if tool == "fs.write_base64":
        return {"path": str(path), "base64": base64.b64encode(b"replaced").decode()}
    if tool == "fs.edit":
        return {"path": str(path), "old_text": PRIVATE, "new_text": "replaced"}
    if tool == "fs.create":
        return {"path": str(path.with_name(path.name + ".new")), "content": "replaced"}
    return {"path": str(path)}


def _text(result: dict | None) -> str:
    assert result is not None
    return "".join(block.get("text", "") for block in result["content"])


def _refused(result: dict | None) -> bool:
    return bool(result and result.get("isError")) and _text(result).startswith("BLOCKED: ")


@pytest.mark.parametrize("rel", CREDENTIAL_FILES)
@pytest.mark.parametrize("tool", READERS)
def test_a_file_in_a_credential_directory_is_not_read(home: Path, tool: str, rel: str) -> None:
    result = handle_fs_tool(tool, _arguments(tool, home / rel), ctx=_Ctx())
    assert _refused(result), _text(result)
    assert PRIVATE not in _text(result)


@pytest.mark.parametrize("rel", CREDENTIAL_FILES)
@pytest.mark.parametrize("tool", WRITERS)
def test_a_file_in_a_credential_directory_is_not_written(home: Path, tool: str, rel: str) -> None:
    target = home / rel
    before = sorted(p.name for p in target.parent.iterdir())
    result = handle_fs_tool(tool, _arguments(tool, target), ctx=_Ctx())
    assert _refused(result), _text(result)
    assert target.read_text(encoding="utf-8") == f"{PRIVATE} {rel}\n"
    assert sorted(p.name for p in target.parent.iterdir()) == before


@pytest.mark.parametrize("rel", sorted({str(Path(rel).parent) for rel in CREDENTIAL_FILES}))
def test_a_credential_directory_is_not_listed(home: Path, rel: str) -> None:
    listed = handle_fs_tool("fs.list", {"path": str(home / rel)}, ctx=_Ctx())
    assert _refused(listed), _text(listed)
    tree = handle_fs_tree_diff_tool("fs.tree", {"path": str(home / rel)}, ctx=_Ctx())
    assert _refused(tree), _text(tree)


def test_the_refusal_names_the_directory_and_the_verb(home: Path) -> None:
    target = home / ".ssh" / "authorized_keys"
    assert _text(handle_fs_tool("fs.read", {"path": str(target)}, ctx=_Ctx())) == (
        "BLOCKED: accessing files under .ssh/ is not allowed"
    )
    assert _text(handle_fs_tool("fs.write", _arguments("fs.write", target), ctx=_Ctx())) == (
        "BLOCKED: writing files under .ssh/ is not allowed"
    )
    assert _text(handle_fs_tool("fs.edit", _arguments("fs.edit", target), ctx=_Ctx())) == (
        "BLOCKED: editing files under .ssh/ is not allowed"
    )


def test_the_refusals_that_existed_before_keep_their_words(home: Path) -> None:
    env = home / ".env"
    assert _text(handle_fs_tool("fs.read", {"path": str(env)}, ctx=_Ctx())) == (
        "BLOCKED: accessing .env is not allowed"
    )
    assert _text(handle_fs_tool("fs.write", _arguments("fs.write", env), ctx=_Ctx())) == (
        "BLOCKED: writing .env is not allowed"
    )
    assert _text(handle_fs_tool("fs.edit", _arguments("fs.edit", env), ctx=_Ctx())) == (
        "BLOCKED: editing .env is not allowed"
    )
    outside = handle_fs_tool("fs.read", {"path": str(home.parent / "elsewhere.txt")}, ctx=_Ctx())
    assert _text(outside) == "BLOCKED: path outside home directory"


@pytest.mark.parametrize("rel", ORDINARY_FILES)
def test_an_ordinary_file_next_to_them_still_works(home: Path, rel: str) -> None:
    target = home / rel
    read = handle_fs_tool("fs.read", {"path": str(target)}, ctx=_Ctx())
    assert not read.get("isError"), _text(read)
    assert PRIVATE in _text(read)
    written = handle_fs_tool("fs.write", _arguments("fs.write", target), ctx=_Ctx())
    assert not written.get("isError"), _text(written)
    assert target.read_text(encoding="utf-8") == "replaced"
    listed = handle_fs_tool("fs.list", {"path": str(target.parent)}, ctx=_Ctx())
    assert target.name in _text(listed)


@pytest.mark.parametrize("tool", READERS + ("fs.write", "fs.write_base64", "fs.edit"))
@pytest.mark.parametrize("target_rel", [".env", ".ssh/authorized_keys"])
def test_a_link_with_an_ordinary_name_does_not_open_a_listed_file(home: Path, tool: str, target_rel: str) -> None:
    target = home / target_rel
    link = home / "notes.txt"
    _link(link, target)
    result = handle_fs_tool(tool, _arguments(tool, link), ctx=_Ctx())
    assert _refused(result), _text(result)
    assert PRIVATE not in _text(result)
    assert target.read_text(encoding="utf-8") == f"{PRIVATE} {target_rel}\n"


def test_a_listed_name_is_refused_in_any_letter_case(home: Path) -> None:
    shouting = home / "backup" / ".ENV"
    shouting.parent.mkdir()
    shouting.write_text(PRIVATE, encoding="utf-8")
    result = handle_fs_tool("fs.read", {"path": str(shouting)}, ctx=_Ctx())
    assert _refused(result), _text(result)


@pytest.mark.parametrize("tool", ["fs.search", "fs.grep"])
def test_search_does_not_start_in_a_credential_directory(home: Path, tool: str) -> None:
    for rel in (".ssh", ".aws/credentials", ".config/gh"):
        result = handle_fs_search_tool(tool, {"path": str(home / rel), "pattern": PRIVATE}, ctx=_Ctx())
        assert _refused(result), _text(result)


@pytest.mark.parametrize("glob", ["", "*", "**/*", "*.json", "authorized_keys"])
def test_search_from_home_finds_ordinary_files_only(home: Path, glob: str) -> None:
    arguments = {"path": str(home), "pattern": PRIVATE, "max_results": 200}
    if glob:
        arguments["glob"] = glob
    text = _text(handle_fs_search_tool("fs.search", arguments, ctx=_Ctx()))
    for rel in CREDENTIAL_FILES + (".env",):
        assert f"{PRIVATE} {rel}" not in text, rel
    if glob in {"", "*", "**/*"}:
        assert f"{PRIVATE} notes/ssh.txt" in text


def test_search_does_not_follow_a_link_to_a_listed_file_or_out_of_home(home: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text(f"{PRIVATE} outside\n", encoding="utf-8")
    _link(home / "notes" / "env-copy.txt", home / ".env")
    _link(home / "notes" / "keys.txt", home / ".ssh" / "authorized_keys")
    _link(home / "notes" / "far.txt", outside)
    text = _text(handle_fs_search_tool("fs.search", {"path": str(home / "notes"), "pattern": PRIVATE}, ctx=_Ctx()))
    assert f"{PRIVATE} notes/ssh.txt" in text
    assert f"{PRIVATE} .env" not in text
    assert f"{PRIVATE} .ssh/authorized_keys" not in text
    assert f"{PRIVATE} outside" not in text


def test_search_goes_on_past_an_entry_that_cannot_be_resolved(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A link to itself makes `resolve()` raise on Python 3.11 and 3.12; here it is made to raise on any."""
    broken = home / "notes" / "a-loop"
    broken.write_text("x", encoding="utf-8")
    real_resolve = Path.resolve

    def resolve(self: Path, *args, **kwargs) -> Path:
        if self.name == "a-loop":
            raise RuntimeError(f"Symlink loop from {self!s}")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    for glob in ("", "*"):
        arguments = {"path": str(home / "notes"), "pattern": PRIVATE} | ({"glob": glob} if glob else {})
        result = handle_fs_search_tool("fs.search", arguments, ctx=_Ctx())
        assert not result.get("isError"), _text(result)
        assert f"{PRIVATE} notes/ssh.txt" in _text(result)


def test_closed_files_take_none_of_the_room_for_files_to_search(home: Path) -> None:
    for index in range(520):
        (home / "autonomy" / f"{index:04}.txt").write_text(f"{PRIVATE} closed\n", encoding="utf-8")
    text = _text(
        handle_fs_search_tool(
            "fs.search", {"path": str(home), "pattern": PRIVATE, "glob": "**/*.txt", "max_results": 200}, ctx=_Ctx()
        )
    )
    assert f"{PRIVATE} notes/ssh.txt" in text
    assert f"{PRIVATE} closed" not in text


def test_search_says_how_many_files_it_left_out(home: Path) -> None:
    (home / "notes" / "token.txt").write_text(f"{PRIVATE} token\n", encoding="utf-8")
    found = _text(handle_fs_search_tool("fs.search", {"path": str(home / "notes"), "pattern": PRIVATE}, ctx=_Ctx()))
    assert found.endswith("\n(1 file(s) were not searched: the sensitive-path rule closes them.)")
    nothing = _text(handle_fs_search_tool("fs.search", {"path": str(home / "notes"), "pattern": "absent"}, ctx=_Ctx()))
    assert nothing.startswith("No matches found for 'absent'")
    assert nothing.endswith("\n(1 file(s) were not searched: the sensitive-path rule closes them.)")
    whole = _text(handle_fs_search_tool("fs.search", {"path": str(home / "projects"), "pattern": PRIVATE}, ctx=_Ctx()))
    assert "not searched" not in whole


def test_a_match_is_reported_under_the_name_that_was_found(home: Path) -> None:
    _link(home / "notes" / "alias.txt", home / "projects" / "aws" / "readme.md")
    text = _text(handle_fs_search_tool("fs.search", {"path": str(home / "notes"), "pattern": "readme"}, ctx=_Ctx()))
    assert f"{home / 'notes' / 'alias.txt'}:1:  {PRIVATE} projects/aws/readme.md" in text


def test_the_path_that_is_checked_is_the_path_that_is_used(home: Path) -> None:
    """A link retargeted between two resolutions must not be judged by one target and opened by the other."""
    ordinary = home / "notes" / "ssh.txt"
    _link(home / "moving.txt", ordinary)
    assert fs_policy.refusal(home / "moving.txt") is None
    assert fs_policy.refusal(home / "moving.txt", resolved=home / ".env") == "accessing .env is not allowed"
    assert fs_policy.refusal(home / "moving.txt", resolved=home / ".ssh" / "authorized_keys") == (
        "accessing files under .ssh/ is not allowed"
    )
    assert fs_policy.refusal(home / ".env", resolved=ordinary) == "accessing .env is not allowed"


def test_a_tree_does_not_go_through_a_link_into_a_credential_directory_or_out_of_home(
    home: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "elsewhere.txt").write_text("x", encoding="utf-8")
    _link(home / "public", home / ".ssh")
    _link(home / "far", outside)
    text = _text(handle_fs_tree_diff_tool("fs.tree", {"path": str(home)}, ctx=_Ctx()))
    assert "public/  (closed: not listed)" in text
    assert "far/  (closed: not listed)" in text
    assert "autonomy/  (closed: not listed)" in text
    assert "authorized_keys" not in text
    assert "elsewhere.txt" not in text
    assert "posture.json" not in text
    assert "ssh.txt" in text


def test_diff_refuses_either_side(home: Path) -> None:
    ordinary = home / "notes" / "ssh.txt"
    secret = home / ".aws" / "credentials"
    for arguments in (
        {"path_a": str(secret), "path_b": str(ordinary)},
        {"path_a": str(ordinary), "path_b": str(secret)},
    ):
        result = handle_fs_tree_diff_tool("fs.diff", arguments, ctx=_Ctx())
        assert _refused(result), _text(result)
        assert PRIVATE not in _text(result)


def test_a_tree_from_home_still_shows_ordinary_directories(home: Path) -> None:
    text = _text(handle_fs_tree_diff_tool("fs.tree", {"path": str(home)}, ctx=_Ctx()))
    assert "notes/" in text
    assert "ssh.txt" in text


@pytest.mark.parametrize("rel", CREDENTIAL_FILES + ORDINARY_FILES + (".env",))
def test_the_bridge_and_the_standalone_server_give_the_same_verdict(home: Path, rel: str) -> None:
    target = home / rel
    try:
        standalone_tools._jail(str(target))
        standalone_refuses = False
    except standalone_tools.PathJailError:
        standalone_refuses = True
    bridge = handle_fs_tool("fs.read", {"path": str(target)}, ctx=_Ctx())
    assert _refused(bridge) is standalone_refuses
    assert standalone_refuses is (rel not in ORDINARY_FILES)

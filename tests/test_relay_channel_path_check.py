"""The directory of a channel is checked to be inside ``channels/`` after it is joined.

The name is checked first, by a regular expression. This second check does
not look at the name at all, so the place of a mailbox does not rest on that
expression alone. The name of a channel also comes from the arguments of the
MCP relay tools since #855.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from arena.relay import channels


def test_a_checked_name_gives_the_directory_it_always_gave(tmp_path):
    assert channels.channel_root(tmp_path, "bot") == tmp_path / channels.CHANNELS_DIR / "bot"
    assert channels.channel_root(tmp_path, "") == tmp_path
    assert channels.channel_root(tmp_path, "  Bot ") == tmp_path / channels.CHANNELS_DIR / "bot"


def test_the_root_is_used_as_it_was_spelled(tmp_path):
    spelled = tmp_path / "a" / ".." / "relay"
    found = channels.channel_root(spelled, "bot")
    assert found == spelled / channels.CHANNELS_DIR / "bot"
    assert isinstance(found, Path)


def test_a_root_through_a_link_and_two_dots_stays_the_directory_the_system_means(tmp_path):
    """`link/..` is for the system to read, not for this module to fold (CodeRabbit on #886).

    POSIX follows the link first, so `srv/link/..` is the parent of what the
    link points at. Windows folds `..` in the text before it looks at the
    disk, so there it is `srv`. Whichever the system means, a mailbox reached
    through the root as it was configured is where the other readers of that
    root look.
    """
    (tmp_path / "data" / "child").mkdir(parents=True)
    (tmp_path / "data" / "state").mkdir()
    (tmp_path / "srv" / "state").mkdir(parents=True)
    try:
        (tmp_path / "srv" / "link").symlink_to(tmp_path / "data" / "child", target_is_directory=True)
    except OSError:
        pytest.skip("this account cannot create symbolic links")
    root = tmp_path / "srv" / "link" / ".." / "state"
    meant, other = ("srv", "data") if os.name == "nt" else ("data", "srv")

    found = channels.channel_root(root, "bot")
    found.mkdir(parents=True)
    (found / "marker").write_text("here", encoding="utf-8")

    assert found == root / channels.CHANNELS_DIR / "bot"
    assert (tmp_path / meant / "state" / channels.CHANNELS_DIR / "bot" / "marker").read_text(encoding="utf-8") == "here"
    assert not (tmp_path / other / "state" / channels.CHANNELS_DIR).exists()
    assert channels.list_channels(root) == ["bot"]


@pytest.mark.parametrize("name", ["..", "../x", "../../etc", "a/../../x", ".", "", "x/..", os.sep + "etc"])
def test_a_name_that_leaves_channels_is_refused_whatever_let_it_through(tmp_path, name):
    with pytest.raises(ValueError, match="outside the channels of the relay"):
        channels._inside_channels(tmp_path, name)


@pytest.mark.parametrize("name", ["../x", "a/../../x"])
def test_the_check_holds_when_the_check_of_the_name_is_gone(tmp_path, monkeypatch, name):
    """What the second check is for: the first one changed, or was bypassed."""
    monkeypatch.setattr(channels, "_require_channel_name", lambda text: None)
    with pytest.raises(ValueError, match="outside the channels of the relay"):
        channels.channel_root(tmp_path, name)
    assert not list(tmp_path.iterdir())


def test_a_name_with_a_directory_in_it_stays_inside_and_is_not_refused_by_this_check(tmp_path):
    """This check is about the place, not about the form of the name; the form is the first check's."""
    assert channels._inside_channels(tmp_path, "a/b") == tmp_path / channels.CHANNELS_DIR / "a" / "b"
    with pytest.raises(ValueError, match="channel must be 1-32 characters"):
        channels.channel_root(tmp_path, "a/b")

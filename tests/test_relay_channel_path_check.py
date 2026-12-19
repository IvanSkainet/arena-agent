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


def test_a_root_that_is_written_with_dots_gives_the_same_directory(tmp_path):
    spelled = tmp_path / "a" / ".." / "relay"
    found = channels.channel_root(spelled, "bot")
    assert found == tmp_path / "relay" / channels.CHANNELS_DIR / "bot"
    assert isinstance(found, Path)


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

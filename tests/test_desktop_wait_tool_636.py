"""#636: what a model reads about `desktop.wait` changes only on purpose."""
from __future__ import annotations

import hashlib

import pytest

from arena.mcp.tool_desktop_wait import DESKTOP_WAIT_MCP_TOOLS


def test_there_is_one_tool_and_it_is_the_wait():
    assert [tool["name"] for tool in DESKTOP_WAIT_MCP_TOOLS] == ["desktop.wait"]


def test_the_description_changes_only_on_purpose():
    """After a deliberate change of the wording, record the new digest here."""
    (tool,) = DESKTOP_WAIT_MCP_TOOLS
    written = tool["description"].encode("utf-8")
    assert hashlib.sha256(written).hexdigest() == "f21ac56e4fdfa13bc2d905a7b76f7e16c778350ad3156c4d6232826c806504a5"


@pytest.mark.parametrize("phrase", ["running out of time is not an error", "At most 45 s per call"])
def test_the_description_says_what_a_caller_most_needs(phrase):
    (tool,) = DESKTOP_WAIT_MCP_TOOLS
    assert phrase in tool["description"]

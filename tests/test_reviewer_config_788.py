"""The reviewers' configuration stays valid and names things that exist (#788)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
CODERABBIT = REPO / ".coderabbit.yaml"
SOURCERY = REPO / "SOURCERY.md"

# CodeRabbit's V2 schema (https://coderabbit.ai/integrations/schema.v2.json,
# read 8 December 2026) refuses a key it does not know at every level, and a
# file it refuses gives no settings: the review falls back to the defaults.
# Only the levels this repository's file uses are listed.
KNOWN_KEYS = {
    "": {
        "chat",
        "code_generation",
        "early_access",
        "enable_free_tier",
        "inheritance",
        "issue_enrichment",
        "knowledge_base",
        "language",
        "reviews",
        "tone_instructions",
    },
    "reviews": {
        "auto_review",
        "high_level_summary_in_walkthrough",
        "in_progress_fortune",
        "path_filters",
        "path_instructions",
        "suggested_reviewers",
    },
    "reviews.auto_review": {
        "auto_incremental_review",
        "auto_pause_after_reviewed_commits",
        "drafts",
        "enabled",
    },
}
# The paths the rules in cubic.yaml name as product code.
PRODUCT_PATHS = ("arena/**", "unified_bridge.py", "scripts/**")
TONE_LIMIT = 250
INSTRUCTIONS_LIMIT = 20000
REPO_PATH = re.compile(r"(?<![\w/.-])((?:arena|scripts|tests|docs|\.github)/[\w./-]*\w)")


def _coderabbit() -> dict:
    data = yaml.safe_load(CODERABBIT.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _section(dotted: str) -> dict:
    node = _coderabbit()
    for key in filter(None, dotted.split(".")):
        node = node[key]
    return node


def _instructions() -> list[dict]:
    return _section("reviews")["path_instructions"]


def _matches_a_file(pattern: str) -> bool:
    return next(iter(REPO.glob(pattern)), None) is not None


@pytest.mark.parametrize("dotted", sorted(KNOWN_KEYS))
def test_coderabbit_uses_only_keys_its_schema_has(dotted: str) -> None:
    """A misspelled key makes CodeRabbit refuse the whole file."""
    assert set(_section(dotted)) <= KNOWN_KEYS[dotted]


def test_coderabbit_texts_fit_the_vendor_limits() -> None:
    """The schema gives the tone 250 characters and a path instruction 20000."""
    assert len(_coderabbit()["tone_instructions"]) <= TONE_LIMIT
    assert max(len(entry["instructions"]) for entry in _instructions()) <= INSTRUCTIONS_LIMIT


def test_only_the_opening_push_is_reviewed_automatically() -> None:
    """One review an hour: it is kept for the head that will be merged."""
    assert _section("reviews.auto_review") == {
        "enabled": True,
        "drafts": False,
        "auto_incremental_review": False,
        "auto_pause_after_reviewed_commits": 0,
    }


@pytest.mark.parametrize("pattern", _section("reviews")["path_filters"])
def test_a_path_filter_takes_files_out_and_matches_one(pattern: str) -> None:
    """A filter without "!" would limit the review to the files it matches."""
    assert pattern.startswith("!")
    assert _matches_a_file(pattern[1:])


@pytest.mark.parametrize("entry", _instructions(), ids=lambda entry: entry["path"])
def test_a_path_instruction_applies_to_a_file(entry: dict) -> None:
    """An instruction whose pattern matches nothing is never read."""
    assert set(entry) == {"path", "instructions"}
    assert _matches_a_file(entry["path"])


def test_the_product_criteria_cover_every_product_path() -> None:
    """The entry point and the scripts are reviewed by the same criteria as arena/."""
    by_path = {entry["path"]: entry["instructions"] for entry in _instructions()}
    assert [by_path.get(path) for path in PRODUCT_PATHS] == [by_path["arena/**"]] * len(PRODUCT_PATHS)


def _named_paths() -> list[str]:
    texts = [SOURCERY.read_text(encoding="utf-8")]
    texts += [entry["instructions"] for entry in _instructions()]
    return sorted({path for text in texts for path in REPO_PATH.findall(text)})


@pytest.mark.parametrize("path", _named_paths())
def test_a_path_the_instructions_name_exists(path: str) -> None:
    """A reviewer told about a file that has moved is told something false."""
    assert (REPO / path).exists()


def test_the_instructions_name_paths_at_all() -> None:
    """The check above is not empty."""
    assert "arena/input_helper/helper_server.py" in _named_paths()
    assert "scripts/action_runtime_ratchet.py" in _named_paths()

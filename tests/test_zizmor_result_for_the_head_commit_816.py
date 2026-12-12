"""The zizmor result of a pull request is stored for its head commit (#816)."""
# The `master` ruleset asks code scanning for a zizmor result on the pull request's
# test merge commit or on its head. GitHub makes a new test merge commit at every
# merge attempt, so a result stored for that commit is never the one the rule
# looks for, and the merge is refused: "Code scanning is waiting for results from
# zizmor". `github/codeql-action/upload-sarif`, which `zizmor-action` runs, stores
# the result for `refs/pull/N/head` and the head when the workflow has checked the
# head out. These tests pin that checkout.
from __future__ import annotations

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "zizmor.yml"
HEAD_OF_THE_PULL_REQUEST = "${{ github.event.pull_request.head.sha || github.sha }}"


def _steps() -> list[dict]:
    """Return the steps of the one job of the workflow."""
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert list(jobs) == ["zizmor"]
    return jobs["zizmor"]["steps"]


def test_the_checkout_names_the_head_of_the_pull_request() -> None:
    """Without `ref` the checkout takes the test merge commit, and the result is stored for it."""
    checkout = _steps()[0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["ref"] == HEAD_OF_THE_PULL_REQUEST
    assert checkout["with"]["persist-credentials"] is False


def test_zizmor_runs_after_the_checkout_and_uploads_its_result() -> None:
    """The result reaches code scanning only with `advanced-security` on, which is the default."""
    steps = _steps()
    assert [step["uses"].split("@")[0] for step in steps] == ["actions/checkout", "zizmorcore/zizmor-action"]
    assert (steps[1].get("with") or {}).get("advanced-security", True) is True

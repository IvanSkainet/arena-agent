"""Which events of the audit file `audit.digest` takes for recent ones (#764)."""
from __future__ import annotations

import datetime
import json

import pytest

from arena.observability.audit_enhanced import digest

_UTC = datetime.timezone.utc


def _digest_of(tmp_path, stamps):
    path = tmp_path / "audit.jsonl"
    events = [{"ts": stamp, "type": "exec_start", "cmd": "true"} for stamp in stamps]
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    return digest(path, minutes=60)


@pytest.mark.parametrize("stamp", ["not-a-time", "yesterday", "2026-13-45T00:00:00+00:00", "zz", "\ud83d"])
def test_a_timestamp_that_is_not_a_time_is_passed_over(tmp_path, stamp):
    # As text, `not-a-time` sorts after every ISO cutoff: compared as text, the event was a recent one.
    result = _digest_of(tmp_path, [stamp])

    assert (result["total"], result["skipped_lines"]) == (0, 1)


def _spellings(moment):
    """One moment written five ways: with three offsets, with `Z`, and with no offset (read as UTC)."""
    east = datetime.timezone(datetime.timedelta(hours=5))
    west = datetime.timezone(datetime.timedelta(hours=-5))
    return [
        moment.isoformat(),
        moment.astimezone(east).isoformat(),
        moment.astimezone(west).isoformat(),
        moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        moment.strftime("%Y-%m-%dT%H:%M:%S"),
    ]


def test_a_recent_time_is_recent_whatever_its_offset(tmp_path):
    # Written five hours west, the clock of ten minutes ago reads hours before the cutoff.
    ten_minutes_ago = datetime.datetime.now(_UTC) - datetime.timedelta(minutes=10)

    result = _digest_of(tmp_path, _spellings(ten_minutes_ago))

    assert (result["total"], result["skipped_lines"]) == (5, 0)


def test_an_old_time_is_old_whatever_its_offset(tmp_path):
    # Written five hours east, the clock of two hours ago reads hours after the cutoff.
    two_hours_ago = datetime.datetime.now(_UTC) - datetime.timedelta(hours=2)

    result = _digest_of(tmp_path, _spellings(two_hours_ago))

    assert (result["total"], result["skipped_lines"]) == (0, 0)

"""#784: a tunnel whose owner cannot be inspected is not a tunnel whose owner is gone."""
from __future__ import annotations

import logging
import os

import psutil
import pytest

from arena import process_identity
from arena.admin import cloudflared_orphans as orphans
from arena.process_identity import NoMarker
from tests.test_cloudflared_orphans_540 import PORT, FakeProc, Table, marked
from tests.test_process_identity_787 import FakeProc as FakeProcDirectory

OWNER = 4242


@pytest.fixture(name="table")
def _table(monkeypatch):
    monkeypatch.delenv(orphans.SWEEP_ENV, raising=False)
    table = Table()
    monkeypatch.setattr(orphans, "_start_order", table.start_order)
    return table


def tunnel_of(table, owner=OWNER, **traits):
    tunnel = FakeProc(900, env=marked(owner=owner), **traits)
    table.procs.append(tunnel)
    return tunnel


def test_the_sweep_asks_the_shared_module_which_process_started_first():
    assert orphans._start_order is process_identity.start_order


@pytest.mark.parametrize(("owner", "tunnel_started"), [
    (NoMarker.UNKNOWN, 100.0),
    (50.0, NoMarker.UNKNOWN),
    (NoMarker.UNKNOWN, NoMarker.UNKNOWN),
], ids=["owner", "tunnel", "both"])
def test_a_start_that_cannot_be_told_keeps_the_tunnel_and_says_so(table, caplog, owner, tunnel_started):
    tunnel = tunnel_of(table, created=tunnel_started)
    table.live[OWNER] = owner
    with caplog.at_level(logging.WARNING, logger=orphans.__name__):
        assert table.sweep() == []
    assert tunnel.signals == []
    assert [record.getMessage() for record in caplog.records] == [
        f"Skipping tunnel pid 900: when it or its owner (pid {OWNER}) started cannot be told"]


# The start of the tunnel serves to tell a reused number of a live owner. A number nobody holds
# needs no comparison: the tunnel is an orphan whatever is known about its own start.
def test_an_owner_that_is_gone_makes_an_orphan_of_a_tunnel_whose_own_start_cannot_be_told(table, caplog):
    tunnel = tunnel_of(table, created=NoMarker.UNKNOWN)
    with caplog.at_level(logging.WARNING, logger=orphans.__name__):
        assert table.sweep() == [900]
    assert tunnel.signals == ["terminate"]
    assert caplog.records == []


@pytest.mark.parametrize("owner", [50.0, NoMarker.UNKNOWN, NoMarker.GONE], ids=["alive", "unknown", "gone"])
def test_a_tunnel_that_has_ended_is_not_signalled_and_not_reported_whatever_its_owner_is(table, caplog, owner):
    tunnel = tunnel_of(table, created=NoMarker.GONE)
    table.live[OWNER] = owner
    with caplog.at_level(logging.WARNING, logger=orphans.__name__):
        assert table.sweep() == []
    assert tunnel.signals == []
    assert caplog.records == []


def test_a_decision_that_can_be_made_is_made_without_a_warning(table, caplog):
    tunnel_of(table, created=100.0)
    table.live[OWNER] = 50.0
    with caplog.at_level(logging.WARNING, logger=orphans.__name__):
        assert table.sweep() == []
    assert caplog.records == []


# The mark carries the number of this process: an earlier image of it started the tunnel (execv).
# When the tunnel started does not enter into that.
def test_a_tunnel_of_an_earlier_image_is_stopped_when_its_start_cannot_be_told(table):
    tunnel = tunnel_of(table, owner=os.getpid(), created=NoMarker.UNKNOWN)
    assert table.sweep() == [900]
    assert tunnel.signals == ["terminate"]


def test_a_tunnel_of_an_earlier_image_that_has_ended_is_left_alone(table):
    tunnel = tunnel_of(table, owner=os.getpid(), created=NoMarker.GONE)
    assert table.sweep() == []
    assert tunnel.signals == []


class Android:
    """What a phone gives: psutil refuses every start time, and /proc holds the start ticks."""

    def __init__(self, table, directory):
        """Join the psutil stand-in of the sweep with a stand-in /proc; the module itself is not replaced."""
        self.table, self.directory = table, directory

    def tunnel(self, tick, owner=OWNER):
        tunnel = FakeProc(900, env=marked(owner=owner))
        tunnel.create_time = self.refuse
        self.table.procs.append(tunnel)
        self.directory.add(900, tick=tick)
        return tunnel

    @staticmethod
    def refuse():
        raise psutil.AccessDenied(900)

    def sweep(self):
        return orphans.sweep_orphaned_tunnels(PORT, psutil=self.table, parent_pid_survives=False)


@pytest.fixture(name="android")
def _android(tmp_path, monkeypatch):
    monkeypatch.delenv(orphans.SWEEP_ENV, raising=False)
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: pytest.fail("psutil was asked for a start time"))
    (tmp_path / "proc").mkdir()
    return Android(Table(), FakeProcDirectory(tmp_path / "proc", monkeypatch))


def test_on_android_a_tunnel_whose_owner_is_gone_is_stopped(android):
    tunnel = android.tunnel(tick="500")
    android.directory.free.add(OWNER)
    assert android.sweep() == [900]
    assert tunnel.signals == ["terminate"]


def test_on_android_a_tunnel_whose_owner_started_before_it_is_left(android):
    tunnel = android.tunnel(tick="500")
    android.directory.add(OWNER, tick="499")
    assert android.sweep() == []
    assert tunnel.signals == []


# Ticks are compared as numbers: "1000" is later than "999", and as text it would be earlier.
def test_on_android_a_number_that_another_process_took_after_the_tunnel_started_does_not_protect_it(android):
    tunnel = android.tunnel(tick="999")
    android.directory.add(OWNER, tick="1000")
    assert android.sweep() == [900]
    assert tunnel.signals == ["terminate"]


# A process of another app is not in the /proc an app sees, and its number is not free.
def test_on_android_a_number_held_by_a_process_this_app_cannot_see_keeps_the_tunnel(android):
    tunnel = android.tunnel(tick="500")
    assert android.sweep() == []
    assert tunnel.signals == []
    assert android.directory.asked == [OWNER]

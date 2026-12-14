"""Tunnel identity probes that are denied must not look like a dead owner."""
from __future__ import annotations

import os

import psutil
import pytest

from arena.admin import cloudflared_orphans as orphans
from tests.test_cloudflared_orphans_540 import FakeProc, Table, marked


@pytest.mark.parametrize("denied", ["owner", "tunnel"])
def test_denied_start_time_keeps_the_matching_tunnel(denied, caplog):
    table = Table()
    tunnel = FakeProc(900, env=marked(owner=4242))
    table.procs.append(tunnel)
    table.live[4242] = 50

    def fail():
        raise psutil.AccessDenied(4242)

    if denied == "owner":
        class Owner:
            create_time = staticmethod(fail)
        table.Process = lambda pid: Owner()
    else:
        tunnel.create_time = fail

    result = table.sweep()

    assert result == []
    assert tunnel.signals == []
    assert "Skipping tunnel pid 900" in caplog.text


def test_vanished_tunnel_is_not_signalled():
    table = Table()
    tunnel = FakeProc(900, env=marked(owner=4242))
    table.procs.append(tunnel)
    table.live[4242] = 50

    def vanished():
        raise psutil.NoSuchProcess(900)

    tunnel.create_time = vanished

    assert table.sweep() == []
    assert tunnel.signals == []


def test_missing_owner_does_not_override_denied_tunnel_identity():
    table = Table()
    tunnel = FakeProc(900, env=marked(owner=4242))
    table.procs.append(tunnel)

    def denied():
        raise psutil.AccessDenied(900)

    tunnel.create_time = denied

    assert table.sweep() == []
    assert tunnel.signals == []


def test_same_pid_exec_path_signals_while_the_tunnel_is_there():
    # This number started the tunnel: the mark itself says so, and a start time we cannot read changes
    # nothing about the decision (#784, cubic).
    table = Table()
    tunnel = FakeProc(900, env=marked(owner=os.getpid()))
    table.procs.append(tunnel)

    def denied():
        raise psutil.AccessDenied(900)

    tunnel.create_time = denied

    assert table.sweep() == [900]
    assert tunnel.signals == ["terminate"]


def test_same_pid_exec_path_leaves_a_vanished_tunnel_alone():
    table = Table()
    tunnel = FakeProc(900, env=marked(owner=os.getpid()), vanished=True)
    table.procs.append(tunnel)

    assert table.sweep() == []
    assert tunnel.signals == []

def test_a_number_hidden_from_this_app_is_not_a_free_number(monkeypatch):
    # Android shows a live process of another app as absent; only a free number may be called GONE.
    monkeypatch.setattr(orphans.process_identity, "_number_is_free", lambda pid: False)
    table = Table()
    tunnel = FakeProc(900, env=marked(owner=4242), created=100.0)
    table.procs.append(tunnel)

    def hidden():
        raise psutil.NoSuchProcess(4242)

    class Gone:
        create_time = staticmethod(hidden)

    table.Process = lambda pid: Gone()

    assert table.sweep() == []
    assert tunnel.signals == []


@pytest.mark.parametrize("free", [True, False])
def test_only_a_number_nobody_holds_is_a_gone_owner(monkeypatch, free):
    monkeypatch.setattr(orphans.process_identity, "_number_is_free", lambda pid: free)
    table = Table()
    tunnel = FakeProc(900, env=marked(owner=4242), created=100.0)
    table.procs.append(tunnel)

    def absent():
        raise psutil.NoSuchProcess(4242)

    class Gone:
        create_time = staticmethod(absent)

    table.Process = lambda pid: Gone()

    assert table.sweep() == ([900] if free else [])
    assert tunnel.signals == (["terminate"] if free else [])


def test_a_denied_owner_is_not_a_missing_owner():
    # #784: an owner that cannot be inspected is not an owner that is gone, and the tunnel stays.
    table = Table()
    tunnel = FakeProc(900, env=marked(owner=4242), created=100.0)
    table.procs.append(tunnel)
    table.live[4242] = 50.0
    original = table.Process

    def process(pid):
        handle = original(pid)
        if pid == 4242:
            def denied():
                raise psutil.AccessDenied(pid)
            handle.create_time = denied
        return handle

    table.Process = process

    assert table.sweep() == []
    assert tunnel.signals == []

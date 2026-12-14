"""Tunnel identity probes that are denied must not look like a dead owner."""
from __future__ import annotations

import os

import psutil
import pytest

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


def test_same_pid_exec_path_does_not_signal_without_tunnel_identity():
    table = Table()
    tunnel = FakeProc(900, env=marked(owner=os.getpid()))
    table.procs.append(tunnel)

    def denied():
        raise psutil.AccessDenied(900)

    tunnel.create_time = denied

    assert table.sweep() == []
    assert tunnel.signals == []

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

"""Tunnel identity probes that are denied must not look like a dead owner."""
from __future__ import annotations

import psutil
import pytest

from tests.test_cloudflared_orphans_540 import FakeProc, Table, marked


@pytest.mark.parametrize("denied", ["owner", "tunnel"])
def test_denied_start_time_keeps_the_matching_tunnel(denied):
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

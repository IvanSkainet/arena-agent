"""Pin exact observables for every surviving mutant in arena/observability/live_metrics.py (#630)."""
from __future__ import annotations

import ast
import builtins
import importlib.util
import io
import os
import platform
import types
from pathlib import Path

import psutil as real_psutil
import pytest

from arena.observability import live_metrics as lm


def _load_isolated_live_metrics(monkeypatch, *, fail_psutil: bool):
    """Execute live_metrics.py in a throwaway module without disturbing sys.modules."""
    orig_import = builtins.__import__

    def _custom_import(name, *args, **kwargs):
        if fail_psutil and name == "psutil":
            raise ImportError("no psutil in sandbox")
        return orig_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _custom_import)
    spec = importlib.util.spec_from_file_location("_lm_isolated", Path(lm.__file__))
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_import_time_psutil_flag_and_fallback(monkeypatch):
    """Pin _HAS_PSUTIL=True when psutil imports and _HAS_PSUTIL=False/_psutil_mod=None on ImportError."""
    assert lm._HAS_PSUTIL is True
    assert lm._psutil_mod is real_psutil

    mod_ok = _load_isolated_live_metrics(monkeypatch, fail_psutil=False)
    assert mod_ok._HAS_PSUTIL is True
    assert mod_ok._psutil_mod is real_psutil

    mod_no = _load_isolated_live_metrics(monkeypatch, fail_psutil=True)
    assert mod_no._HAS_PSUTIL is False
    assert mod_no._psutil_mod is None
    assert mod_no.psutil is None


def _module_ann_literals(path: Path) -> dict[str, object]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    assigns: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and node.value is not None:
            name = getattr(node.target, "id", None)
            if name in {"_LAST_SAMPLE", "_CPU_STAT_LAST"}:
                assigns[name] = ast.literal_eval(node.value)
    return assigns


def test_initial_sample_and_cpu_stat_dicts_in_source():
    """Pin exact initial keys and zero values on _LAST_SAMPLE and _CPU_STAT_LAST."""
    assigns = _module_ann_literals(Path(lm.__file__))

    assert assigns["_LAST_SAMPLE"] == {
        "timestamp": None,
        "net_bytes_sent": None,
        "net_bytes_recv": None,
        "net_packets_sent": None,
        "net_packets_recv": None,
        "disk_read_bytes": None,
        "disk_write_bytes": None,
        "disk_read_ops": None,
        "disk_write_ops": None,
        "gpu_ts": None,
        "gpu_devices": None,
    }
    assert assigns["_CPU_STAT_LAST"] == {"idle": 0, "total": 0}


def test_proc_readers_pin_paths_and_5th_cpu_field(monkeypatch):
    """Pin /proc/meminfo & /proc/stat exact paths and 5-field CPU iowait inclusion."""
    opened_paths: list[str] = []

    def _open(path, *args, **kwargs):
        opened_paths.append(path)
        if path == "/proc/meminfo":
            return io.StringIO("MemTotal: 1000 kB\n")
        if path == "/proc/stat":
            return io.StringIO("cpu  100 20 30 500 77\n")
        raise FileNotFoundError(path)

    monkeypatch.setattr(builtins, "open", _open)
    assert lm._read_meminfo_kb("MemTotal") == 1000
    assert lm._proc_cpu_stat() == (577, 727)
    assert opened_paths == ["/proc/meminfo", "/proc/stat"]


def test_cpu_percent_fallback_exact_boundaries_and_rounding(monkeypatch):
    """Pin prev_idle=0, total==prev_total, dt==1, and 1-decimal rounding."""
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setitem(lm._CPU_STAT_LAST, "idle", 0)
    monkeypatch.setitem(lm._CPU_STAT_LAST, "total", 100)

    samples = iter([
        (10, 200),   # dt=100, di=10-0=10 -> 90.0% (kills prev_idle or 1 -> 91.0%)
        (10, 200),   # total == prev_total -> 0.0%
        (10, 201),   # dt == 1, di == 0 -> 100.0% (kills dt <= 1)
        (11, 204),   # dt == 3, di == 1 -> 66.7% (kills round(..., 2))
    ])
    monkeypatch.setattr(lm, "_proc_cpu_stat", lambda: next(samples))

    assert lm._cpu_percent_fallback() == pytest.approx(90.0, abs=1e-9)
    assert lm._cpu_percent_fallback() == pytest.approx(0.0, abs=1e-9)
    assert lm._cpu_percent_fallback() == pytest.approx(100.0, abs=1e-9)
    assert lm._cpu_percent_fallback() == pytest.approx(66.7, abs=1e-9)


def test_collect_cpu_rounding_loadavg_and_count_fallback(monkeypatch):
    """Pin rounding precisions, Linux loadavg[0] fallback, and _cpu_count_fallback exception return."""
    monkeypatch.setattr(lm, "_HAS_PSUTIL", True)
    monkeypatch.setattr(
        lm,
        "psutil",
        types.SimpleNamespace(
            cpu_percent=lambda interval=None, percpu=True: [10.12, 20.13],
            cpu_count=lambda logical=True: 4 if logical else 2,
            getloadavg=lambda: (0.126, 0.456, 0.789),
        ),
    )
    res_ps = lm._collect_cpu()
    assert res_ps["percent"] == pytest.approx(15.1, abs=1e-9)
    assert res_ps["per_core"] == pytest.approx([10.1, 20.1], abs=1e-9)
    assert res_ps["load_avg_1m"] == pytest.approx(0.13, abs=1e-9)
    assert res_ps["load_avg_5m"] == pytest.approx(0.46, abs=1e-9)
    assert res_ps["load_avg_15m"] == pytest.approx(0.79, abs=1e-9)

    def _boom_cpus():
        raise RuntimeError("broken")

    monkeypatch.setattr(os, "cpu_count", _boom_cpus)
    assert lm._cpu_count_fallback() == 0

    monkeypatch.setattr(lm, "_HAS_PSUTIL", False)
    monkeypatch.setattr(lm, "_cpu_percent_fallback", lambda: 12.3)
    monkeypatch.setattr(lm, "_cpu_count_fallback", lambda: 4)
    monkeypatch.setattr(os, "getloadavg", lambda: (1.236, 2.345, 3.456), raising=False)
    res_fb = lm._collect_cpu()
    assert res_fb["load_avg_1m"] == pytest.approx(1.24, abs=1e-9)

    def _boom_load():
        raise OSError("unsupported")

    monkeypatch.setattr(os, "getloadavg", _boom_load, raising=False)
    res_fb_err = lm._collect_cpu()
    assert res_fb_err["load_avg_1m"] is None


def test_collect_memory_and_swap_fallback_edge_cases(monkeypatch):
    """Pin /proc/meminfo rounding, zero-total guards, and None free_kb."""
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(lm, "_HAS_PSUTIL", True)
    monkeypatch.setattr(
        lm,
        "psutil",
        types.SimpleNamespace(
            swap_memory=lambda: types.SimpleNamespace(percent=12.34, used=100, total=1000),
        ),
    )
    assert lm._collect_swap()["percent"] == pytest.approx(12.3, abs=1e-9)

    monkeypatch.setattr(lm, "_HAS_PSUTIL", False)

    # MemTotal=0, MemAvailable=100 must NOT pass `and` mutated to `or`
    monkeypatch.setattr(
        lm, "_read_meminfo_kb", lambda k: 0 if k == "MemTotal" else 100
    )
    assert lm._collect_memory() == {"available": False, "reason": "psutil not installed"}

    monkeypatch.setattr(
        lm, "_read_meminfo_kb", lambda k: 300 if k == "MemTotal" else 100
    )
    assert lm._collect_memory()["percent"] == pytest.approx(66.7, abs=1e-9)

    # SwapTotal=300, SwapFree=None -> used_kb = 300 (kills free_kb or 1)
    monkeypatch.setattr(lm, "_read_meminfo_kb", lambda k: 300 if k == "SwapTotal" else None)
    swap_none = lm._collect_swap()
    assert swap_none["available"] is True
    assert swap_none["percent"] == pytest.approx(100.0, abs=1e-9)
    assert swap_none["used_bytes"] == 300 * 1024
    assert swap_none["total_bytes"] == 300 * 1024

    # SwapTotal=0, SwapFree=100 -> used_bytes=0, percent=0.0
    monkeypatch.setattr(
        lm, "_read_meminfo_kb", lambda k: 0 if k == "SwapTotal" else 100
    )
    swap_zero = lm._collect_swap()
    assert swap_zero["available"] is True
    assert swap_zero["percent"] == pytest.approx(0.0, abs=1e-9)
    assert swap_zero["used_bytes"] == 0
    assert swap_zero["total_bytes"] == 0

    # SwapTotal=300, SwapFree=200 -> percent=33.3 (kills round(..., 2))
    monkeypatch.setattr(
        lm, "_read_meminfo_kb", lambda k: 300 if k == "SwapTotal" else 200
    )
    assert lm._collect_swap()["percent"] == pytest.approx(33.3, abs=1e-9)


def test_collect_net_and_disk_first_sample_positive_dt_and_zero_dt_and_wrap(monkeypatch):
    """Pin prev=None with dt>0, dt==0 with prev!=None, counter wrap=0, and exact keys."""
    monkeypatch.setattr(lm, "_LAST_SAMPLE", {}, raising=False)
    monkeypatch.setattr(lm, "_HAS_PSUTIL", False)
    assert lm._collect_net(100.0, 1.0) == {"available": False, "reason": "psutil not installed"}
    assert lm._collect_disk(100.0, 1.0) == {"available": False, "reason": "psutil not installed"}

    net_vals = [
        types.SimpleNamespace(bytes_sent=1000, bytes_recv=2000, packets_sent=10, packets_recv=20),
        types.SimpleNamespace(bytes_sent=2000, bytes_recv=4000, packets_sent=20, packets_recv=40),
        types.SimpleNamespace(bytes_sent=100, bytes_recv=200, packets_sent=1, packets_recv=2),
        types.SimpleNamespace(bytes_sent=500, bytes_recv=800, packets_sent=5, packets_recv=8),
    ]
    disk_vals = [
        types.SimpleNamespace(read_bytes=1000, write_bytes=2000, read_count=10, write_count=20),
        types.SimpleNamespace(read_bytes=2000, write_bytes=4000, read_count=20, write_count=40),
        types.SimpleNamespace(read_bytes=100, write_bytes=200, read_count=1, write_count=2),
        types.SimpleNamespace(read_bytes=900, write_bytes=1800, read_count=9, write_count=18),
    ]

    monkeypatch.setattr(lm, "_HAS_PSUTIL", True)
    monkeypatch.setattr(
        lm,
        "psutil",
        types.SimpleNamespace(
            net_io_counters=lambda: net_vals.pop(0),
            disk_io_counters=lambda: disk_vals.pop(0),
        ),
    )

    # First call with dt=1.0 while prev is None -> must return 0 (kills `prev is None and dt <= 0`)
    n1 = lm._collect_net(100.0, 1.0)
    d1 = lm._collect_disk(100.0, 1.0)
    assert n1["available"] is True
    assert n1["bytes_sent_per_sec"] == 0
    assert d1["available"] is True
    assert d1["read_bytes_per_sec"] == 0
    assert d1["write_bytes_total"] == 2000

    # dt == 0.0 with prev present -> must return 0, not ZeroDivisionError (kills dt < 0)
    n2 = lm._collect_net(100.0, 0.0)
    d2 = lm._collect_disk(100.0, 0.0)
    assert n2["bytes_sent_per_sec"] == 0
    assert d2["read_bytes_per_sec"] == 0

    # Counter wrap -> 0 (kills max(1, ...))
    n3 = lm._collect_net(101.0, 1.0)
    d3 = lm._collect_disk(101.0, 1.0)
    assert n3["bytes_sent_per_sec"] == 0
    assert d3["read_bytes_per_sec"] == 0

    # Normal division with dt=2.0 -> 200/s (not *dt = 800)
    n4 = lm._collect_net(103.0, 2.0)
    d4 = lm._collect_disk(103.0, 2.0)
    assert n4["bytes_sent_per_sec"] == 200
    assert d4["read_bytes_per_sec"] == 400
    assert d4["write_bytes_total"] == 1800


def test_collect_gpu_missing_ts_and_exact_2s_boundary(monkeypatch):
    """Pin gpu_ts fallback 0.0 (not 1.0) and strict `< 2.0` cache window."""
    calls = 0

    def _query():
        nonlocal calls
        calls += 1
        return {"available": True, "devices": [{"index": calls}]}

    monkeypatch.setattr(lm, "_query_gpu_devices", _query)
    monkeypatch.setattr(lm, "_LAST_SAMPLE", {"gpu_ts": None, "gpu_devices": {"cached": True}}, raising=False)

    # now=2.5 with gpu_ts=None -> 2.5 - 0.0 >= 2.0 -> fresh query (1.0 fallback would stay cached)
    res1 = lm._collect_gpu(now=2.5)
    assert res1 == {"available": True, "devices": [{"index": 1}]}
    assert calls == 1

    # Exactly 2.0s later (4.5 - 2.5 == 2.0) -> must NOT hit cache (kills <= 2.0)
    res2 = lm._collect_gpu(now=4.5)
    assert res2 == {"available": True, "devices": [{"index": 2}]}
    assert calls == 2


def test_refresh_totals_updates_and_handles_none_disk(monkeypatch):
    """Pin _refresh_totals updates and None disk counter handling."""
    snap = {
        "net": {"available": True, "bytes_sent_total": 1, "bytes_recv_total": 2},
        "disk": {"available": True, "read_bytes_total": 3, "write_bytes_total": 4},
    }
    monkeypatch.setattr(lm, "_HAS_PSUTIL", True)
    monkeypatch.setattr(
        lm,
        "psutil",
        types.SimpleNamespace(
            net_io_counters=lambda: types.SimpleNamespace(bytes_sent=10, bytes_recv=20),
            disk_io_counters=lambda: types.SimpleNamespace(read_bytes=30, write_bytes=40),
        ),
    )
    lm._refresh_totals(snap)
    assert snap["net"]["bytes_sent_total"] == 10
    assert snap["net"]["bytes_recv_total"] == 20
    assert snap["disk"]["read_bytes_total"] == 30
    assert snap["disk"]["write_bytes_total"] == 40

    monkeypatch.setattr(
        lm,
        "psutil",
        types.SimpleNamespace(
            net_io_counters=lambda: types.SimpleNamespace(bytes_sent=11, bytes_recv=21),
            disk_io_counters=lambda: None,
        ),
    )
    lm._refresh_totals(snap)
    assert snap["net"]["bytes_sent_total"] == 11
    assert snap["disk"]["read_bytes_total"] == 30
    assert snap["disk"]["write_bytes_total"] == 40


def _setup_snapshot_psutil(monkeypatch):
    monkeypatch.setattr(lm, "_HAS_PSUTIL", True)
    monkeypatch.setattr(lm, "_LAST_SAMPLE", {"timestamp": None, "net_bytes_sent": 100}, raising=False)
    monkeypatch.setattr(lm, "_CPU_STAT_LAST", {"idle": 0, "total": 0}, raising=False)
    monkeypatch.setattr(
        lm,
        "psutil",
        types.SimpleNamespace(
            cpu_percent=lambda interval=None, percpu=True: [10.0],
            cpu_count=lambda logical=True: 2,
            getloadavg=lambda: (0.1, 0.2, 0.3),
            virtual_memory=lambda: types.SimpleNamespace(percent=50.0, used=100, total=200, available=100),
            swap_memory=lambda: types.SimpleNamespace(percent=0.0, used=0, total=0),
            net_io_counters=lambda: types.SimpleNamespace(
                bytes_sent=500, bytes_recv=500, packets_sent=5, packets_recv=5
            ),
            disk_io_counters=lambda: types.SimpleNamespace(
                read_bytes=500, write_bytes=500, read_count=5, write_count=5
            ),
        ),
    )
    monkeypatch.setattr(lm, "_query_gpu_devices", lambda: {"available": False})


def test_snapshot_stale_exact_boundaries(monkeypatch):
    """Pin prev_ts=None dt=0.0, dt==0.25 non-stale edge, backwards clock, and exact stale_reason."""
    _setup_snapshot_psutil(monkeypatch)
    times = iter([100.0, 100.0, 100.1, 95.0, 100.25])
    monkeypatch.setattr(lm, "_now", lambda: next(times))

    s0 = lm.live_metrics_snapshot()
    assert s0["stale"] is False
    assert s0["net"]["bytes_sent_per_sec"] == 0

    s_zero = lm.live_metrics_snapshot()
    assert s_zero["stale"] is True
    assert s_zero["stale_reason"] == (
        "re-polled 0.0ms after the previous sample; "
        "rates need at least 250ms to mean anything "
        "(totals are live, rates are the previous sample's)"
    )

    s_short = lm.live_metrics_snapshot()
    assert s_short["stale"] is True
    assert s_short["stale_reason"] == (
        "re-polled 100.0ms after the previous sample; "
        "rates need at least 250ms to mean anything "
        "(totals are live, rates are the previous sample's)"
    )

    s_back = lm.live_metrics_snapshot()
    assert s_back["stale"] is True
    assert s_back["stale_reason"] == (
        "the wall clock moved backwards by 5000.0ms since the previous sample, "
        "so no rate can be computed from it "
        "(totals are live, rates are the previous sample's)"
    )

    s_edge = lm.live_metrics_snapshot()
    assert s_edge["stale"] is False


def test_snapshot_stale_threshold_ms_formatting(monkeypatch):
    """Pin `* 1000` (not `* 1001`) ms rounding in stale_reason message."""
    _setup_snapshot_psutil(monkeypatch)
    times = iter([100.0, 100.1])
    monkeypatch.setattr(lm, "_now", lambda: next(times))
    lm.live_metrics_snapshot()
    monkeypatch.setattr(lm, "_MIN_SAMPLE_INTERVAL", 0.8)
    s_scale = lm.live_metrics_snapshot()
    assert s_scale["stale"] is True
    assert "rates need at least 800ms to mean anything" in s_scale["stale_reason"]

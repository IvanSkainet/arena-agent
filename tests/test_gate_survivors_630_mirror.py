"""Pin exact observables for every surviving mutant in arena/mobile/mirror.py (#630)."""
from __future__ import annotations

import ast
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import make_mocked_request

from arena.mobile import mirror


class _AuthContext:
    def __init__(self) -> None:
        self.audit_events: list[dict] = []

    def require_auth(self, _request):
        return None

    def audit(self, event: dict) -> None:
        self.audit_events.append(dict(event))


def _cors(data, status: int = 200) -> web.Response:
    return web.json_response(data, status=status)


class _FakeSubprocess:
    def __init__(self, stdout_steps, stderr_lines, io_state):
        self._stdout_steps = list(stdout_steps)
        self._stderr_lines = list(stderr_lines)
        self._read_sizes, self._orig_sleep = io_state
        self.stdout = SimpleNamespace(read=self._read)
        self.stderr = SimpleNamespace(readline=self._readline)

    async def _read(self, n: int) -> bytes:
        self._read_sizes.append(n)
        await self._orig_sleep(0)
        if not self._stdout_steps:
            raise AssertionError("read loop ran past expected break")
        step = self._stdout_steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step() if callable(step) else step

    async def _readline(self) -> bytes:
        return self._stderr_lines.pop(0) if self._stderr_lines else b""

    def terminate(self) -> None:
        return None

    def kill(self) -> None:
        return None

    async def wait(self) -> int:
        return 0


class _FakeWS:
    def __init__(self, *, fail_init: bool = False, fail_bytes: bool = False) -> None:
        self.closed = False
        self.sent_str: list[str] = []
        self.sent_bytes: list[bytes] = []
        self._fail_init = fail_init
        self._fail_bytes = fail_bytes
        self._done = asyncio.Event()

    async def prepare(self, _req):
        return None

    async def send_str(self, s: str) -> None:
        self.sent_str.append(s)
        if self._fail_init:
            self._done.set()
            raise ConnectionResetError("closed")

    async def send_bytes(self, b: bytes) -> None:
        # As a real socket does, refuse what is not bytes. A pump that stopped
        # reading its queue sent None here for ever, and the list grew until
        # the run was killed for memory instead of failing.
        if not isinstance(b, bytes):
            self._done.set()
            raise TypeError(f"data argument must be byte-ish ({type(b)!r})")
        self.sent_bytes.append(b)
        self._done.set()
        if self._fail_bytes:
            raise RuntimeError("broken")

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self._done.wait()
        self.closed = True
        return SimpleNamespace(type=WSMsgType.CLOSE)


def _spy_sleep_and_wait_for(monkeypatch):
    orig_sleep = asyncio.sleep
    orig_wait_for = asyncio.wait_for
    sleep_calls: list[float] = []
    wait_for_timeouts: list[float | None] = []

    async def _spy_sleep(sec: float):
        sleep_calls.append(sec)
        await orig_sleep(0)

    async def _spy_wait_for(aw, timeout=None):
        wait_for_timeouts.append(timeout)
        return await orig_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(asyncio, "sleep", _spy_sleep)
    monkeypatch.setattr(asyncio, "wait_for", _spy_wait_for)
    return orig_sleep, sleep_calls, wait_for_timeouts


@pytest.fixture(autouse=True)
def _clean_mirror_sessions():
    with mirror._SESSIONS_LOCK:
        mirror._SESSIONS.clear()
    yield
    with mirror._SESSIONS_LOCK:
        mirror._SESSIONS.clear()


def test_constants_annotations_and_session_defaults():
    """Pin constants, dataclass defaults, queue maxsize, and type-only AST annotations."""
    assert mirror.DEFAULT_SIZE == "720x1600"
    assert mirror.DEFAULT_BIT_RATE == 4_000_000
    assert mirror._SEGMENT_SECONDS == 170
    assert mirror._FIRST_SUBSCRIBER_TIMEOUT == pytest.approx(10.0, abs=1e-9)
    assert mirror._READ_POLL_SECONDS == pytest.approx(0.5, abs=1e-9)
    assert mirror._MIN_BITRATE == 100_000
    assert mirror._MAX_BITRATE == 100_000_000
    assert mirror._INIT_MARKER == b"__ARENA_INIT__"

    s = mirror.MirrorSession(serial="dev", size="720x1600", bit_rate=4_000_000)
    assert s.reader_task is None
    assert isinstance(s.started_at, float)
    assert s.started_at == pytest.approx(0.0, abs=1e-9)
    assert s.last_init is None
    assert s.last_keyframe is None
    assert s.segments_started == 0
    q = s.add_subscriber()
    assert q.maxsize == 32

    source_text = Path(mirror.__file__).read_text(encoding="utf-8")
    assert '_SESSIONS: dict[str, "MirrorSession"] = {}' in source_text

    tree = ast.parse(source_text)
    ann_nodes = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id in {"reader_task", "last_init", "last_keyframe"}
    ]
    assert len(ann_nodes) == 3
    for node in ann_nodes:
        assert isinstance(node.annotation, ast.BinOp)
        assert isinstance(node.annotation.op, ast.BitOr)
        assert isinstance(node.value, ast.Constant)
        assert node.value.value is None


def test_validate_stream_params_exact_bounds_and_messages():
    """Pin exact _MAX_BITRATE boundary and exact error messages."""
    assert mirror.validate_stream_params("720x1600", 100_000_000) is None
    assert mirror.validate_stream_params("bad", 4_000_000) == (
        "size must be WxH (e.g. 720x1600), got 'bad'"
    )
    assert mirror.validate_stream_params("720x1600", 100_000_001) == (
        "bit_rate out of range 100000..100000000: 100000001"
    )


def test_broadcast_queue_full_warning_message(caplog):
    """Pin exact subscriber queue-full warning message."""
    s = mirror.MirrorSession(serial="dev-q", size="720x1600", bit_rate=4_000_000)
    q = s.add_subscriber()
    for _ in range(32):
        q.put_nowait(b"x")
    with caplog.at_level(logging.WARNING, logger=mirror.log.name):
        s.broadcast(b"12345")
    assert [r.getMessage() for r in caplog.records] == [
        "mirror: subscriber queue full, dropping 5 bytes for dev-q",
    ]


def test_stats_exact_keys():
    """Pin every key returned by mirror.stats()."""
    s = mirror.MirrorSession(serial="s-stat", size="720x1600", bit_rate=4_000_000)
    with mirror._SESSIONS_LOCK:
        mirror._SESSIONS["s-stat"] = s
    items = mirror.stats()
    assert len(items) == 1
    assert set(items[0].keys()) == {
        "serial",
        "size",
        "bit_rate",
        "started_at",
        "segments_started",
        "subscribers",
        "fragments_sent",
        "bytes_sent",
        "keyframes_sent",
        "muxer",
    }


def _install_timeout_wait_for(monkeypatch, seen_timeouts: list[float | None]) -> None:
    orig_wait_for = asyncio.wait_for

    async def _spy_wait_for(aw, timeout=None):
        seen_timeouts.append(timeout)
        return await orig_wait_for(aw, timeout=0.01)

    monkeypatch.setattr(asyncio, "wait_for", _spy_wait_for)


def _install_never_spawn(monkeypatch) -> list[int]:
    spawn_calls = [0]

    async def _never_spawn(*_a, **_kw):
        spawn_calls[0] += 1
        raise AssertionError("should not spawn")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _never_spawn)
    return spawn_calls


def test_pump_pipeline_timeout_logging_and_stop_before_loop(monkeypatch, caplog):
    """Pin started_at, start/timeout logs, exact 10.0s wait_for timeout, and stop_event loop guard."""
    s1 = mirror.MirrorSession(serial="s1", size="720x1600", bit_rate=4_000_000)
    with mirror._SESSIONS_LOCK:
        mirror._SESSIONS["s1"] = s1

    seen_timeouts: list[float | None] = []
    _install_timeout_wait_for(monkeypatch, seen_timeouts)
    with caplog.at_level(logging.INFO, logger=mirror.log.name):
        asyncio.run(mirror._pump_pipeline(s1))

    assert isinstance(s1.started_at, float)
    assert s1.started_at > 0.0
    assert seen_timeouts == [10.0]
    msgs = [r.getMessage() for r in caplog.records]
    assert "mirror[s1]: pipeline started (python-native muxer)" in msgs
    assert "mirror[s1]: no subscriber within 10s, not starting" in msgs

    s2 = mirror.MirrorSession(serial="s2", size="720x1600", bit_rate=4_000_000)
    s2.add_subscriber()
    s2.stop_event.set()
    spawn_calls = _install_never_spawn(monkeypatch)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=mirror.log.name):
        asyncio.run(mirror._pump_pipeline(s2))
    assert spawn_calls == [0]
    assert "mirror[s2]: pipeline stopped after 0 frags / 0 bytes / 0 keyframes" in [
        r.getMessage() for r in caplog.records
    ]


def test_pump_pipeline_crash_logs_exception(monkeypatch, caplog):
    """Pin pipeline crash exception log message."""
    s = mirror.MirrorSession(serial="s-crash", size="720x1600", bit_rate=4_000_000)
    s.add_subscriber()

    def _boom_reset():
        raise RuntimeError("mux explode")

    monkeypatch.setattr(
        mirror,
        "H264ToFMP4",
        lambda **_kw: SimpleNamespace(reset=_boom_reset),
    )
    with caplog.at_level(logging.INFO, logger=mirror.log.name):
        asyncio.run(mirror._pump_pipeline(s))
    msgs = [r.getMessage() for r in caplog.records]
    assert "mirror[s-crash]: pipeline crashed" in msgs
    assert "mirror[s-crash]: pipeline stopped after 0 frags / 0 bytes / 0 keyframes" in msgs


def _install_segment_mux_and_spawner(monkeypatch, session, read_sizes, orig_sleep):
    fed_chunks: list[bytes] = []
    callbacks: dict = {}

    def _mux_factory(on_init, on_fragment):
        callbacks["on_init"] = on_init
        callbacks["on_fragment"] = on_fragment
        return SimpleNamespace(reset=lambda: None, feed=fed_chunks.append, flush=lambda: None)

    monkeypatch.setattr(mirror, "H264ToFMP4", _mux_factory)

    def _stop_and_chunk():
        session.stop_event.set()
        return b"seg2-last"

    io_state = (read_sizes, orig_sleep)
    procs = [
        _FakeSubprocess([asyncio.TimeoutError(), b"seg1-a", b""], [b"hdr \xff line\n", b""], io_state),
        _FakeSubprocess([_stop_and_chunk], [b""], io_state),
    ]
    spawn_attempt = [0]

    async def _fake_spawn(*_a, **_kw):
        spawn_attempt[0] += 1
        if spawn_attempt[0] == 1:
            raise OSError("temporary adb error")
        return procs.pop(0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_spawn)
    return fed_chunks, callbacks, spawn_attempt


def test_pump_pipeline_spawn_retry_segments_and_stderr(monkeypatch, caplog):
    """Cover spawn retry sleep(1.0), 2 segments, stderr utf-8/replace, and read size."""
    monkeypatch.setattr(mirror, "find_adb", lambda: "/bin/adb")
    s = mirror.MirrorSession(serial="s-run", size="720x1600", bit_rate=4_000_000)
    s.add_subscriber()

    orig_sleep, sleep_calls, wait_for_timeouts = _spy_sleep_and_wait_for(monkeypatch)
    read_sizes: list[int] = []
    fed_chunks, callbacks, spawn_attempt = _install_segment_mux_and_spawner(
        monkeypatch, s, read_sizes, orig_sleep
    )

    with caplog.at_level(logging.INFO, logger=mirror.log.name):
        asyncio.run(mirror._pump_pipeline(s))

    callbacks["on_fragment"](b"k1", True)
    callbacks["on_fragment"](b"k2", True)
    assert s.keyframes_sent == 2
    assert spawn_attempt == [3]
    assert s.segments_started == 2
    assert fed_chunks == [b"seg1-a", b"seg2-last"]
    assert read_sizes == [65536, 65536, 65536, 65536]
    assert sleep_calls == [1.0, 0.3]
    assert 0.5 in wait_for_timeouts
    assert 2.0 in wait_for_timeouts
    msgs = [r.getMessage() for r in caplog.records]
    assert "mirror[s-run]: could not spawn screenrecord" in msgs
    assert "screenrecord: hdr \ufffd line" in msgs


def test_pump_pipeline_read_loop_break_conditions(monkeypatch, caplog):
    """Cover TimeoutError and post-feed break guards on stop_event/unsubscribe and clean EOF stop."""
    monkeypatch.setattr(mirror, "find_adb", lambda: "/bin/adb")
    monkeypatch.setattr(
        mirror,
        "H264ToFMP4",
        lambda **_kw: SimpleNamespace(reset=lambda: None, feed=lambda _b: None, flush=lambda: None),
    )
    orig_sleep, sleep_calls, _ = _spy_sleep_and_wait_for(monkeypatch)
    read_sizes: list[int] = []
    io_state = (read_sizes, orig_sleep)

    def _run_case(serial: str, steps_fn):
        s = mirror.MirrorSession(serial=serial, size="720x1600", bit_rate=4_000_000)
        q = s.add_subscriber()
        proc = _FakeSubprocess(steps_fn(s, q), [b""], io_state)
        before = len(read_sizes)
        sleep_calls.clear()
        caplog.clear()
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
        with caplog.at_level(logging.INFO, logger=mirror.log.name):
            asyncio.run(mirror._pump_pipeline(s))
        assert len(read_sizes) == before + 1
        assert sleep_calls == []
        assert f"mirror[{serial}]: pipeline crashed" not in [r.getMessage() for r in caplog.records]
        return s

    _run_case("sb1", lambda s, _q: [lambda: (s.stop_event.set(), (_ for _ in ()).throw(asyncio.TimeoutError()))])
    _run_case("sb2", lambda s, q: [lambda: (s.remove_subscriber(q), (_ for _ in ()).throw(asyncio.TimeoutError()))])
    s3 = _run_case("sb3", lambda s, q: [lambda: (s.remove_subscriber(q), b"last-before-drop")[1]])
    assert s3.segments_started == 1
    _run_case("sb4", lambda s, _q: [lambda: (s.stop_event.set(), b"")[1]])


def test_mirror_handlers_exact_error_bodies():
    """Pin handler ok:False keys and exact error payloads for serial/adb/params/stop."""
    ctx = _AuthContext()
    handlers = mirror.make_mirror_handlers(ctx, cors=_cors)

    resp_no_ser = asyncio.run(handlers["mirror_ws"](make_mocked_request("GET", "/ws")))
    assert resp_no_ser.status == 400
    assert json.loads(resp_no_ser.text) == {"ok": False, "error": "serial required"}

    resp_stop_missing = asyncio.run(handlers["mirror_stop"](make_mocked_request("POST", "/stop")))
    assert json.loads(resp_stop_missing.text) == {"ok": False, "error": "no mirror session for "}


def test_mirror_handlers_adb_missing_and_bad_params(monkeypatch):
    """Pin 503 adb-missing and 400 param-error response shapes."""
    ctx = _AuthContext()
    handlers = mirror.make_mirror_handlers(ctx, cors=_cors)

    monkeypatch.setattr(mirror, "find_adb", lambda: None)
    resp_no_adb = asyncio.run(
        handlers["mirror_ws"](make_mocked_request("GET", "/ws", match_info={"serial": "dev1"}))
    )
    assert resp_no_adb.status == 503
    assert json.loads(resp_no_adb.text) == {"ok": False, "error": "adb not installed"}

    monkeypatch.setattr(mirror, "find_adb", lambda: "/bin/adb")
    resp_bad = asyncio.run(
        handlers["mirror_ws"](make_mocked_request("GET", "/ws?size=bad", match_info={"serial": "dev1"}))
    )
    assert resp_bad.status == 400
    assert json.loads(resp_bad.text) == {
        "ok": False,
        "error": "size must be WxH (e.g. 720x1600), got 'bad'",
    }


def _install_ws_test_hooks(monkeypatch, ws, timeout_first: bool):
    seen_starts: list[tuple[str, str, int]] = []
    created_sessions: list[mirror.MirrorSession] = []
    seen_ws_kwargs: list[dict] = []
    pump_timeouts: list[float | None] = []
    orig_wait_for = asyncio.wait_for
    timed_out_once = False

    def _cap_get_or_start(serial, *, size=mirror.DEFAULT_SIZE, bit_rate=mirror.DEFAULT_BIT_RATE):
        seen_starts.append((serial, size, bit_rate))
        sess = mirror.MirrorSession(serial=serial, size=size, bit_rate=bit_rate)
        created_sessions.append(sess)
        return sess

    def _ws_factory(**kwargs):
        seen_ws_kwargs.append(kwargs)
        return ws

    async def _wait_for_hook(aw, timeout=None):
        nonlocal timed_out_once
        pump_timeouts.append(timeout)
        if timeout_first and not timed_out_once:
            timed_out_once = True
            return await orig_wait_for(aw, timeout=0.001)
        return await orig_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(mirror, "get_or_start", _cap_get_or_start)
    monkeypatch.setattr(web, "WebSocketResponse", _ws_factory)
    monkeypatch.setattr(asyncio, "wait_for", _wait_for_hook)
    return seen_starts, created_sessions, seen_ws_kwargs, pump_timeouts


def _drive_ws_case(monkeypatch, query: str, feeder, options: dict | None = None):
    opts = options or {}
    handlers = mirror.make_mirror_handlers(_AuthContext(), cors=_cors)
    monkeypatch.setattr(mirror, "find_adb", lambda: "/bin/adb")
    ws = _FakeWS(
        fail_init=bool(opts.get("fail_init", False)),
        fail_bytes=bool(opts.get("fail_bytes", False)),
    )
    seen_starts, created_sessions, seen_ws_kwargs, pump_timeouts = _install_ws_test_hooks(
        monkeypatch, ws, bool(opts.get("timeout_first", False))
    )

    async def _feed():
        while not created_sessions or not created_sessions[-1].has_subscribers():
            await asyncio.sleep(0.005)
        await feeder(created_sessions[-1])

    async def _run():
        req = make_mocked_request("GET", f"/ws{query}", match_info={"serial": "dev1"})
        t_feed = asyncio.create_task(_feed())
        await handlers["mirror_ws"](req)
        await t_feed

    asyncio.run(_run())
    return ws, seen_starts[-1], seen_ws_kwargs[-1], pump_timeouts


def test_mirror_ws_bitrate_kwargs_logs_and_queue_timeout(monkeypatch, caplog):
    """Pin bit_rate parsing, WebSocketResponse kwargs, join/leave logs, and 30s queue timeout continue."""
    async def _feed(sess):
        await asyncio.sleep(0.02)
        sess.broadcast(b"after_timeout")
        await asyncio.sleep(0.02)

    with caplog.at_level(logging.INFO, logger=mirror.log.name):
        ws, started, kwargs, timeouts = _drive_ws_case(
            monkeypatch, "?bit_rate=250000", _feed, {"timeout_first": True}
        )
    assert started == ("dev1", mirror.DEFAULT_SIZE, 250000)
    assert kwargs == {"max_msg_size": 0, "autoping": True, "heartbeat": 15.0}
    assert ws.sent_bytes == [b"after_timeout"]
    assert 30.0 in timeouts
    msgs = [r.getMessage() for r in caplog.records]
    assert "mirror[dev1]: subscriber joined (1 total)" in msgs
    assert "mirror[dev1]: subscriber left (0 remain)" in msgs


def test_mirror_ws_invalid_bitrate_and_send_error_breaks(monkeypatch):
    """Pin invalid bit_rate fallback to DEFAULT_BIT_RATE and pump break on send_str/send_bytes errors."""
    async def _feed_init(sess):
        sess.broadcast(mirror._INIT_MARKER)
        sess.broadcast(b"must_not_send")

    ws_init, started_init, _, _ = _drive_ws_case(
        monkeypatch, "?bit_rate=bad", _feed_init, {"fail_init": True}
    )
    assert started_init == ("dev1", mirror.DEFAULT_SIZE, 4_000_000)
    assert ws_init.sent_str == ["__init__"]
    assert ws_init.sent_bytes == []

    async def _feed_bytes(sess):
        sess.broadcast(b"first_boom")
        sess.broadcast(b"second_must_not_send")

    ws_bytes, _, _, _ = _drive_ws_case(monkeypatch, "", _feed_bytes, {"fail_bytes": True})
    assert ws_bytes.sent_bytes == [b"first_boom"]

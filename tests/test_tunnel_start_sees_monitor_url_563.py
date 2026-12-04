"""Starting bore or ngrok returns as soon as the monitor thread has the URL (#563)."""
# The wait loop reads a dictionary entry that another thread writes. pyrefly 1.5 narrows that entry to the ""
# assigned a few lines above and reports the test as always false; the read now goes through `_captured_url()`.
# These tests pin what the loop is for: it ends when the URL is there, long before the time allowed runs out.
# Nothing of the standard library is replaced: the spawn, the monitor and the time allowed are the modules' own.
from __future__ import annotations

import time

import pytest

from arena.admin import bore, ngrok

URL = "https://tunnel.example"
ALLOWED = 20.0      # seconds the start may wait for a URL
PROMPT = 10.0       # a start that saw the URL returns well inside this
NOTHING = ""        # what the entry holds before a URL is captured


class _Running:
    def poll(self):
        return None

    def terminate(self):
        return None

    def kill(self):
        return None

    def wait(self, timeout=None):
        return 0


@pytest.fixture(name="bore_state")
def _bore_state(monkeypatch):
    monkeypatch.setattr(bore, "BORE_STATE", {"proc": None, "url": "stale", "log": [], "monitor": None})
    monkeypatch.setattr(bore, "_spawn", lambda argv, **kwargs: _Running())
    monkeypatch.setattr(bore, "_url_wait_seconds", lambda: ALLOWED)
    return bore.BORE_STATE


@pytest.fixture(name="ngrok_state")
def _ngrok_state(monkeypatch):
    monkeypatch.setattr(ngrok, "NGROK_STATE", {"proc": None, "url": "stale", "log": []})
    monkeypatch.setattr(ngrok, "_apply_authtoken", lambda bin_path, subprocess_kwargs: None)
    monkeypatch.setattr(ngrok, "_spawn", lambda argv, **kwargs: _Running())
    monkeypatch.setattr(ngrok, "_poll_ngrok_url_from_api", lambda **kwargs: None)
    monkeypatch.setattr(ngrok, "_url_wait_seconds", lambda: ALLOWED)
    return ngrok.NGROK_STATE


def _timed(start):
    began = time.monotonic()
    result = start()
    return result, time.monotonic() - began


def test_bore_start_returns_the_url_the_monitor_wrote_without_waiting(bore_state, monkeypatch):
    monkeypatch.setattr(bore, "_start_monitor", lambda proc, port: bore_state.update(url=URL))
    result, took = _timed(lambda: bore._start_bore("bore", 8765, subprocess_kwargs=dict))
    assert (result["ok"], result["url"]) == (True, URL)
    assert took < PROMPT, f"the start waited {took:.1f} s although the monitor had the URL at once"


def test_ngrok_start_returns_the_url_the_monitor_wrote_without_waiting(ngrok_state, monkeypatch):
    monkeypatch.setattr(ngrok, "_ngrok_monitor_thread", lambda proc, port: ngrok_state.update(url=URL))
    result, took = _timed(lambda: ngrok._start_ngrok("ngrok", 8765, subprocess_kwargs=dict))
    assert (result["ok"], result["url"]) == (True, URL)
    assert took < PROMPT, f"the start waited {took:.1f} s although the monitor had the URL at once"


@pytest.mark.parametrize("module, state", [(bore, "BORE_STATE"), (ngrok, "NGROK_STATE")])
def test_the_captured_url_is_the_current_entry(module, state, monkeypatch):
    monkeypatch.setattr(module, state, {"url": ""})
    assert module._captured_url() == NOTHING
    getattr(module, state)["url"] = URL
    assert module._captured_url() == URL
    getattr(module, state)["url"] = None
    assert module._captured_url() == NOTHING


def test_the_start_clears_a_url_left_from_an_earlier_tunnel(bore_state, monkeypatch):
    """The stale entry must not be taken for the new tunnel: with nothing written there is no URL to report."""
    monkeypatch.setattr(bore, "_url_wait_seconds", lambda: 0.05)
    monkeypatch.setattr(bore, "_start_monitor", lambda proc, port: None)
    result = bore._start_bore("bore", 8765, subprocess_kwargs=dict)
    assert result.get("url") != "stale", result
    assert bore_state["url"] == NOTHING, result
    assert result["ok"] is False, result

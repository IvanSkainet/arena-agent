"""The recon scripts say so when a TLS peer sends no certificate (#563)."""
# `SSLSocket.getpeercert()` is documented to return None when the peer sent no certificate. The two scripts called
# `.get` on the result; the AttributeError was caught by their own `except Exception` and came back as
# "'NoneType' object has no attribute 'get'". Not a crash, a report nobody could read. pyrefly 1.5 flags the call.
from __future__ import annotations

import importlib.util
import ssl
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


class _Peer:
    """A TLS connection whose peer sent no certificate."""

    def __init__(self, certificate):
        self._certificate = certificate

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def getpeercert(self):
        return self._certificate

    def version(self):
        return "TLSv1.3"

    def cipher(self):
        return ("TLS_AES_256_GCM_SHA384", "TLSv1.3", 256)


class _Context:
    def __init__(self, certificate):
        self._certificate = certificate
        self.minimum_version = None
        self.version_at_wrap = None
        self.wrap_calls = 0

    def wrap_socket(self, sock, server_hostname):
        self.wrap_calls += 1
        self.version_at_wrap = self.minimum_version
        return _Peer(self._certificate)


def _load(name: str, monkeypatch):
    """Import a recon script; `dns` and `httpx` are not installed in CI and are not what is under test."""
    absent = [package for package in ("dns", "httpx") if package not in sys.modules and importlib.util.find_spec(package) is None]
    if "dns" in absent:
        resolver = types.ModuleType("dns.resolver")
        package = types.ModuleType("dns")
        package.resolver = resolver
        monkeypatch.setitem(sys.modules, "dns", package)
        monkeypatch.setitem(sys.modules, "dns.resolver", resolver)
    if "httpx" in absent:
        monkeypatch.setitem(sys.modules, "httpx", types.ModuleType("httpx"))
    spec = importlib.util.spec_from_file_location(f"_recon_563_{name}", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _connect_to(module, monkeypatch, certificate):
    ctx = _Context(certificate)
    monkeypatch.setattr(module.socket, "create_connection", lambda address, timeout: _Peer(certificate))
    monkeypatch.setattr(module.ssl, "create_default_context", lambda: ctx)
    return ctx


@pytest.mark.parametrize("script, function", [("recon_lab", "tls_check"), ("recon_domain", "tls_info")])
def test_no_certificate_is_reported_in_words(script, function, monkeypatch):
    module = _load(script, monkeypatch)
    _connect_to(module, monkeypatch, None)
    result = getattr(module, function)("host.example")
    assert "the peer sent no certificate" in result["error"], result
    assert "NoneType" not in result["error"], result
    assert "subject" not in result


@pytest.mark.parametrize("script, function", [("recon_lab", "tls_check"), ("recon_domain", "tls_info")])
def test_a_certificate_is_still_described(script, function, monkeypatch):
    module = _load(script, monkeypatch)
    certificate = {"subject": ((("commonName", "host.example"),),), "issuer": ((("commonName", "CA"),),),
                   "notBefore": "Jan  1 00:00:00 2026 GMT", "notAfter": "Jan  1 00:00:00 2027 GMT"}
    _connect_to(module, monkeypatch, certificate)
    result = getattr(module, function)("host.example")
    assert "error" not in result, result
    assert (result["subject"], result["version"]) == (certificate["subject"], "TLSv1.3")


@pytest.mark.parametrize("script, function", [("recon_lab", "tls_check"), ("recon_domain", "tls_info")])
def test_tls_minimum_version_is_at_least_1_2(script, function, monkeypatch):
    """Both recon scripts enforce TLS 1.2+ before wrap_socket (CodeQL #645/#646)."""
    module = _load(script, monkeypatch)
    monkeypatch.setattr(module.time, "time", lambda: 1000.0)
    ctx = _connect_to(module, monkeypatch, None)
    getattr(module, function)("host.example")
    assert ctx.wrap_calls == 1
    assert ctx.version_at_wrap == ssl.TLSVersion.TLSv1_2

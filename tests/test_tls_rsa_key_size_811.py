"""The self-signed certificate is made with a 3072-bit RSA key, by either generator."""
from __future__ import annotations

import shutil
import sys
import types
from pathlib import Path

import pytest

from arena.tls import handlers

serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
x509 = pytest.importorskip("cryptography.x509")


@pytest.fixture(name="app_dir")
def _app_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the module's state directory at a temporary one."""
    monkeypatch.setattr(handlers, "APP_DIR", tmp_path)
    return tmp_path


def _key_bits(key_path: str) -> int:
    """Read the size of the private key in a PEM file."""
    key = serialization.load_pem_private_key(Path(key_path).read_bytes(), password=None)
    return key.key_size


def _certificate_bits(cert_path: str) -> int:
    """Read the size of the public key in a PEM certificate."""
    return x509.load_pem_x509_certificate(Path(cert_path).read_bytes()).public_key().key_size


def test_openssl_is_asked_for_a_3072_bit_key(app_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The openssl command line names the key size the module declares."""
    seen: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> None:
        """Record the command instead of running it."""
        seen.append(list(argv))

    # The module's own names are rebound, so the process-wide `shutil` and `subprocess` stay as they are.
    monkeypatch.setattr(handlers, "shutil", types.SimpleNamespace(which=lambda _name: "/usr/bin/openssl"))
    monkeypatch.setattr(handlers, "subprocess", types.SimpleNamespace(run=run))

    cert_path, key_path = handlers.generate_self_signed_cert()

    assert handlers.RSA_KEY_BITS == 3072
    assert len(seen) == 1
    assert seen[0][seen[0].index("-newkey") + 1] == "rsa:3072"
    assert cert_path == str(app_dir / "tls" / "bridge.crt")
    assert key_path == str(app_dir / "tls" / "bridge.key")


def test_the_python_generator_makes_a_3072_bit_key(app_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without openssl the key written by the cryptography package has 3072 bits."""
    monkeypatch.setattr(handlers, "shutil", types.SimpleNamespace(which=lambda _name: None))
    said: list[str] = []

    cert_path, key_path = handlers.generate_self_signed_cert(log_info=said.append)

    assert said == ["[TLS] Generated self-signed certificate via Python cryptography"]
    assert Path(key_path).parent == app_dir / "tls"
    assert _key_bits(key_path) == 3072
    assert _certificate_bits(cert_path) == 3072


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is not on PATH")
@pytest.mark.skipif(sys.platform == "win32", reason="a Windows openssl may not find its configuration")
def test_the_certificate_openssl_writes_has_a_3072_bit_key(app_dir: Path) -> None:
    """With a real openssl the certificate and its key have 3072 bits."""
    said: list[str] = []

    cert_path, key_path = handlers.generate_self_signed_cert(log_info=said.append)

    assert said == ["[TLS] Generated self-signed certificate via openssl"]
    assert Path(cert_path).parent == app_dir / "tls"
    assert _key_bits(key_path) == 3072
    assert _certificate_bits(cert_path) == 3072

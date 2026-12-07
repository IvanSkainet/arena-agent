"""What adb prints must reach the caller readable on a host whose code page is not UTF-8.

Why this file exists
--------------------
On a Russian Windows, ``POST /v1/mobile/connect`` to a phone that does not
answer returned the reason as mojibake (#767): adb converts the system
error text to UTF-8 before it writes to a pipe, and
``arena.mobile.adb.run`` decoded that pipe with ``text=True`` alone, which
means the locale code page (cp1251 there). The operator saw "cannot
connect to ...:" followed by unreadable characters instead of the sentence
Windows gave.

The stand-in below is a real program that writes UTF-8 bytes, started by
the real ``subprocess.run``, so the decoding under test is the one the
bridge performs. Nothing in ``subprocess`` is patched.

Sabotage record
---------------
With the two lines ``kwargs["encoding"]`` / ``kwargs["errors"]`` removed
from ``arena/mobile/adb.py``, on Linux with a UTF-8 locale: 1 failed,
3 passed. ``test_bytes_that_are_not_utf8_do_not_raise`` fails with
``UnicodeDecodeError``.

The text comparison was checked apart from the test suite, with the same
stand-in and the same ``subprocess.run`` arguments, on Windows 10 with
code page 1251: Python 3.14.10 returns mojibake without the two lines and
the right text with them. Python 3.15 turns UTF-8 mode on by default, so
there the text is right either way and only the invalid bytes differ.
"""
from __future__ import annotations

import os
import sys

import pytest

from arena.mobile import adb, wireless

SYSTEM_TEXT = "Попытка установить соединение была безуспешной (10060)"

# The text is produced inside the stand-in, so no non-ASCII argument has
# to survive a command line on the way there.
STAND_IN = '''
import sys
TEXT = %r
verb = sys.argv[1] if len(sys.argv) > 1 else ""
if verb == "connect":
    sys.stdout.buffer.write(("cannot connect to " + sys.argv[2] + ": " + TEXT + "\\n").encode("utf-8"))
elif verb == "both":
    sys.stdout.buffer.write(TEXT.encode("utf-8"))
    sys.stderr.buffer.write(TEXT.encode("utf-8"))
elif verb == "broken":
    sys.stdout.buffer.write(b"before \\xff\\xfe after")
''' % SYSTEM_TEXT


@pytest.fixture
def stand_in(monkeypatch, tmp_path):
    """Put a program that writes UTF-8 bytes where the adb binary would be."""
    script = tmp_path / "adb_stand_in.py"
    script.write_text(STAND_IN, encoding="utf-8")
    if os.name == "nt":
        program = tmp_path / "adb.cmd"
        program.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="ascii")
    else:
        program = tmp_path / "adb"
        program.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        program.chmod(0o755)
    monkeypatch.setattr(adb, "_on_device", lambda: False)
    monkeypatch.setattr(adb, "find_adb", lambda: str(program))
    monkeypatch.setattr(wireless, "find_adb", lambda: str(program))


def test_stdout_and_stderr_of_adb_come_back_readable(stand_in):
    result = adb.run(["both"], no_route=True)

    assert result.stdout == SYSTEM_TEXT
    assert result.stderr == SYSTEM_TEXT


def test_a_failed_connect_reports_the_reason_the_system_gave(stand_in):
    answer = wireless.connect("192.0.2.1", 5555)

    assert answer["ok"] is False
    assert answer["error"] == f"cannot connect to 192.0.2.1:5555: {SYSTEM_TEXT}"
    assert answer["stdout"] == answer["error"]


def test_bytes_that_are_not_utf8_do_not_raise(stand_in):
    result = adb.run(["broken"], no_route=True)

    assert result.stdout == "before \ufffd\ufffd after"


def test_binary_capture_is_left_alone(stand_in):
    result = adb.run(["broken"], no_route=True, capture_binary=True)

    assert result.stdout == b"before \xff\xfe after"

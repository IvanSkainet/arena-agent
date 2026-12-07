"""#767: what adb prints reaches the caller readable on a host whose code page is not UTF-8."""
# On a Russian Windows, `POST /v1/mobile/connect` to a phone that does not
# answer returned the reason as mojibake: adb converts the system error text
# to UTF-8 before it writes to a pipe, and `arena.mobile.adb.run` decoded that
# pipe with `text=True` alone, which means the locale code page (cp1251
# there). The operator saw "cannot connect to ...:" followed by unreadable
# characters instead of the sentence Windows gave.
#
# The stand-in below is a real program that writes UTF-8 bytes, started by the
# real `subprocess.run`, so the decoding under test is the one the bridge
# performs. Nothing in `subprocess` is patched. One test runs the same calls
# in a child interpreter whose locale encoding is not UTF-8, so the difference
# between "UTF-8" and "whatever the locale says" shows on a UTF-8 host too.
#
# Sabotage record (Linux, UTF-8 locale, 5 tests):
#   * both lines `kwargs["encoding"]` / `kwargs["errors"]` removed from
#     `arena/mobile/adb.py`: 2 failed
#     (`test_bytes_that_are_not_utf8_do_not_raise`,
#     `test_the_text_does_not_depend_on_the_locale_of_the_bridge`);
#   * only `kwargs["encoding"]` removed: 1 failed
#     (`test_the_text_does_not_depend_on_the_locale_of_the_bridge`);
#   * only `kwargs["errors"]` removed: 1 failed
#     (`test_bytes_that_are_not_utf8_do_not_raise`).
#
# The text comparison was also checked apart from the test suite, with the
# same stand-in and the same `subprocess.run` arguments, on Windows 10 with
# code page 1251: Python 3.14.10 returns mojibake without the two lines and
# the right text with them. Python 3.15 turns UTF-8 mode on by default, so
# there the text is right either way and only the invalid bytes differ.
from __future__ import annotations

import json
import os
import subprocess  # nosec B404 -- a child interpreter under another locale
import sys
from pathlib import Path

import pytest

from arena.mobile import adb, wireless

REPO_ROOT = Path(__file__).resolve().parents[1]
SYSTEM_TEXT = "Попытка установить соединение была безуспешной (10060)"

# The text is produced inside the stand-in, so no non-ASCII argument has
# to survive a command line on the way there.
STAND_IN = '''
import sys
TEXT = "SYSTEM_TEXT"
verb = sys.argv[1] if len(sys.argv) > 1 else ""
if verb == "connect":
    sys.stdout.buffer.write(("cannot connect to " + sys.argv[2] + ": " + TEXT + "\\n").encode("utf-8"))
elif verb == "both":
    sys.stdout.buffer.write(TEXT.encode("utf-8"))
    sys.stderr.buffer.write(TEXT.encode("utf-8"))
elif verb == "broken":
    sys.stdout.buffer.write(b"before \\xff\\xfe after")
'''.replace("SYSTEM_TEXT", SYSTEM_TEXT)

# The same calls in an interpreter of its own, to be started with a locale
# encoding that is not UTF-8. Its answer is ASCII-only JSON.
UNDER_ANOTHER_LOCALE = '''
import json, locale, sys
from arena.mobile import adb, wireless
adb._on_device = lambda: False
adb.find_adb = wireless.find_adb = lambda: sys.argv[1]
both = adb.run(["both"], no_route=True)
print(json.dumps({
    "locale": locale.getpreferredencoding(False),
    "stdout": both.stdout,
    "stderr": both.stderr,
    "connect": wireless.connect("192.0.2.1", 5555)["error"],
}))
'''


def _write_stand_in(directory: Path) -> tuple[str, dict[str, str]]:
    """Write the stand-in and its launcher; return the launcher and the variables it reads."""
    # The launcher holds no path. The interpreter and the script reach it
    # through the environment, so a profile directory or an interpreter path
    # with non-ASCII characters cannot break the file.
    script = directory / "adb_stand_in.py"
    script.write_text(STAND_IN, encoding="utf-8")
    variables = {"ADB_STAND_IN_PYTHON": sys.executable, "ADB_STAND_IN_SCRIPT": str(script)}
    if os.name == "nt":
        program = directory / "adb.cmd"
        program.write_text('@"%ADB_STAND_IN_PYTHON%" "%ADB_STAND_IN_SCRIPT%" %*\n', encoding="ascii")
    else:
        program = directory / "adb"
        program.write_text('#!/bin/sh\nexec "$ADB_STAND_IN_PYTHON" "$ADB_STAND_IN_SCRIPT" "$@"\n', encoding="ascii")
        program.chmod(0o755)
    return str(program), variables


@pytest.fixture(name="stand_in")
def fixture_stand_in(monkeypatch, tmp_path):
    """Put a program that writes UTF-8 bytes where the adb binary would be."""
    program, variables = _write_stand_in(tmp_path)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(adb, "_on_device", lambda: False)
    monkeypatch.setattr(adb, "find_adb", lambda: program)
    monkeypatch.setattr(wireless, "find_adb", lambda: program)


@pytest.mark.usefixtures("stand_in")
def test_stdout_and_stderr_of_adb_come_back_readable():
    result = adb.run(["both"], no_route=True)

    assert result.stdout == SYSTEM_TEXT
    assert result.stderr == SYSTEM_TEXT


@pytest.mark.usefixtures("stand_in")
def test_a_failed_connect_reports_the_reason_the_system_gave():
    answer = wireless.connect("192.0.2.1", 5555)

    assert answer["ok"] is False
    assert answer["error"] == f"cannot connect to 192.0.2.1:5555: {SYSTEM_TEXT}"
    assert answer["stdout"] == answer["error"]


@pytest.mark.usefixtures("stand_in")
def test_bytes_that_are_not_utf8_do_not_raise():
    result = adb.run(["broken"], no_route=True)

    assert result.stdout == "before \ufffd\ufffd after"


@pytest.mark.usefixtures("stand_in")
def test_binary_capture_is_left_alone():
    result = adb.run(["broken"], no_route=True, capture_binary=True)

    assert result.stdout == b"before \xff\xfe after"


def test_the_text_does_not_depend_on_the_locale_of_the_bridge(tmp_path):
    program, variables = _write_stand_in(tmp_path)
    # No UTF-8 mode and no locale coercion: on Linux the C locale then means
    # ASCII, on Windows the ANSI code page of the system stays in force.
    environment = dict(os.environ, **variables, LC_ALL="C", LANG="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")

    # nosemgrep: dangerous-subprocess-use-audit -- fixed argv (this interpreter, code from this file, a path made here), no shell
    child = subprocess.run(  # nosec B603 -- fixed argv, no shell
        [sys.executable, "-c", UNDER_ANOTHER_LOCALE, program],
        cwd=REPO_ROOT, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
    )

    assert child.returncode == 0, child.stderr[-2000:]
    report = json.loads(child.stdout.strip().splitlines()[-1])
    if sys.platform == "linux":
        assert report["locale"].lower().replace("-", "") != "utf8", "the child was meant to run without UTF-8"
    assert report["stdout"] == SYSTEM_TEXT, report
    assert report["stderr"] == SYSTEM_TEXT, report
    assert report["connect"] == f"cannot connect to 192.0.2.1:5555: {SYSTEM_TEXT}", report

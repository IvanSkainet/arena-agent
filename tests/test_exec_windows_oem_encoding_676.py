"""Regression tests for #676: Windows console OEM decoding and exec.exec encoding override."""
from __future__ import annotations

import encodings
import json
import os
import pkgutil
import subprocess  # nosec B404 -- TimeoutExpired, raised by the runners under test
from types import SimpleNamespace
from typing import Any

import pytest

from arena.exec import job_run
from arena.mcp import standalone_tools
from arena.mcp.exec_answer import exec_answer
from arena.mcp.tool_exec import handle_exec_tool, shell_argv, validated_encoding
from arena.mcp.tool_registry import MCP_TOOLS
from arena.mcp.tool_utils import make_run_sd
from tests.test_exec_timeout_tree_677 import _Run


@pytest.fixture(name="cp866")
def _cp866(monkeypatch: pytest.MonkeyPatch) -> None:
    """Output that is not UTF-8 has one page to be read in, cp866."""
    monkeypatch.setattr(job_run, "_console_pages", lambda: ["cp866"])


def _stub_ctx() -> Any:
    """Build a minimal allow-all exec tool context."""
    return SimpleNamespace(
        app_config=lambda: {"profile": "owner-shell"},
        blocked_reason=lambda _cmd: None,
        first_word=lambda cmd: cmd.strip().split()[0] if cmd.strip() else "",
        cautious_allow=set(),
    )


@pytest.mark.usefixtures("cp866")
def test_decode_captured_bytes_prefers_strict_utf8() -> None:
    """Valid UTF-8 bytes decode as UTF-8 even when OEM fallback is cp866."""
    raw = "Привет Шя\r\n".encode("utf-8")
    assert job_run.decode_captured_bytes(raw) == "Привет Шя\n"


@pytest.mark.usefixtures("cp866")
@pytest.mark.parametrize(
    "sample",
    [
        "Привет Шя\r\n",  # contains 0x98 in cp866, which fails cp1251 strict decode
        "Системе не удается найти указанный путь.\r\n",
        "Write-Error 'тест ошибки' : тест ошибки\r\n",
        "ИНФОРМАЦИЯ: не удается найти файлы по заданным шаблонам.\r\n",
    ],
)
def test_decode_captured_bytes_decodes_cp866_console_output(sample: str) -> None:
    """OEM cp866 bytes (including 0x98) decode cleanly instead of mojibake or crash."""
    raw = sample.encode("cp866")
    expected = sample.replace("\r\n", "\n")
    assert job_run.decode_captured_bytes(raw) == expected


def test_decode_captured_bytes_honors_explicit_encoding() -> None:
    """Explicit encoding overrides UTF-8/OEM auto-detection."""
    raw = "Привет\r\n".encode("cp1251")
    assert job_run.decode_captured_bytes(raw, encoding="cp1251") == "Привет\n"


_RUSSIAN_WINDOWS = ["cp1251", "cp866"]  # what `mbcs` and `oem` are on the machine of #676


@pytest.fixture(name="russian_windows")
def _russian_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(job_run, "_console_pages", lambda: list(_RUSSIAN_WINDOWS))


# The lines the commands of #676 wrote on that machine, and what a Python child prints.
_SEEN_ON_THE_HOST = [
    "Системе не удается найти указанный путь.\r\n",
    "Привет Шя\r\n",
    "ИНФОРМАЦИЯ: не удается найти файлы по заданным шаблонам.\r\n",
    "Write-Error 'тест ошибки' : тест ошибки\r\n",
    "Привет из Python\r\n",
    "привет\r\n",
    "Отказано в доступе.\r\n",
    "1 файлов 12 345 байт\r\n",
]


@pytest.mark.usefixtures("russian_windows")
@pytest.mark.parametrize("page", _RUSSIAN_WINDOWS)
@pytest.mark.parametrize("line", _SEEN_ON_THE_HOST)
def test_the_page_a_program_wrote_in_is_recognised(line: str, page: str) -> None:
    """`cmd` writes cp866 and Python cp1251 into the same kind of file; each comes back as written."""
    assert job_run.decode_captured_bytes(line.encode(page)) == line.replace("\r\n", "\n")


@pytest.mark.usefixtures("russian_windows")
def test_a_reading_that_is_no_better_goes_to_the_first_page() -> None:
    """One short word in small letters reads as a word in both pages: the guess is ANSI, and it can be wrong."""
    assert job_run.decode_captured_bytes("да".encode("cp1251")) == "да"
    assert job_run.decode_captured_bytes("ты".encode("cp866")) == "вл"


@pytest.mark.usefixtures("russian_windows")
def test_only_the_first_bytes_are_scored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(job_run, "_PAGE_SAMPLE_BYTES", 8)
    raw = "привет, ".encode("cp1251") + "Системе не удается найти указанный путь".encode("cp866")
    assert job_run.decode_captured_bytes(raw) == raw.decode("cp1251")
    monkeypatch.setattr(job_run, "_PAGE_SAMPLE_BYTES", len(raw))
    assert job_run.decode_captured_bytes(raw) == raw.decode("cp866")


@pytest.mark.usefixtures("russian_windows")
def test_a_dir_listing_is_not_taken_for_ansi_by_the_spaces_in_its_numbers() -> None:
    """cp866 0xFF is the no-break space in `1 234 567`; in cp1251 it is the letter `я`, once or twice a line."""
    listing = " Содержимое папки C:\\Users\\Ivan\n\n" + "".join(
        f"04.12.2026  21:{row:02d}    {row + 1}\xa0{row:03d}\xa0{row:03d} file{row}.bin\n" for row in range(60)
    ) + "              60 файлов  1\xa0234\xa0567 байт\n"
    assert job_run.decode_captured_bytes(listing.encode("cp866")) == listing


@pytest.mark.parametrize(("text", "score"), [
    ("plain ascii, no opinion", 0),
    ("Привет", 6),
    ("╧ЁштхЄ", 5 - 1 - 1),  # five letters, one box-drawing symbol, one capital after a small letter
    ("да нет", 5),  # the space between words is neither for nor against
    ("aB", 0),  # ASCII mixed case is not evidence
    ("12\xa0345", 0),  # the no-break space inside a number is not a symbol
    ("12я345 в и к", 0),  # a letter alone is not a word
    ("2² ≠ 5", -1),  # a digit beyond ASCII is neither a letter nor a symbol
    ("\ufffd\u2502", -2),
])
def test_wordlike_score(text: str, score: int) -> None:
    assert job_run._wordlike(text) == score


def test_console_pages_on_and_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(job_run, "_on_windows", lambda: True)
    assert job_run._console_pages() == ["mbcs", "oem"]
    monkeypatch.setattr(job_run, "_on_windows", lambda: False)
    monkeypatch.setattr(job_run.locale, "getpreferredencoding", lambda _do_setlocale: "koi8-r")
    assert job_run._console_pages() == ["koi8-r"]
    assert job_run.decode_captured_bytes("Привет".encode("koi8-r")) == "Привет"


@pytest.mark.skipif(os.name != "nt", reason="`mbcs` and `oem` exist only on Windows")
@pytest.mark.parametrize("page", ["mbcs", "oem"])
def test_the_real_windows_pages_round_trip(page: str) -> None:
    """Whatever two pages this Windows has: text written in either comes back."""
    text = "Accès refusé. Größe über café señor"
    try:
        raw = text.encode(page)
    except UnicodeEncodeError:
        pytest.skip(f"{page} on this system has no Western European letters")
    if raw == text.encode("utf-8"):
        pytest.skip(f"{page} on this system is UTF-8")
    assert job_run.decode_captured_bytes(raw) == text


def test_exec_tool_forwards_explicit_encoding_on_windows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Valid `encoding` reaches `run_cmd_in_job` kwargs with `errors='replace'`."""
    seen: list[dict[str, Any]] = []

    def _fake_run_cmd(cmd: str, timeout: float, kwargs: dict[str, Any]) -> tuple[int, str, str]:
        seen.append({"cmd": cmd, "timeout": timeout, "kwargs": dict(kwargs)})
        return 0, "Привет", ""

    monkeypatch.setattr("arena.mcp.tool_exec.platform.system", lambda: "Windows")
    monkeypatch.setattr("arena.mcp.tool_utils.platform.system", lambda: "Windows")
    monkeypatch.setattr("arena.mcp.tool_utils.run_cmd_in_job", _fake_run_cmd)
    run_sd = make_run_sd(bin_dir=str(tmp_path), subprocess_kwargs=lambda: {"creationflags": 5})
    res = handle_exec_tool(
        "exec.exec",
        {"cmd": "echo hi", "encoding": "cp1251", "timeout": 7},
        ctx=_stub_ctx(),
        run_sd=run_sd,
    )
    assert res is not None
    payload = json.loads(res["content"][0]["text"])
    assert payload["stdout"] == "Привет"
    assert seen[0]["kwargs"] == {"creationflags": 5, "encoding": "cp1251", "errors": "replace"}
    assert seen[0]["timeout"] == 7


def test_exec_tool_omits_encoding_kwarg_when_not_requested() -> None:
    """Legacy two-argument `run_sd(argv, timeout=...)` stubs keep working."""
    calls: list[tuple[Any, Any]] = []

    def _two_arg_runner(argv: list[str], timeout: int = 60) -> tuple[int, str, str]:
        calls.append((argv, timeout))
        return 0, "ok", ""

    res = handle_exec_tool("exec.exec", {"cmd": "echo ok"}, ctx=_stub_ctx(), run_sd=_two_arg_runner)
    assert res is not None
    assert len(calls) == 1


@pytest.mark.parametrize(("bad_encoding", "reason"), [
    ("", "non-empty"), ("   ", "non-empty"), (123, "non-empty"),
    ("not-a-real-codec-xyz", "unknown 'encoding': not-a-real-codec-xyz"),
    ("hex", "cannot decode"), ("rot13", "cannot decode"), ("idna", "cannot decode"),
    ("undefined", "cannot decode"), ("zlib", "cannot decode"),
    # Review of #742: the lookup raises `ValueError`, not `LookupError`, for these two, and it left the handler.
    ("utf-8\x00", r"ERROR: 'encoding' is not a codec name: 'utf-8\x00'"),
    ("\udcff", r"ERROR: 'encoding' is not a codec name: '\udcff'"),
])
def test_exec_tool_rejects_invalid_encoding(bad_encoding: Any, reason: str) -> None:
    """Unknown, empty, or non-string encoding is refused with isError before running."""
    ran = False

    def _never(*_args: Any, **_kwargs: Any) -> tuple[int, str, str]:
        nonlocal ran
        ran = True
        return 0, "", ""

    res = handle_exec_tool(
        "exec.exec",
        {"cmd": "echo ok", "encoding": bad_encoding},
        ctx=_stub_ctx(),
        run_sd=_never,
    )
    assert res is not None
    assert res.get("isError") is True
    assert reason in res["content"][0]["text"]
    assert res["content"][0]["text"].encode("utf-8"), "half a surrogate pair in the answer could not be sent"
    assert ran is False


def test_exec_tool_schema_declares_optional_encoding() -> None:
    """MCP `exec.exec` inputSchema lists optional string `encoding` property."""
    schema = next(t["inputSchema"] for t in MCP_TOOLS if t["name"] == "exec.exec")
    assert schema["properties"]["encoding"]["type"] == "string"
    assert "encoding" not in schema["required"]


def test_on_windows_reports_the_real_platform() -> None:
    assert job_run._on_windows() is (os.name == "nt")


@pytest.mark.parametrize(("name", "windows"), [("nt", True), ("posix", False)])
def test_windows_is_told_by_the_name_of_the_os(monkeypatch: pytest.MonkeyPatch, name: str, windows: bool) -> None:
    """The module's own `os` is replaced, not `os.name` of the process (as in tests/test_gate_survivors_630.py)."""
    monkeypatch.setattr(job_run, "os", SimpleNamespace(name=name))
    assert job_run._on_windows() is windows


@pytest.mark.usefixtures("cp866")
@pytest.mark.parametrize("cut", [1, 2, 3])
def test_utf8_cut_inside_its_last_character_stays_utf8(cut: int) -> None:
    """A command killed at its timeout: the text before the cut is not re-read as cp866."""
    whole = "Привет,\r\nмир \U0001f600".encode("utf-8")
    read = job_run.decode_captured_bytes(whole[:-cut], cut=True)
    assert (read, read.page, read.lossy) == ("Привет,\nмир \ufffd", None, True)


@pytest.mark.usefixtures("cp866")
@pytest.mark.parametrize(("cut", "text", "lossy"), [(False, "ok р", False), (True, "ok \ufffd", True)])
def test_a_last_byte_that_starts_a_utf8_character_is_cut_utf8_only_in_a_killed_command(cut: bool, text: str, lossy: bool) -> None:
    """Found by Cubic and Sourcery: `ok р` in cp866 ends with the byte 0xE0, and whole output lost its last letter."""
    read = job_run.decode_captured_bytes(b"ok \xe0", cut=cut)
    assert (read, read.lossy) == (text, lossy)


@pytest.mark.usefixtures("cp866")
def test_cp866_that_ends_like_cut_utf8_is_still_cp866() -> None:
    """The last byte of cp866 text can look like the start of a UTF-8 character; the bytes before it do not."""
    raw = "Готово: пар".encode("cp866")
    assert job_run.decode_captured_bytes(raw) == "Готово: пар"


@pytest.mark.usefixtures("cp866")
@pytest.mark.parametrize("raw", [b"a\rb\r\nc", "д\rb\r\nc".encode("cp866")], ids=["utf-8", "fallback"])
def test_a_lone_carriage_return_is_a_line_break_as_in_text_mode(raw: bytes) -> None:
    assert job_run.decode_captured_bytes(raw).endswith("\nb\nc")
    assert job_run.decode_captured_bytes(b"a\rb\r\nc", encoding="cp1251") == "a\nb\nc"


def test_a_byte_the_fallback_page_lacks_is_replaced_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(job_run, "_console_pages", lambda: ["cp1251"])
    read = job_run.decode_captured_bytes(b"\x98")
    assert (read, read.page, read.guessed, read.lossy) == ("\ufffd", "cp1251", False, True)


def test_read_back_decodes_the_file_with_the_encoding_asked_for(tmp_path: Any) -> None:
    captured = tmp_path / "out"
    captured.write_bytes("Привет ".encode("cp1251") + b"\x98\r\n")
    assert job_run._read_back(str(captured), {"encoding": "cp1251", "errors": "replace"}) == "Привет \ufffd\n"


def test_read_back_with_no_encoding_finds_the_console_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    captured = tmp_path / "out"
    captured.write_bytes("Привет\r\n".encode("cp866"))
    monkeypatch.setattr(job_run, "_console_pages", lambda: ["cp1251", "cp866"])
    assert job_run._read_back(str(captured), {"encoding": None, "errors": None}) == "Привет\n"


def test_read_back_without_errors_is_strict_for_an_explicit_encoding(tmp_path: Any) -> None:
    captured = tmp_path / "out"
    captured.write_bytes(b"\x98")
    with pytest.raises(UnicodeDecodeError):
        job_run._read_back(str(captured), {"encoding": "cp1251", "errors": None})


@pytest.mark.parametrize("system", ["Linux", "Windows"])
def test_a_runner_without_a_paired_cmd_runner_still_gets_the_encoding(monkeypatch: pytest.MonkeyPatch, system: str) -> None:
    """`bash -lc` off Windows, `cmd /c` through a bare runner on it: both carry the override and the timeout."""
    calls: list[tuple[Any, ...]] = []

    def runner(argv: list[str], timeout: int = 60, *, encoding: str | None = None) -> tuple[int, str, str]:
        calls.append((argv[0], timeout, encoding))
        return 0, "ok", ""

    monkeypatch.setattr("arena.mcp.tool_exec.platform.system", lambda: system)
    handle_exec_tool("exec.exec", {"cmd": "echo ok", "encoding": "cp1251", "timeout": 7}, ctx=_stub_ctx(), run_sd=runner)
    assert calls == [("bash" if system == "Linux" else "cmd", 7, "cp1251")]


def _sd_exec_that(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, answer: Any) -> tuple[Any, list[dict[str, Any]]]:
    """A POSIX `run_sd` whose `subprocess.run` is `answer(kwargs)`, and the keyword arguments of each call."""
    seen: list[dict[str, Any]] = []

    def fake_run(_argv: list[str], **kwargs: Any) -> Any:
        seen.append(kwargs)
        return answer(kwargs)

    monkeypatch.setattr("arena.mcp.tool_utils.platform.system", lambda: "Linux")
    monkeypatch.setattr("arena.mcp.tool_utils.subprocess.run", fake_run)
    return make_run_sd(bin_dir=str(tmp_path), subprocess_kwargs=dict), seen


def test_run_sd_reads_the_output_in_the_codec_asked_for(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """With a codec named the bytes are read here, so that a byte the codec lacks is said, not only replaced."""
    def answer(kwargs: dict[str, Any]) -> Any:
        if kwargs["text"]:
            return SimpleNamespace(returncode=0, stdout="as the locale reads it", stderr="")
        return SimpleNamespace(returncode=3, stdout="Привет\r\n".encode("cp1251"), stderr=b"\x98")

    run_sd, seen = _sd_exec_that(monkeypatch, tmp_path, answer)
    code, out, err = run_sd(["true"], timeout=3, encoding="cp1251")

    assert (code, out, out.lossy, err, err.lossy) == (3, "Привет\n", False, "\ufffd", True)
    assert run_sd(["true"], timeout=3) == (0, "as the locale reads it", "")
    assert seen == [{"capture_output": True, "text": False, "timeout": 13, "check": False},
                    {"capture_output": True, "text": True, "timeout": 13, "check": False}]


@pytest.mark.parametrize(("encoding", "carried"), [("cp1251", ("Привет", "")), (None, ("Привет".encode("cp1251"), None))])
def test_run_sd_reads_what_a_timeout_carries_in_the_codec_asked_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, encoding: str | None, carried: tuple[Any, Any],
) -> None:
    """Found by Cubic and Sourcery: POSIX leaves bytes in `TimeoutExpired`, and the answer read them as UTF-8."""
    def answer(_kwargs: dict[str, Any]) -> Any:
        raise subprocess.TimeoutExpired(["sd-exec"], 13, output="Привет".encode("cp1251"), stderr=b"" if encoding else None)

    run_sd, _seen = _sd_exec_that(monkeypatch, tmp_path, answer)
    with pytest.raises(subprocess.TimeoutExpired) as expired:
        run_sd(["true"], timeout=3, **({"encoding": encoding} if encoding else {}))

    got = (expired.value.output, expired.value.stderr)
    assert got == carried


# --- how the bytes were read, and the answer that says it ------------------------------------------------


def _how(read: job_run.ReadText) -> tuple[str | None, bool, bool]:
    return read.page, read.guessed, read.lossy


def test_utf8_read_whole_has_nothing_to_say() -> None:
    assert _how(job_run.decode_captured_bytes("Привет".encode())) == (None, False, False)


@pytest.mark.parametrize(("pages", "raw", "how"), [
    (["cp1251", "cp866"], "Привет из консоли".encode("cp866"), ("cp866", True, False)),
    (["cp1251", "cp866"], "Привет из Python".encode("cp1251"), ("cp1251", True, False)),
    (["cp866"], "Привет".encode("cp866"), ("cp866", False, False)),
    (["cp1251", "cp866"], "Привет ".encode("cp1251") + b"\x98", ("cp1251", True, True)),
])
def test_a_page_reading_names_the_page_and_says_when_it_was_a_choice(
    monkeypatch: pytest.MonkeyPatch, pages: list[str], raw: bytes, how: tuple[str, bool, bool],
) -> None:
    monkeypatch.setattr(job_run, "_console_pages", lambda: pages)
    assert _how(job_run.decode_captured_bytes(raw)) == how


@pytest.mark.parametrize(("raw", "lossy"), [("Привет".encode("cp1251"), False), (b"\x98", True)])
def test_a_codec_asked_for_says_when_bytes_were_replaced(raw: bytes, lossy: bool) -> None:
    """Found by Cubic: a codec that does not fit turned bytes into U+FFFD and nothing said so."""
    assert _how(job_run.decode_captured_bytes(raw, "cp1251", "replace")) == (None, False, lossy)


def test_a_codec_asked_for_is_read_with_the_error_policy_asked_for() -> None:
    assert job_run.decode_captured_bytes(b"\x98a", "cp1251", "ignore") == "a"
    assert _how(job_run.decode_captured_bytes(b"\x98a", "cp1251", "ignore")) == (None, False, False)


def test_a_killed_command_is_read_leniently_and_as_cut(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    asked = {"encoding": None, "errors": None}
    assert job_run._as_killed(asked, 0) is asked
    assert job_run._as_killed(asked, None) == {"encoding": None, "errors": "replace", "cut": True}

    monkeypatch.setattr(job_run, "_console_pages", lambda: ["cp866"])
    # A file for each reading: on Windows `_read_back` opens with O_TEMPORARY, and closing deletes the file.
    whole, killed = tmp_path / "whole", tmp_path / "killed"
    whole.write_bytes(b"ok \xe0")
    killed.write_bytes(b"ok \xe0")
    assert job_run._read_back(str(whole), asked) == "ok р"
    assert job_run._read_back(str(killed), job_run._as_killed(asked, None)) == "ok \ufffd"


@pytest.mark.usefixtures("cp866")
def test_a_killed_command_that_wrote_in_a_code_page_is_read_in_the_page() -> None:
    """Killed is not the same as cut: only bytes that end inside a UTF-8 character are read as cut UTF-8."""
    read = job_run.decode_captured_bytes("Привет".encode("cp866"), cut=True)
    assert (read, read.page, read.lossy) == ("Привет", "cp866", False)


@pytest.mark.usefixtures("cp866")
def test_the_argv_runner_reads_a_killed_command_as_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _Run(monkeypatch, [None, 1], wrote=("Привет, мир".encode()[:-1], b"ok \xe0"))
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        run()
    assert (caught.value.output, caught.value.output.lossy, caught.value.stderr) == ("Привет, ми\ufffd", True, "ok \ufffd")


@pytest.mark.usefixtures("cp866")
@pytest.mark.parametrize(("code", "read"), [(None, ("ok \ufffd", "")), (0, ("ok р", ""))])
def test_the_cmd_runner_reads_a_killed_command_as_cut(tmp_path: Any, code: int | None, read: tuple[str, str]) -> None:
    out, err = tmp_path / "out", tmp_path / "err"
    out.write_bytes(b"ok \xe0")
    err.write_bytes(b"")
    assert job_run._read_captured(str(out), str(err), code, {"encoding": None, "errors": None}) == read


def test_run_sd_on_windows_hands_the_encoding_to_the_job_runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    seen: list[tuple[Any, ...]] = []

    def job_runner(argv: list[str], timeout: int, kwargs: dict[str, Any]) -> tuple[int, str, str]:
        seen.append((argv, timeout, kwargs))
        return 0, "", ""

    monkeypatch.setattr("arena.mcp.tool_utils.platform.system", lambda: "Windows")
    monkeypatch.setattr("arena.mcp.tool_utils.run_in_job", job_runner)
    run_sd = make_run_sd(bin_dir=str(tmp_path), subprocess_kwargs=lambda: {"creationflags": 5})
    run_sd(["x"], timeout=3, encoding="cp1251")
    run_sd(["x"], timeout=3)

    assert seen == [(["x"], 3, {"creationflags": 5, "encoding": "cp1251", "errors": "replace"}), (["x"], 3, {"creationflags": 5})]


def _marked(text: str, **how: Any) -> job_run.ReadText:
    read = job_run.ReadText(text)
    for name, value in how.items():
        setattr(read, name, value)
    return read


@pytest.mark.parametrize(("out", "err", "decoding"), [
    ("plain", "", None),
    (_marked("utf-8"), _marked(""), None),
    (_marked("Привет", page="oem", guessed=True), _marked(""), {"stdout": {"read_as": "oem", "guessed": True}}),
    (_marked("x"), _marked("\ufffd", page="koi8-r", lossy=True), {"stderr": {"read_as": "koi8-r", "guessed": False, "lossy": True}}),
    (_marked("\ufffd", lossy=True), _marked("y", page="mbcs", guessed=True),
     {"stdout": {"lossy": True}, "stderr": {"read_as": "mbcs", "guessed": True}}),
])
def test_the_answer_says_how_output_that_is_not_plain_utf8_was_read(out: str, err: str, decoding: dict[str, Any] | None) -> None:
    """Found by Cubic: `echo ты` in cp866 came back as `вл`, and the answer looked like any other."""
    answer = json.loads(exec_answer(lambda _argv, timeout: (0, out, err), "cmd", 5))

    assert answer.get("decoding") == decoding
    assert ("decoding" in answer) is (decoding is not None)
    assert (answer["exit"], answer["stdout"], answer["stderr"]) == (0, out, err)


def test_the_answer_of_a_timeout_says_it_too() -> None:
    def runner(_argv: Any, timeout: int) -> Any:
        raise subprocess.TimeoutExpired("cmd", timeout, output=_marked("Привет \ufffd", lossy=True), stderr=_marked(""))

    answer = json.loads(exec_answer(runner, "cmd", 5))

    assert (answer["timed_out"], answer["decoding"]) == (True, {"stdout": {"lossy": True}})


# --- the standalone MCP server, whose catalogue offers `encoding` as well ---------------------------------


def test_the_standalone_server_passes_the_encoding_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Found by Sourcery: `encoding` was in the schema and the standalone handler dropped it."""
    calls: list[tuple[Any, ...]] = []

    def runner(argv: list[str], timeout: int = 60, **more: Any) -> tuple[int, str, str]:
        calls.append((argv, timeout, more))
        return 0, "ok", ""

    monkeypatch.setattr(standalone_tools, "run_sd", runner)
    standalone_tools._tool_exec_exec({"cmd": "echo ok", "encoding": "cp1251", "timeout": 7})
    standalone_tools._tool_exec_exec({"cmd": "echo ok"})

    # The argv comes from the runner's own builder: the check is that the
    # optional `encoding` is forwarded, not which shell this host has (#748).
    expected_argv = shell_argv("echo ok")
    assert calls == [(expected_argv, 7, {"encoding": "cp1251"}), (expected_argv, 60, {})]


def test_the_standalone_server_refuses_a_codec_that_cannot_decode_before_it_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(standalone_tools, "run_sd", lambda *_a, **_k: pytest.fail("the command ran"))

    answer = standalone_tools._tool_exec_exec({"cmd": "echo ok", "encoding": "hex"})

    assert answer == {"isError": True, "content": [{"type": "text", "text": "ERROR: 'encoding' cannot decode command output: hex"}]}


# --- which codecs the check lets through ------------------------------------------------------------------


def test_every_codec_python_ships_is_let_through_or_refused_in_words() -> None:
    """Asked in review whether a codec's decoder can raise something the check does not expect: none does."""
    names = sorted({module.name for module in pkgutil.iter_modules(encodings.__path__)} | set(encodings.aliases.aliases.values()))
    answers = {name: validated_encoding(name) for name in names}

    assert len(names) > 100
    assert all((codec == name and refusal is None) or (codec is None and refusal.startswith("ERROR: ")) for name, (codec, refusal) in answers.items())
    assert [validated_encoding(name) for name in ("utf-16", "utf-32", "utf-8-sig")] == [("utf-16", None), ("utf-32", None), ("utf-8-sig", None)]

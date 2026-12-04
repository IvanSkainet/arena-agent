"""Regression tests for #676: Windows console OEM decoding and exec.exec encoding override."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import Any

import pytest

from arena.exec import job_run
from arena.mcp.tool_exec import handle_exec_tool
from arena.mcp.tool_registry import MCP_TOOLS
from arena.mcp.tool_utils import make_run_sd


def _stub_ctx() -> Any:
    """Build a minimal allow-all exec tool context."""
    return SimpleNamespace(
        app_config=lambda: {"profile": "owner-shell"},
        blocked_reason=lambda _cmd: None,
        first_word=lambda cmd: cmd.strip().split()[0] if cmd.strip() else "",
        cautious_allow=set(),
    )


def test_decode_captured_bytes_prefers_strict_utf8() -> None:
    """Valid UTF-8 bytes decode as UTF-8 even when OEM fallback is cp866."""
    raw = "Привет Шя\r\n".encode("utf-8")
    assert job_run.decode_captured_bytes(raw, fallback_encoding="cp866") == "Привет Шя\n"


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
    assert job_run.decode_captured_bytes(raw, fallback_encoding="cp866") == expected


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
    assert ran is False


def test_exec_tool_schema_declares_optional_encoding() -> None:
    """MCP `exec.exec` inputSchema lists optional string `encoding` property."""
    schema = next(t["inputSchema"] for t in MCP_TOOLS if t["name"] == "exec.exec")
    assert schema["properties"]["encoding"]["type"] == "string"
    assert "encoding" not in schema["required"]


def test_on_windows_reports_the_real_platform() -> None:
    assert job_run._on_windows() is (os.name == "nt")


@pytest.mark.parametrize("cut", [1, 2, 3])
def test_utf8_cut_inside_its_last_character_stays_utf8(cut: int) -> None:
    """A command killed at its timeout: the text before the cut is not re-read as cp866."""
    whole = "Привет,\r\nмир \U0001f600".encode("utf-8")
    assert job_run.decode_captured_bytes(whole[:-cut], fallback_encoding="cp866") == "Привет,\nмир \ufffd"


def test_cp866_that_ends_like_cut_utf8_is_still_cp866() -> None:
    """The last byte of cp866 text can look like the start of a UTF-8 character; the bytes before it do not."""
    raw = "Готово: пар".encode("cp866")
    assert job_run.decode_captured_bytes(raw, fallback_encoding="cp866") == "Готово: пар"


@pytest.mark.parametrize("raw", [b"a\rb\r\nc", "д\rb\r\nc".encode("cp866")], ids=["utf-8", "fallback"])
def test_a_lone_carriage_return_is_a_line_break_as_in_text_mode(raw: bytes) -> None:
    assert job_run.decode_captured_bytes(raw, fallback_encoding="cp866").endswith("\nb\nc")
    assert job_run.decode_captured_bytes(b"a\rb\r\nc", encoding="cp1251") == "a\nb\nc"


def test_a_byte_the_fallback_page_lacks_is_replaced_not_raised() -> None:
    assert job_run.decode_captured_bytes(b"\x98", fallback_encoding="cp1251") == "\ufffd"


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


def test_run_sd_passes_the_encoding_to_sd_exec(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    seen: list[dict[str, Any]] = []

    def fake_run(_argv: list[str], **kwargs: Any) -> Any:
        seen.append(kwargs)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("arena.mcp.tool_utils.platform.system", lambda: "Linux")
    monkeypatch.setattr("arena.mcp.tool_utils.subprocess.run", fake_run)
    run_sd = make_run_sd(bin_dir=str(tmp_path), subprocess_kwargs=dict)
    run_sd(["true"], timeout=3, encoding="cp1251")
    run_sd(["true"], timeout=3)
    assert [(kw.get("encoding"), kw.get("errors")) for kw in seen] == [("cp1251", "replace"), (None, None)]

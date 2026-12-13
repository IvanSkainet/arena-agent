"""The Pyright ratchet measures or fails; it never passes without measuring (#409)."""
# Before this, `scripts/pyright_ratchet.py` printed `SKIP: pyright not
# installed on PATH` and exited 0 when Pyright was missing. CI never installed
# Pyright, so the blocking step was green for months while Pyright reported 14
# errors in arena/ against a baseline of 0.
#
# Sabotage record (each one run against the script, each one turns a test red):
#   1. `measure` returns ({}, [], "none") when Pyright is not found
#      -> test_a_missing_pyright_is_a_failure.
#   2. `read_report` returns empty counts for text that is not JSON
#      -> test_a_report_that_cannot_be_read_is_a_failure.
#   3. the exit-code check in `measure` is removed
#      -> test_a_pyright_that_crashes_is_a_failure.
#   4. `growth` compares totals instead of each file and rule
#      -> test_an_error_fixed_elsewhere_does_not_pay_for_a_new_one.
#   5. the `npm ci` step is deleted from the `quality-scan` job
#      -> test_ci_installs_pyright_before_the_ratchet.
#   6. the `pytest.importorskip("yaml")` line is put back in one test file
#      -> test_no_test_skips_itself_when_pyyaml_is_missing.
#   7. a diagnostic that is not an object is passed over
#      -> test_a_report_that_cannot_be_read_is_a_failure.
#   8. the PATH is searched before node_modules/.bin
#      -> test_the_pinned_pyright_is_used_before_one_on_path.
#   9. a count of the summary, of the baseline or the line of an error is read with `int()`, which takes
#      `true`, `"0"` and `0.9` -> test_a_report_that_cannot_be_read_is_a_failure,
#      test_a_baseline_that_cannot_be_read_is_a_failure, test_an_error_without_a_file_or_a_line_is_a_failure.
#  10. a diagnostic without a severity, or with one that is not `error`, `warning` or `information`, is
#      passed over as "not an error" -> test_a_report_that_cannot_be_read_is_a_failure.
#  11. the file or the rule of an error is read with `str()`, which makes `None` of a `null`
#      -> test_an_error_without_a_file_or_a_line_is_a_failure.
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "pyright_ratchet.py"
CI_YML = REPO / ".github" / "workflows" / "ci.yml"
FOUND = "/somewhere/pyright"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pyright_ratchet_under_test", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ratchet = _load()


def _error(file: str, rule: str, line: int = 0) -> dict[str, Any]:
    return {
        "file": str(REPO / file), "severity": "error", "rule": rule,
        "message": f"{rule} here\nsecond line", "range": {"start": {"line": line, "character": 0}},
    }


def _report(errors: list[dict[str, Any]], files: int = 774, **summary: int) -> str:
    warning = {
        "file": str(REPO / "arena/x.py"), "severity": "warning", "rule": "reportOptionalMemberAccess",
        "message": "a warning is not counted", "range": {"start": {"line": 1, "character": 0}},
    }
    note = {**warning, "severity": "information", "message": "neither is a note"}
    return json.dumps({
        "version": "1.1.414",
        "generalDiagnostics": [*errors, warning, note],
        "summary": {"filesAnalyzed": files, "errorCount": len(errors), "warningCount": 1, **summary},
    })


def _runner(stdout: str, returncode: int = 0, stderr: str = "", seen: list[Any] | None = None):
    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        if seen is not None:
            seen.extend([argv, kwargs])
        return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)
    return run


def _baseline(tmp_path: Path, errors: dict[str, dict[str, int]]) -> Path:
    path = tmp_path / "pyright_baseline.json"
    path.write_text(json.dumps({"errors": errors}), encoding="utf-8")
    return path


def _gate(tmp_path: Path, stdout: str, baseline: dict[str, dict[str, int]], returncode: int = 0) -> int:
    return ratchet.main([], which=lambda _name: FOUND, run=_runner(stdout, returncode),
                        baseline_path=_baseline(tmp_path, baseline))


# ------------------------------------------------------------ not measured

def test_a_missing_pyright_is_a_failure(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def never_run(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        raise AssertionError("nothing to run: Pyright was not found")

    code = ratchet.main([], which=lambda _name: None, run=never_run, baseline_path=_baseline(tmp_path, {}))

    assert code == 2
    err = capsys.readouterr().err
    assert "FAIL-CLOSED" in err
    assert "npm ci" in err


def test_the_real_script_fails_when_pyright_is_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Load a copy of the file in a tree with no node_modules, with a PATH that has nothing."""
    work = tmp_path / "repo"
    (work / "scripts").mkdir(parents=True)
    (work / "arena").mkdir()
    copy = work / "scripts" / SCRIPT.name
    copy.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    _baseline(work / "scripts", {})
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    spec = importlib.util.spec_from_file_location("pyright_ratchet_copy", copy)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.ROOT == work

    code = module.main([])

    captured = capsys.readouterr()
    assert code == 2
    assert "FAIL-CLOSED" in captured.err
    assert "SKIP" not in captured.out + captured.err
    assert "OK" not in captured.out


@pytest.mark.parametrize("stdout", [
    "",
    "No configuration file found.",
    "[]",
    json.dumps({"version": "1.1.414", "generalDiagnostics": []}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": [], "summary": {"errorCount": 0}}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": None, "summary": {"errorCount": 0, "filesAnalyzed": 9}}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": {}, "summary": {"errorCount": 0, "filesAnalyzed": 9}}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": [None], "summary": {"errorCount": 0, "filesAnalyzed": 9}}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": ["x"], "summary": {"errorCount": 0, "filesAnalyzed": 9}}),
    # A count that is not a whole number: `int()` reads `false` as no errors and `true` as one file.
    json.dumps({"version": "1.1.414", "generalDiagnostics": [], "summary": {"errorCount": False, "filesAnalyzed": 9}}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": [], "summary": {"errorCount": 0, "filesAnalyzed": True}}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": [], "summary": {"errorCount": "0", "filesAnalyzed": 9}}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": [], "summary": {"errorCount": 0.9, "filesAnalyzed": 9}}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": [], "summary": {"errorCount": 0, "filesAnalyzed": "9"}}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": [], "summary": {"errorCount": None, "filesAnalyzed": 9}}),
    # A diagnostic of no known severity may be an error: it is not passed over as "not an error".
    json.dumps({"version": "1.1.414", "generalDiagnostics": [{}], "summary": {"errorCount": 0, "filesAnalyzed": 9}}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": [{"severity": None}],
                "summary": {"errorCount": 0, "filesAnalyzed": 9}}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": [{"severity": "Error"}],
                "summary": {"errorCount": 0, "filesAnalyzed": 9}}),
    json.dumps({"version": "1.1.414", "generalDiagnostics": [{"severity": ["error"]}],
                "summary": {"errorCount": 0, "filesAnalyzed": 9}}),
])
def test_a_report_that_cannot_be_read_is_a_failure(tmp_path: Path, stdout: str) -> None:
    assert _gate(tmp_path, stdout, {}) == 2


@pytest.mark.parametrize("broken", [
    {"range": None},
    {"range": {"start": {}}},
    {"range": {"start": {"line": "one"}}},
    {"range": {"start": {"line": True}}},
    {"range": {"start": {"line": -1}}},
    {"file": None, "range": {"start": {"line": 1}}, "drop": "file"},
    # A file or a rule that is not a name: `str()` made the file `None` of a `null`, a key of the baseline.
    {"file": None},
    {"file": ""},
    {"file": 5},
    {"rule": None},
    {"rule": 7},
    {"rule": ""},
])
def test_an_error_without_a_file_or_a_line_is_a_failure(
    tmp_path: Path, broken: dict[str, Any], capsys: pytest.CaptureFixture[str],
) -> None:
    """It used to end in a traceback and exit 1, which is the code for "something grew"."""
    item = _error("arena/a.py", "reportCallIssue")
    item.update(broken)
    if item.pop("drop", None):
        del item["file"]
    assert _gate(tmp_path, _report([item]), {"arena/a.py": {"reportCallIssue": 1}}, returncode=1) == 2
    assert "FAIL-CLOSED" in capsys.readouterr().err


def test_an_error_that_pyright_gave_no_rule_is_counted_under_a_name_of_its_own(tmp_path: Path) -> None:
    item = _error("arena/a.py", "reportCallIssue")
    del item["rule"]
    assert _gate(tmp_path, _report([item]), {}, returncode=1) == 1
    assert _gate(tmp_path, _report([item]), {"arena/a.py": {ratchet.NO_RULE: 1}}, returncode=1) == 0


def test_a_report_about_no_files_is_a_failure(tmp_path: Path) -> None:
    """Zero errors in zero files is what a wrong target looks like."""
    assert _gate(tmp_path, _report([], files=0), {}) == 2


def test_a_summary_that_disagrees_with_the_list_is_a_failure(tmp_path: Path) -> None:
    assert _gate(tmp_path, _report([], errorCount=3), {}) == 2


@pytest.mark.parametrize("returncode", [2, 3, 4, 137, -9])
def test_a_pyright_that_crashes_is_a_failure(tmp_path: Path, returncode: int) -> None:
    """Pyright exits 0 or 1 after an analysis; a clean report beside another code is not one."""
    assert _gate(tmp_path, _report([]), {}, returncode=returncode) == 2


def test_a_pyright_that_does_not_finish_is_a_failure(tmp_path: Path) -> None:
    def run(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        raise ratchet.subprocess.TimeoutExpired(argv, 300)

    code = ratchet.main([], which=lambda _name: FOUND, run=run, baseline_path=_baseline(tmp_path, {}))
    assert code == 2


def test_a_pyright_that_cannot_start_is_a_failure(tmp_path: Path) -> None:
    def run(_argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        raise PermissionError("not executable")

    code = ratchet.main([], which=lambda _name: FOUND, run=run, baseline_path=_baseline(tmp_path, {}))
    assert code == 2


def test_output_that_is_not_utf8_is_a_failure(tmp_path: Path) -> None:
    def run(_argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    code = ratchet.main([], which=lambda _name: FOUND, run=run, baseline_path=_baseline(tmp_path, {}))
    assert code == 2


@pytest.mark.parametrize("text", [
    "", "{}", '{"errorCount": 0}', '{"errors": []}', '{"errors": {"a.py": 3}}',
    # An allowance that is not a whole number of errors.
    '{"errors": {"a.py": {"reportReturnType": true}}}', '{"errors": {"a.py": {"reportReturnType": "3"}}}',
    '{"errors": {"a.py": {"reportReturnType": 2.5}}}', '{"errors": {"a.py": {"reportReturnType": -1}}}',
])
def test_a_baseline_that_cannot_be_read_is_a_failure(tmp_path: Path, text: str) -> None:
    """The baseline of the old format (`{"errorCount": 0}`) is one of these."""
    path = tmp_path / "pyright_baseline.json"
    path.write_text(text, encoding="utf-8")
    code = ratchet.main([], which=lambda _name: FOUND, run=_runner(_report([])), baseline_path=path)
    assert code == 2


def test_a_missing_baseline_is_a_failure(tmp_path: Path) -> None:
    code = ratchet.main([], which=lambda _name: FOUND, run=_runner(_report([])),
                        baseline_path=tmp_path / "absent.json")
    assert code == 2


# ---------------------------------------------------------------- measured

def test_a_clean_report_passes_and_says_what_ran(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _gate(tmp_path, _report([]), {}) == 0
    out = capsys.readouterr().out
    assert "Pyright 1.1.414" in out
    assert "0 errors" in out


def test_errors_within_the_baseline_pass(tmp_path: Path) -> None:
    errors = [_error("arena/a.py", "reportMissingImports"), _error("arena/a.py", "reportMissingImports", 5)]
    assert _gate(tmp_path, _report(errors), {"arena/a.py": {"reportMissingImports": 2}}, returncode=1) == 0


def test_a_new_error_fails_and_is_named(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    errors = [_error("arena/a.py", "reportReturnType", line=94)]
    assert _gate(tmp_path, _report(errors), {}, returncode=1) == 1
    err = capsys.readouterr().err
    assert "arena/a.py: reportReturnType: 0 -> 1" in err
    assert "arena/a.py:95: reportReturnType: reportReturnType here" in err


def test_one_more_error_of_a_known_rule_fails(tmp_path: Path) -> None:
    errors = [_error("arena/a.py", "reportMissingImports", n) for n in range(3)]
    assert _gate(tmp_path, _report(errors), {"arena/a.py": {"reportMissingImports": 2}}, returncode=1) == 1


def test_an_error_fixed_elsewhere_does_not_pay_for_a_new_one(tmp_path: Path) -> None:
    """The total is the same as the baseline (1), and the gate is still red."""
    errors = [_error("arena/b.py", "reportCallIssue")]
    assert _gate(tmp_path, _report(errors), {"arena/a.py": {"reportMissingImports": 1}}, returncode=1) == 1


def test_another_rule_in_the_same_file_does_not_borrow_the_allowance(tmp_path: Path) -> None:
    errors = [_error("arena/a.py", "reportCallIssue")]
    assert _gate(tmp_path, _report(errors), {"arena/a.py": {"reportMissingImports": 1}}, returncode=1) == 1


def test_fewer_errors_pass_and_ask_to_lock_the_count(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _gate(tmp_path, _report([]), {"arena/a.py": {"reportMissingImports": 2}}) == 0
    assert "--write-baseline" in capsys.readouterr().out


def test_write_baseline_records_what_was_measured(tmp_path: Path) -> None:
    path = tmp_path / "pyright_baseline.json"
    errors = [_error("arena/b.py", "reportCallIssue"), _error("arena/a.py", "reportMissingImports")]
    code = ratchet.main(["--write-baseline"], which=lambda _name: FOUND,
                        run=_runner(_report(errors), 1), baseline_path=path)
    assert code == 0
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "errorCount": 2,
        "errors": {"arena/a.py": {"reportMissingImports": 1}, "arena/b.py": {"reportCallIssue": 1}},
    }


def test_write_baseline_writes_nothing_when_not_measured(tmp_path: Path) -> None:
    path = tmp_path / "pyright_baseline.json"
    code = ratchet.main(["--write-baseline"], which=lambda _name: None,
                        run=_runner(_report([])), baseline_path=path)
    assert code == 2
    assert not path.exists()


def test_pyright_reads_the_packages_of_the_running_interpreter(tmp_path: Path) -> None:
    seen: list[Any] = []
    ratchet.main(
        [], which=lambda _name: FOUND, run=_runner(_report([]), seen=seen), baseline_path=_baseline(tmp_path, {}),
    )
    assert seen[0] == [FOUND, "--pythonpath", sys.executable, "--outputjson", "arena/"]


def test_the_report_is_read_as_utf8_whatever_the_locale(tmp_path: Path) -> None:
    """Pyright writes UTF-8; a Windows console code page would misread a path or a message."""
    seen: list[Any] = []
    ratchet.main(
        [], which=lambda _name: FOUND, run=_runner(_report([]), seen=seen), baseline_path=_baseline(tmp_path, {}),
    )
    assert seen[1]["encoding"] == "utf-8"
    assert seen[1]["text"] is True


def test_the_pinned_pyright_is_used_before_one_on_path(tmp_path: Path) -> None:
    local = str(tmp_path / "node_modules" / ".bin" / "pyright")
    both = {local: local, "pyright": "/usr/bin/pyright"}
    assert ratchet.find_pyright(both.get, tmp_path, "pyright") == local
    assert ratchet.find_pyright({"pyright": "/usr/bin/pyright"}.get, tmp_path, "pyright") == "/usr/bin/pyright"
    assert ratchet.find_pyright({}.get, tmp_path, "pyright") is None


def test_on_windows_the_cmd_launcher_is_the_one_asked_for(tmp_path: Path) -> None:
    """Ask for `pyright.cmd`: the `pyright` beside it is a shell script CreateProcess cannot start."""
    asked: list[str] = []

    def which(name: str) -> str | None:
        asked.append(name)
        return None

    ratchet.find_pyright(which, tmp_path, "pyright.cmd")
    assert asked == [str(tmp_path / "node_modules" / ".bin" / "pyright.cmd"), "pyright"]
    assert ratchet.LOCAL_LAUNCHER == ("pyright.cmd" if sys.platform == "win32" else "pyright")


# ------------------------------------------------------------------ wiring

def test_the_committed_baseline_is_one_the_gate_can_read() -> None:
    baseline = ratchet.read_baseline()
    recorded = json.loads(ratchet.BASELINE.read_text(encoding="utf-8"))
    assert recorded["errorCount"] == sum(sum(rules.values()) for rules in baseline.values())
    for file in baseline:
        assert (REPO / file).is_file(), f"the baseline names {file}, which is not in the tree"


def test_the_script_has_no_way_to_skip() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "SKIP" not in code


def test_ci_installs_pyright_before_the_ratchet() -> None:
    job = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))["jobs"]["quality-scan"]
    runs = [str(step.get("run", "")) for step in job["steps"]]
    install = next((n for n, run in enumerate(runs) if "npm ci" in run), None)
    gate = next((n for n, run in enumerate(runs) if "pyright_ratchet.py" in run), None)
    assert gate is not None, "the Pyright ratchet is not in the quality-scan job"
    assert install is not None, "nothing installs Pyright in this job"
    assert install < gate, "Pyright is installed after the ratchet runs"
    assert "--ignore-scripts" in runs[install]
    assert "pyright --version" in runs[install], "the log must show which Pyright ran"
    assert any("setup-node" in str(step.get("uses", "")) for step in job["steps"][:install])
    endpoints = str(job["steps"][0]["with"]["allowed-endpoints"]).split()
    assert endpoints.count("registry.npmjs.org:443") == 1, "egress is blocked: npm ci cannot reach the registry"


def test_the_ratchet_step_cannot_be_allowed_to_fail() -> None:
    job = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))["jobs"]["quality-scan"]
    step = next(step for step in job["steps"] if "pyright_ratchet.py" in str(step.get("run", "")))
    assert "continue-on-error" not in step
    assert step["run"].strip() == "python scripts/pyright_ratchet.py"


def test_no_test_skips_itself_when_pyyaml_is_missing() -> None:
    """Refuse importorskip for PyYAML, which requirements-ci.in pins and AGENTS.md names."""
    pattern = re.compile(r"""importorskip\(\s*["']yaml["']""")
    offenders = sorted(
        path.name for path in (REPO / "tests").rglob("test_*.py")
        if path != Path(__file__).resolve() and pattern.search(path.read_text(encoding="utf-8"))
    )
    assert offenders == []

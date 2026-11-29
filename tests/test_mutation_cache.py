"""The mutation cache may save time; it may not lower the bar.

A full mutation run over ``arena/`` is ~103,000 mutants and ~26 CPU-hours,
and most of that re-proves results for code nobody touched. Caching is the
obvious fix and also the obvious way to accidentally stop testing, so the
properties that keep it honest are pinned here rather than assumed.

Measured on ``arena/files/sandbox.py``: cold run 146s, cached run 0s.

The three invariants:

* **The key covers everything that can change the verdict** -- the source,
  its guarding tests, and the mutmut version. Hashing only the source
  would let a weakened test suite ride on an old pass.
* **A miss is never a pass.** Unknown input means run it.
* **A hit still ratchets.** The cached survivor count goes through the
  same baseline comparison a fresh run would.

Sabotage record (mandatory per AGENTS.md):
  1. dropping the test files from the fingerprint
     -> test_editing_a_guarding_test_invalidates_the_entry fails.
  2. dropping the tool version
     -> test_a_different_mutmut_invalidates_the_entry fails.
  3. `lookup` returning a default entry on miss
     -> test_an_unknown_source_is_never_a_hit fails.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import mutation_cache  # noqa: E402 -- needs the path line above


@pytest.fixture(name="sandbox")
def _make_sandbox(tmp_path, monkeypatch):
    """A cache rooted in a throwaway tree with two real files."""
    root = tmp_path
    (root / "arena").mkdir()
    (root / "tests").mkdir()
    source = root / "arena" / "thing.py"
    source.write_text("def f():\n    return 1\n", encoding="utf-8")
    guard = root / "tests" / "test_thing.py"
    guard.write_text("def test_f():\n    assert True\n", encoding="utf-8")

    monkeypatch.setattr(mutation_cache, "ROOT", root)
    monkeypatch.setattr(mutation_cache, "CACHE_FILE",
                        root / "scripts_mutation_cache.json")
    monkeypatch.setattr(mutation_cache, "tool_version", lambda: "mutmut 2.5.1")
    return root, "arena/thing.py", ("tests/test_thing.py",)


# ---------------------------------------------------------------------------
# What the key must cover.
# ---------------------------------------------------------------------------

def test_an_unchanged_input_is_a_hit(sandbox):
    _, source, tests = sandbox
    mutation_cache.record(source, tests, survived=7, total=100)

    entry = mutation_cache.lookup(source, tests)

    assert entry is not None
    assert entry["survived"] == 7
    assert entry["total"] == 100


def test_editing_the_source_invalidates_the_entry(sandbox):
    root, source, tests = sandbox
    mutation_cache.record(source, tests, survived=7, total=100)

    (root / source).write_text("def f():\n    return 2\n", encoding="utf-8")

    assert mutation_cache.lookup(source, tests) is None


def test_editing_a_guarding_test_invalidates_the_entry(sandbox):
    """The subtle one. Weakening a test must not ride on an old pass.

    If the key covered only the source, deleting assertions from the
    guarding test would keep the cached "all good" forever -- which is
    the exact regression mutation testing exists to catch.
    """
    root, source, tests = sandbox
    mutation_cache.record(source, tests, survived=7, total=100)

    (root / "tests" / "test_thing.py").write_text(
        "def test_f():\n    pass\n", encoding="utf-8")

    assert mutation_cache.lookup(source, tests) is None


def test_a_different_mutmut_invalidates_the_entry(sandbox, monkeypatch):
    """A different generator produces a different mutant set."""
    _, source, tests = sandbox
    mutation_cache.record(source, tests, survived=7, total=100)

    monkeypatch.setattr(mutation_cache, "tool_version", lambda: "mutmut 3.0.0")

    assert mutation_cache.lookup(source, tests) is None


def test_adding_a_guarding_test_invalidates_the_entry(sandbox):
    root, source, tests = sandbox
    mutation_cache.record(source, tests, survived=7, total=100)

    (root / "tests" / "test_extra.py").write_text(
        "def test_x():\n    assert True\n", encoding="utf-8")

    assert mutation_cache.lookup(
        source, (*tests, "tests/test_extra.py")) is None


def test_a_missing_guard_test_does_not_hash_as_empty(sandbox):
    """A deleted test file must force a run, not resemble an empty one."""
    _, source, tests = sandbox

    present = mutation_cache.fingerprint(source, tests)
    absent = mutation_cache.fingerprint(source, ("tests/test_gone.py",))

    assert present != absent


# ---------------------------------------------------------------------------
# A miss is never a pass.
# ---------------------------------------------------------------------------

def test_an_unknown_source_is_never_a_hit(sandbox):
    _, _, tests = sandbox
    assert mutation_cache.lookup("arena/never_seen.py", tests) is None


def test_a_corrupt_cache_file_means_run_everything(sandbox):
    _, source, tests = sandbox
    mutation_cache.record(source, tests, survived=7, total=100)
    mutation_cache.CACHE_FILE.write_text("{ this is not json",
                                         encoding="utf-8")

    assert mutation_cache.lookup(source, tests) is None, (
        "a corrupt cache must degrade to 'test everything', not to "
        "'everything passed'"
    )


def test_a_truncated_cache_file_means_run_everything(sandbox):
    _, source, tests = sandbox
    mutation_cache.record(source, tests, survived=7, total=100)
    mutation_cache.CACHE_FILE.write_text("[]", encoding="utf-8")

    assert mutation_cache.lookup(source, tests) is None


def test_stale_lists_exactly_what_needs_running(sandbox):
    root, source, tests = sandbox
    targets = {source: tests}

    assert mutation_cache.stale(targets) == [source]

    mutation_cache.record(source, tests, survived=7, total=100)
    assert mutation_cache.stale(targets) == []

    (root / source).write_text("def f():\n    return 3\n", encoding="utf-8")
    assert mutation_cache.stale(targets) == [source]


# ---------------------------------------------------------------------------
# Provenance: a number with no history is a number nobody trusts.
# ---------------------------------------------------------------------------

def test_entries_record_how_they_were_obtained(sandbox):
    _, source, tests = sandbox
    mutation_cache.record(source, tests, survived=7, total=100)

    entry = json.loads(mutation_cache.CACHE_FILE.read_text())["entries"][source]

    assert entry["tests"] == list(tests)
    assert entry["tool"]
    assert entry["reason"]
    assert len(entry["fingerprint"]) == 64


def test_the_gate_still_compares_cached_results_to_the_baseline():
    """A hit must not bypass the ratchet -- that would be a way to pass
    by caching a good result and then breaking the code."""
    gate = (Path(__file__).resolve().parents[1]
            / "scripts" / "mutation_gate.py").read_text(encoding="utf-8")

    # The cached branch assigns into the same `results` dict the baseline
    # comparison reads from, rather than short-circuiting the function.
    assert "results[source] = survived" in gate
    assert "(cached)" in gate
    assert "MUTATION DEBT GREW" in gate
    cached_at = gate.index("(cached)")
    ratchet_at = gate.index("MUTATION DEBT GREW")
    assert cached_at < ratchet_at, (
        "the cached path must fall through to the baseline check"
    )


# ---------------------------------------------------------------------------
# --check gate, baseline enforcement, and preflight/CI wiring (#630).
# ---------------------------------------------------------------------------

@pytest.fixture(name="gate_sandbox")
def _gate_sandbox(sandbox, monkeypatch):
    import mutation_targets

    root, source, tests = sandbox
    (root / "scripts").mkdir(exist_ok=True)
    (root / "scripts" / "mutation_baseline.json").write_text(
        json.dumps({source: 0}), encoding="utf-8"
    )
    monkeypatch.setattr(mutation_targets, "TARGETS", {source: tests})
    return root, source, tests


def test_check_passes_when_every_target_is_recorded(gate_sandbox, capsys):
    _, source, tests = gate_sandbox
    mutation_cache.record(source, tests, survived=0, total=10)

    rc = mutation_cache.main(["--check"])

    assert rc == 0
    assert "mutation cache fresh: 1/1 targets" in capsys.readouterr().out


def test_check_fails_when_a_guarded_source_changed(gate_sandbox, capsys):
    root, source, tests = gate_sandbox
    mutation_cache.record(source, tests, survived=0, total=10)
    (root / source).write_text("def f():\n    return 99\n", encoding="utf-8")

    rc = mutation_cache.main(["--check"])
    out = capsys.readouterr().out

    assert rc == 1
    assert source in out
    assert "scripts/mutation_gate.py" in out


def test_check_fails_when_a_guarding_test_changed(gate_sandbox, capsys):
    root, source, tests = gate_sandbox
    mutation_cache.record(source, tests, survived=0, total=10)
    (root / tests[0]).write_text("def test_f():\n    pass\n", encoding="utf-8")

    rc = mutation_cache.main(["--check"])
    out = capsys.readouterr().out

    assert rc == 1
    assert source in out


def test_check_fails_when_cached_survivors_exceed_baseline(gate_sandbox, capsys):
    _, source, tests = gate_sandbox
    mutation_cache.record(source, tests, survived=2, total=10)

    rc = mutation_cache.main(["--check"])
    out = capsys.readouterr().out

    assert rc == 1
    assert source in out
    assert "exceed baseline" in out


def test_check_fails_when_baseline_is_missing(gate_sandbox, capsys):
    root, source, tests = gate_sandbox
    mutation_cache.record(source, tests, survived=0, total=10)
    (root / "scripts" / "mutation_baseline.json").unlink()

    rc = mutation_cache.main(["--check"])

    assert rc == 1
    assert "missing baseline" in capsys.readouterr().out


def test_check_fails_when_mutmut_disappears(gate_sandbox, monkeypatch, capsys):
    _, source, tests = gate_sandbox
    mutation_cache.record(source, tests, survived=0, total=10)
    monkeypatch.setattr(mutation_cache, "tool_version", lambda: "unavailable")

    rc = mutation_cache.main(["--check"])

    assert rc == 1
    assert "mutmut" in capsys.readouterr().out


def test_stale_still_only_lists_and_exits_zero(gate_sandbox, capsys):
    _, source, _ = gate_sandbox

    rc = mutation_cache.main(["--stale"])

    assert rc == 0
    assert capsys.readouterr().out.strip() == source


def test_the_freshness_check_runs_in_preflight():
    root = Path(__file__).resolve().parents[1]
    pre = (root / "scripts" / "preflight.py").read_text(encoding="utf-8")
    assert '"scripts/mutation_cache.py", "--check"' in pre
    assert 'needs="mutmut"' in pre


def test_the_freshness_check_runs_in_ci():
    root = Path(__file__).resolve().parents[1]
    ci = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "requirements-mutation.lock" in ci
    assert "python scripts/mutation_cache.py --check" in ci


def test_tool_version_returns_unavailable_when_module_is_missing(monkeypatch):
    """Non-zero stderr like `No module named mutmut` must fail closed to 'unavailable'."""
    import builtins
    from types import SimpleNamespace

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "importlib.metadata":
            raise ImportError("no metadata")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(
        mutation_cache.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="/usr/bin/python3: No module named mutmut\n",
        ),
    )
    assert mutation_cache.tool_version() == "unavailable"

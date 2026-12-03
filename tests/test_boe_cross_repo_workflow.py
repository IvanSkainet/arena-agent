"""Pinned game compatibility must exercise the real Windows transport chain."""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]
MANIFEST = REPO / "integrations" / "book_of_eternity_compatibility.json"
WORKFLOW = REPO / ".github" / "workflows" / "boe-contract.yml"
CANDIDATE = REPO / ".github" / "workflows" / "release-candidate.yml"
RUNTIMES = REPO / ".github" / "action-runtimes.json"
HARNESS = REPO / "scripts" / "boe_cross_repo_contract.py"
DOC = REPO / "docs" / "integrations" / "BOOK_OF_ETERNITY.md"
yaml = pytest.importorskip("yaml")


def _workflow(path: Path) -> dict:
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _triggers(workflow: dict) -> dict:
    value = workflow.get("on") or workflow.get(True) or {}
    assert isinstance(value, dict)
    return value


def _runs(job: dict) -> str:
    return "\n".join(str(step.get("run", "")) for step in job.get("steps", []))


def _harness() -> ModuleType:
    spec = importlib.util.spec_from_file_location("boe_cross_repo_contract", HARNESS)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_compatibility_manifest_is_exact_and_commit_pinned() -> None:
    value = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert set(value) == {
        "schemaVersion",
        "name",
        "repository",
        "defaultBranch",
        "commit",
        "protocolRevision",
        "bridgeProject",
        "controlScript",
        "contractTest",
    }
    assert value["schemaVersion"] == 1
    assert value["name"] == "The Book of Eternity: Reborn"
    assert value["repository"] == "StanislavSmetaninSSM/The-Book-of-Eternity-Reborn"
    assert value["defaultBranch"] == "main"
    # Shape, not value. The pin necessarily moves whenever the game does,
    # and boe-contract already enforces the property that matters: the
    # pinned commit must equal upstream main at release time, checked
    # against the live repository. Duplicating the SHA here added no
    # guarantee and turned every legitimate pin refresh into 15 red
    # matrix jobs -- which is what happened on #251.
    assert re.fullmatch(r"[0-9a-f]{40}", value["commit"])
    assert value["protocolRevision"] == "boe-gm-terminal-relay-v1"


def test_external_diagnostic_is_manual_or_scheduled_not_a_default_gate() -> None:
    workflow = _workflow(WORKFLOW)
    assert set(_triggers(workflow)) == {"workflow_dispatch", "schedule"}
    assert workflow["permissions"] == {}
    job = workflow["jobs"]["contract"]
    assert job["runs-on"] == "windows-latest"
    assert job["permissions"] == {"contents": "read"}
    assert job["timeout-minutes"] == 30
    # A failed optional diagnostic must still be visibly failed, not greenwashed.
    assert "continue-on-error" not in WORKFLOW.read_text(encoding="utf-8")


def test_workflow_checks_out_exact_game_pin_and_reports_upstream_drift() -> None:
    workflow = _workflow(WORKFLOW)
    job = workflow["jobs"]["contract"]
    raw = WORKFLOW.read_text(encoding="utf-8")
    run = _runs(job)
    assert "integrations/book_of_eternity_compatibility.json" in run
    assert "game_sha=$($manifest.commit)" in run
    assert "git ls-remote" in run
    assert 'Write-Warning "game pin is stale' in run
    assert 'throw "game pin is stale' not in run
    assert "git -C game rev-parse HEAD" in run
    assert "repository: ${{ steps.pin.outputs.game_repository }}" in raw
    assert "ref: ${{ steps.pin.outputs.game_sha }}" in raw
    assert "ARENA_SOURCE_SHA: ${{ github.sha }}" in raw
    assert "ref: ${{ env.ARENA_SOURCE_SHA }}" in raw
    assert "ARENA_COMMIT: ${{ env.ARENA_SOURCE_SHA }}" in raw
    assert "persist-credentials: false" in raw
    assert "cache-dependency-path: requirements-ci.txt" in raw


def test_workflow_builds_release_and_game_then_runs_real_contract() -> None:
    job = _workflow(WORKFLOW)["jobs"]["contract"]
    run = _runs(job)
    for required in (
        "scripts/make_release_zip.py",
        "scripts/verify_release_zip.py",
        "BookOfEternityGMBridge.csproj",
        "Helper_CompleteBoeTurnWritesCorrelatedTerminalSignal",
        "scripts/boe_cross_repo_contract.py",
        "arena-artifact/arena-bridge",
        "contract-evidence.json",
        "contract evidence source SHA mismatch",
        "expected three dispatches",
        "relay mailbox did not drain",
        "GM bridge process identity evidence is missing",
        "GM bridge process tree survived shutdown",
        "Arena Bridge server process survived shutdown",
        "contract runtime cleanup failed",
    ):
        assert required in run
    assert "runs-on: windows-latest" in WORKFLOW.read_text(encoding="utf-8")
    step_names = [str(step.get("name", "")) for step in job["steps"]]
    assert step_names.index("Build and verify the Arena release artifact") < step_names.index(
        "Checkout pinned game source"
    )
    assert any(
        str(step.get("uses", "")).startswith("actions/upload-artifact@")
        and step.get("if") == "always()"
        for step in job["steps"]
    )


def test_every_cross_repo_action_is_commit_pinned_and_runtime_recorded() -> None:
    raw = WORKFLOW.read_text(encoding="utf-8")
    refs = re.findall(r"uses:\s*([^\s]+)", raw)
    runtime_map = json.loads(RUNTIMES.read_text(encoding="utf-8"))
    assert refs
    for ref in refs:
        assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", ref), ref
        assert ref in runtime_map, ref
    # The pin is read from the workflow: a version bump changes it, and a copy
    # of the old one here made every such bump fail (#570).
    setup_dotnet = [ref for ref in refs if ref.startswith("actions/setup-dotnet@")]
    assert len(setup_dotnet) == 1, setup_dotnet
    assert runtime_map[setup_dotnet[0]] == "node24"


def test_release_candidate_is_independent_of_optional_game_diagnostic() -> None:
    jobs = _workflow(CANDIDATE)["jobs"]
    assert "boe-contract" not in jobs
    assert "boe-contract.yml" not in CANDIDATE.read_text(encoding="utf-8")
    assert set(jobs["attest"]["needs"]) == {"build-primary", "build-rebuild", "build-apk"}


def test_harness_defines_two_turns_then_correlated_repair_without_game_rules() -> None:
    module = _harness()
    dispatches = module._dispatches()
    assert module.PROTOCOL_REVISION == "boe-gm-terminal-relay-v1"
    assert len(dispatches) == module.EXPECTED_DISPATCH_COUNT
    assert [item.kind for item in dispatches] == ["turn", "turn", "repair"]
    assert [item.turn_number for item in dispatches] == [101, 102, 102]
    assert all("\n" in item.prompt for item in dispatches)
    first_lines = [item.prompt.splitlines()[0] for item in dispatches]
    assert len(set(first_lines)) == len(dispatches)
    assert all(len(line) >= 24 for line in first_lines)
    assert len(dispatches[0].prompt) > 2_000
    assert dispatches[1].request_id == dispatches[2].request_id

    source = HARNESS.read_text(encoding="utf-8")
    assert "arena-relay" in source
    launch = module._terminal_launch_command(
        "C:\\Python\\python.exe", Path("C:\\Arena Agent\\bin\\arena-relay"), 8765
    )
    assert launch.startswith("& ")
    assert "terminal --sender boe-game-daemon" in launch
    assert module._powershell_literal("C:\\O'Brien\\relay.py") == "'C:\\O''Brien\\relay.py'"
    assert "dispatchPrompt" in source
    assert "/v1/relay/poll?wait=25" in source
    assert "/v1/relay/reply" in source
    assert "complete_turn" in source
    assert "repair_ready" in source
    assert "remainingProcessIds" in source
    assert "shutil.rmtree(temp)" in source
    assert "temporaryDirectoryRemoved" in source
    assert not re.search(r"\bdice\b", source, flags=re.IGNORECASE)


def test_bridge_http_failure_is_bounded_and_redacts_its_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _harness()
    token = "ephemeral-contract-secret"

    class Response:
        status = 500

        @staticmethod
        def read() -> bytes:
            return json.dumps({"ok": False, "detail": "x" * 10_000, "token": token}).encode()

    class Connection:
        def request(self, *_args, **_kwargs) -> None:
            pass

        @staticmethod
        def getresponse() -> Response:
            return Response()

        def close(self) -> None:
            pass

    monkeypatch.setattr(module.http.client, "HTTPConnection", lambda *_a, **_kw: Connection())
    with pytest.raises(module.ContractFailure) as raised:
        module.BridgeHttp(8765, token).request("GET", "/failure")
    message = str(raised.value)
    assert token not in message
    assert "<redacted>" in message
    assert len(message) < 2_200


def test_harness_fails_closed_on_control_and_process_identity_mismatches() -> None:
    module = _harness()
    assert module._required_process_ids({"helperPid": 101, "shellPid": 202}) == [101, 202]
    for status in (
        {"helperPid": None, "shellPid": 202},
        {"helperPid": "101", "shellPid": 202},
        {"helperPid": 101, "shellPid": 0},
    ):
        with pytest.raises(module.ContractFailure, match="invalid"):
            module._required_process_ids(status)

    with pytest.raises(module.ContractFailure, match="only valid for"):
        module._run_control(
            "powershell.exe",
            Path("control.ps1"),
            Path("session"),
            "ready",
            environment={},
            prompt_path=Path("prompt.txt"),
        )


def test_documentation_keeps_transport_and_game_engine_boundaries_separate() -> None:
    text = DOC.read_text(encoding="utf-8")
    assert "The Book of Eternity: Reborn" in text
    assert "transport, not a second game engine" in text
    assert "integrations/book_of_eternity_compatibility.json" in text
    assert "single source of truth" in text
    assert "arena-relay terminal" in text
    flattened = " ".join(text.split())
    assert "does not implement game rules" in flattened
    assert "not called by the release-candidate workflow" in flattened
    assert "not a required dependency or acceptance gate for Arena" in flattened


def test_no_other_workflow_requires_the_optional_game_workflow() -> None:
    for path in WORKFLOW.parent.glob("*.yml"):
        if path == WORKFLOW:
            continue
        workflow = _workflow(path)
        for job in workflow.get("jobs", {}).values():
            assert not str(job.get("uses", "")).endswith("/boe-contract.yml"), path.name

"""`scripts/agentctl_extras.py update` reports what the installer it ran reported (#790)."""
# `agentctl` itself has no `update` command: `bin/agentctl update` answers "Unknown namespace: update".
# The Windows installer now refuses a Python older than 3.11 with exit code 1. The update command used to
# ignore that code and print "Update completed successfully!".
from __future__ import annotations

import types
from pathlib import Path

import pytest

from arena.agentctl_extras import maintenance

INSTALLERS = {"Windows": "install_windows_service.ps1", "Linux": "install_linux_service.sh"}


def _update(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, system: str, installer_exit: int) -> tuple[int, list[list[str]]]:
    """Run `cmd_update` on a stand-in install whose installer exits with `installer_exit`; no process is started."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / INSTALLERS[system]).write_text("", encoding="utf-8")
    ran: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> types.SimpleNamespace:
        ran.append(argv)
        return types.SimpleNamespace(returncode=installer_exit, stdout="", stderr="")

    monkeypatch.setattr(maintenance, "ROOT", tmp_path)
    monkeypatch.setattr(maintenance.platform, "system", lambda: system)
    monkeypatch.setattr(maintenance.shutil, "which", lambda _name: None)
    monkeypatch.setattr(maintenance.subprocess, "run", run)
    return maintenance.cmd_update([]), ran


@pytest.mark.parametrize("system", sorted(INSTALLERS))
def test_an_installer_that_refuses_fails_the_update_and_nothing_claims_success(
        system: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, ran = _update(monkeypatch, tmp_path, system, installer_exit=1)
    output = capsys.readouterr().out
    assert [argv[-1] for argv in ran] == [str(tmp_path / "scripts" / INSTALLERS[system])]
    assert code == 1
    assert "Update NOT completed: the installer exited with code 1" in output
    assert "completed successfully" not in output


@pytest.mark.parametrize("system", sorted(INSTALLERS))
def test_an_installer_that_succeeds_is_still_a_completed_update(
        system: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, ran = _update(monkeypatch, tmp_path, system, installer_exit=0)
    output = capsys.readouterr().out
    assert len(ran) == 1
    assert code == 0
    assert "Update completed successfully!" in output
    assert "NOT completed" not in output


# What `cmd_update` runs and says on a platform when the install has no installer script.
WITHOUT_AN_INSTALLER = {
    "Linux": ([["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "restart"]], "=== Restarting systemd services ==="),
    "Windows": ([], "Run 'update.bat' in the arena-bridge folder"),
    "Darwin": ([], "Please restart the agent services manually on this platform."),
}


@pytest.mark.parametrize("system", sorted(WITHOUT_AN_INSTALLER))
def test_without_an_installer_the_update_does_what_it_did_before_and_completes(
        system: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Splitting `cmd_update` into steps changed none of them: no installer means a restart or a hint, and exit 0."""
    commands, says = WITHOUT_AN_INSTALLER[system]
    ran: list[list[str]] = []
    monkeypatch.setattr(maintenance, "ROOT", tmp_path)
    monkeypatch.setattr(maintenance.platform, "system", lambda: system)
    monkeypatch.setattr(maintenance.shutil, "which", lambda _name: None)
    monkeypatch.setattr(maintenance.subprocess, "run", lambda argv, **_kwargs: ran.append(argv) or types.SimpleNamespace(returncode=5))
    code = maintenance.cmd_update([])
    output = capsys.readouterr().out
    assert [argv[:len(expected)] for argv, expected in zip(ran, commands)] == commands
    assert len(ran) == len(commands)
    assert says in output
    # The exit code of `systemctl` was never read, and still is not: only an installer can fail the update.
    assert code == 0
    assert "Update completed successfully!" in output

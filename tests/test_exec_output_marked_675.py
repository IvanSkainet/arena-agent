"""Output that is cut says so, at every place that cuts it (#675).

`exec.exec` over MCP returned `out[-15000:]`: the last 15,000 characters of
stdout, with nothing in the answer to say the rest was gone. On a real host a
script that printed 2000 numbered lines came back as lines 1251 to 2000 and
was read as the whole output. The same slice was in nine places.

What is held here: the rule itself (`arena.clipped_output.clipped`), and at
each of the nine places the limit it uses and the three fields it returns.
"""
from __future__ import annotations

import json
import re
import subprocess
import types
from pathlib import Path

import pytest

from arena.clipped_output import clipped
from arena.mcp import standalone_tools, tool_exec, tool_net
from arena.skills import runner

ROOT = Path(__file__).resolve().parents[1]


# --- the rule ---------------------------------------------------------------

def test_text_that_fits_is_returned_whole_and_says_so():
    assert clipped("stdout", "abc", 3) == {"stdout": "abc", "stdout_truncated": False, "stdout_chars": 3}


def test_no_output_is_an_empty_string_not_none():
    assert clipped("stderr", None, 10) == {"stderr": "", "stderr_truncated": False, "stderr_chars": 0}


def test_one_character_over_the_limit_is_cut_and_marked():
    got = clipped("stdout", "a" * 10 + "b" * 21, 30)
    assert got["stdout_truncated"] is True
    assert got["stdout_chars"] == 31
    head, marker, tail = got["stdout"].split("\n")
    assert head == "a" * 10
    assert tail == "b" * 20
    assert marker == (
        "[... 1 characters omitted: stdout was 31 characters, "
        "the first 10 and the last 20 are kept ...]"
    )


def test_head_and_tail_together_are_exactly_the_limit():
    text = "".join(chr(0x4E00 + i) for i in range(1000))  # 1000 different characters
    got = clipped("stdout", text, 100)
    kept = got["stdout"]
    marker = kept[kept.index("\n"):kept.rindex("\n") + 1]
    assert kept.replace(marker, "") == text[:33] + text[-67:]
    assert "900 characters omitted" in marker


def test_the_measurement_of_the_issue_now_shows_both_ends_and_the_size():
    # big.ps1 of the run: 2000 lines of 19 characters and a newline.
    text = "".join(f"line{n:04d} abcdefghij\n" for n in range(1, 2001))
    got = clipped("stdout", text, 15000)
    assert got["stdout"].startswith("line0001 ")
    assert got["stdout"].endswith("line2000 abcdefghij\n")
    assert got["stdout_truncated"] is True
    assert got["stdout_chars"] == 40000
    assert "25000 characters omitted" in got["stdout"]


# --- the nine places --------------------------------------------------------

class _Ctx:
    cautious_allow = ()

    def blocked_reason(self, _cmd):
        return None

    def app_config(self):
        return {}

    def first_word(self, cmd):
        return cmd.split()[0]


def _proc(out, err):
    return types.SimpleNamespace(returncode=0, stdout=out, stderr=err)


def _instead_of(monkeypatch, module, out, err, system=None):
    """Give `module` its own stand-ins for subprocess, platform and shutil.

    The module's names are replaced, not attributes of the real stdlib
    modules: a patch of `subprocess.run` itself is seen by every thread of
    the process (#230, #235).
    """
    child = types.SimpleNamespace(run=lambda *_a, **_k: _proc(out, err), TimeoutExpired=subprocess.TimeoutExpired)
    monkeypatch.setattr(module, "subprocess", child)
    if system is not None:
        monkeypatch.setattr(module, "platform", types.SimpleNamespace(system=lambda: system))
    if hasattr(module, "shutil"):
        monkeypatch.setattr(module, "shutil", types.SimpleNamespace(which=lambda _name: "/bin/bash"))


def _mcp_exec(out, err, monkeypatch):
    res = tool_exec.handle_exec_tool("exec.exec", {"cmd": "x"}, ctx=_Ctx(), run_sd=lambda *_a, **_k: (0, out, err))
    return json.loads(res["content"][0]["text"])


def _standalone_exec(out, err, monkeypatch):
    monkeypatch.setattr(standalone_tools, "run_sd", lambda *_a, **_k: (0, out, err))
    return json.loads(standalone_tools._tool_exec_exec({"cmd": "x"})["content"][0]["text"])


def _standalone_skill_run(out, err, monkeypatch):
    monkeypatch.setattr(standalone_tools, "run_local", lambda *_a, **_k: (0, out, err))
    return json.loads(standalone_tools._tool_skill_run({"name": "x"})["content"][0]["text"])


def _sudo_run(out, err, monkeypatch):
    _instead_of(monkeypatch, tool_net, out, err, system="Linux")
    return tool_net._handle_sudo_run({"cmd": "x"}, ctx=_Ctx(), run_sd=None)


def _admin_run_macos(out, err, monkeypatch):
    _instead_of(monkeypatch, tool_net, out, err, system="Darwin")
    return tool_net._handle_admin_run({"cmd": "x"}, ctx=_Ctx())


def _admin_run_windows(is_admin):
    def call(out, err, monkeypatch):
        import ctypes

        if hasattr(ctypes, "windll"):
            # Real Windows: the handler asks the system, and the system is not
            # replaced. Only the branch this process is really in can be reached.
            if bool(ctypes.windll.shell32.IsUserAnAdmin()) is not is_admin:
                pytest.skip("this process is elevated" if not is_admin else "this process is not elevated")
        else:
            # Elsewhere `ctypes.windll` does not exist, so nothing else reads it.
            shell32 = types.SimpleNamespace(IsUserAnAdmin=lambda: is_admin)
            monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(shell32=shell32), raising=False)
        _instead_of(monkeypatch, tool_net, out, err, system="Windows")
        got = tool_net._handle_admin_run({"cmd": "x"}, ctx=_Ctx())
        assert got["elevated"] is is_admin
        return got
    return call


@pytest.fixture
def skill_tree(tmp_path):
    (tmp_path / "skills" / "has-runner").mkdir(parents=True)
    (tmp_path / "skills" / "has-runner" / "run.py").write_text("print('x')\n", encoding="utf-8")
    return tmp_path


def _run_skill(name):
    def call(out, err, monkeypatch, tree):
        _instead_of(monkeypatch, runner, out, err)
        return runner.run_skill(
            name, [], skills_dir=tree / "skills", root_agent=tree, bin_dir=tree, subprocess_kwargs_fn=dict,
        )
    return call


PLACES = [
    # (name, call, stdout limit, stderr limit)
    ("mcp exec.exec", _mcp_exec, 15000, 5000),
    ("standalone exec.exec", _standalone_exec, 15000, 5000),
    ("standalone skill.run", _standalone_skill_run, 15000, 3000),
    ("sudo.run", _sudo_run, 15000, 5000),
    ("admin.run on macOS", _admin_run_macos, 15000, 5000),
    ("admin.run on Windows, elevated", _admin_run_windows(True), 15000, 5000),
    ("admin.run on Windows, through UAC", _admin_run_windows(False), 15000, 5000),
    ("skill with its own runner", _run_skill("has-runner"), 15000, 3000),
    ("skill through agentctl", _run_skill("no-such-directory"), 15000, 3000),
]


def _call(call, out, err, monkeypatch, skill_tree):
    if call.__qualname__.startswith("_run_skill"):
        return call(out, err, monkeypatch, skill_tree)
    return call(out, err, monkeypatch)


@pytest.mark.parametrize("name,call,out_limit,err_limit", PLACES, ids=[p[0] for p in PLACES])
def test_output_at_the_limit_is_whole_at_every_place(name, call, out_limit, err_limit, monkeypatch, skill_tree):
    out, err = "o" * (out_limit - 2) + "\n0", "e" * err_limit
    got = _call(call, out, err, monkeypatch, skill_tree)
    assert got["stdout"] == out
    assert got["stderr"] == err
    assert (got["stdout_truncated"], got["stdout_chars"]) == (False, out_limit)
    assert (got["stderr_truncated"], got["stderr_chars"]) == (False, err_limit)


@pytest.mark.parametrize("name,call,out_limit,err_limit", PLACES, ids=[p[0] for p in PLACES])
def test_output_one_over_the_limit_is_marked_at_every_place(name, call, out_limit, err_limit, monkeypatch, skill_tree):
    out, err = "FIRST" + "o" * (out_limit - 8) + "\n0\n0", "HEAD" + "e" * (err_limit - 7) + "TAIL"
    got = _call(call, out, err, monkeypatch, skill_tree)
    assert (got["stdout_truncated"], got["stdout_chars"]) == (True, out_limit + 1)
    assert (got["stderr_truncated"], got["stderr_chars"]) == (True, err_limit + 1)
    assert got["stdout"].startswith("FIRST") and got["stdout"].endswith("\n0\n0")
    assert got["stderr"].startswith("HEAD") and got["stderr"].endswith("TAIL")
    assert f"stdout was {out_limit + 1} characters" in got["stdout"]
    assert f"stderr was {err_limit + 1} characters" in got["stderr"]


def test_the_nine_places_no_longer_slice_the_tail_themselves():
    sliced = re.compile(r"(?:out|err|stdout|stderr)\[-\d+:\]")
    for rel in ("arena/mcp/tool_exec.py", "arena/mcp/standalone_tools.py", "arena/mcp/tool_net.py", "arena/skills/runner.py"):
        source = (ROOT / rel).read_text(encoding="utf-8")
        assert not sliced.findall(source), rel
        assert "clipped(" in source, rel


def test_a_timeout_is_still_an_exception_for_the_caller_to_report():
    # Not part of #675 (that is #677); pinned so that this change does not hide it.
    def run_sd(*_a, **_k):
        raise subprocess.TimeoutExpired(["x"], 3)

    with pytest.raises(subprocess.TimeoutExpired):
        tool_exec.handle_exec_tool("exec.exec", {"cmd": "x"}, ctx=_Ctx(), run_sd=run_sd)

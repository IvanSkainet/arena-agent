"""Pin exact observables for every surviving mutant in arena/resources/mission_identifier.py (#630)."""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from arena.resources import mission_identifier as mi


@pytest.mark.parametrize(("name", "windows"), [("nt", True), ("posix", False)])
def test_on_windows_reflects_os_name(monkeypatch, name, windows):
    """Pin _on_windows() exact os.name == 'nt' check via local module os namespace."""
    monkeypatch.setattr(mi, "os", SimpleNamespace(name=name))
    assert mi._on_windows() is windows


def test_component_units_surrogatepass_and_utf16_division(monkeypatch):
    """Pin surrogatepass encoding and integer // 2 division for UTF-16 code units."""
    monkeypatch.setattr(mi, "_on_windows", lambda: True)
    units_win = mi._component_units("abc")
    assert isinstance(units_win, int)
    assert units_win == 3
    assert mi._component_units("a\ud800b") == 3

    monkeypatch.setattr(mi, "_on_windows", lambda: False)
    assert mi._component_units("a\ud800b") == 5


def test_nt_constants_and_refusal_messages_and_boundaries():
    """Pin every Windows forbidden character, reserved device name, control char, and message."""
    assert mi._NT_FORBIDDEN_CHARS == frozenset('<>:"/\\|?*')
    assert mi._nt_refusal("XX") is None
    for ch in '<>:"/\\|?*':
        assert mi._nt_refusal(f"a{ch}b") == "contains a character Windows forbids in a name: <>:\"/\\|?*"

    assert mi._nt_refusal("a b") is None
    assert mi._nt_refusal("a\x1fb") == "contains a control character Windows forbids in a name"

    assert mi._nt_refusal("") is None
    assert mi._nt_refusal("aX") is None
    assert mi._nt_refusal("a.") == "ends with a dot or a space, which Windows drops silently"
    assert mi._nt_refusal("a ") == "ends with a dot or a space, which Windows drops silently"

    reserved = [
        "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
        *(f"COM{d}" for d in "123456789¹²³"),
        *(f"LPT{d}" for d in "123456789¹²³"),
    ]
    for name in reserved:
        assert mi._nt_refusal(name) == "is a reserved DOS device name on Windows"
        assert mi._nt_refusal(f"{name}.txt") == "is a reserved DOS device name on Windows"
        assert mi._nt_refusal(f"{name} .txt") == "is a reserved DOS device name on Windows"

    assert mi._nt_refusal("CONX") is None
    assert mi._nt_refusal("COMX") is None
    assert mi._nt_refusal("LPTX") is None


def test_not_a_single_directory_name_default_label_and_exact_messages():
    """Pin default label='mission name' and all exact single-component error strings."""
    assert mi.not_a_single_directory_name("") == "mission name cannot be empty"
    assert mi.not_a_single_directory_name("a/b") == "mission name cannot contain a path separator"
    assert mi.not_a_single_directory_name("a..b") == "mission name cannot contain '..'"
    assert mi.not_a_single_directory_name(".dot") == "mission name cannot start with a dot"


def test_unusable_directory_name_nul_surrogate_bounds_units_and_nt_prefix(monkeypatch):
    """Pin NUL message, exact 0xD800..0xDFFF surrogate bounds, unit labels, and nt_reason formatting."""
    assert mi.unusable_directory_name("a\x00b") == "mission name contains a NUL character"

    assert mi.unusable_directory_name(chr(0xD7FF)) is None
    assert mi.unusable_directory_name(chr(0xE000)) is None
    assert mi.unusable_directory_name(chr(0xD800)) == "mission name contains an unpaired surrogate"
    assert mi.unusable_directory_name(chr(0xDFFF)) == "mission name contains an unpaired surrogate"

    monkeypatch.setattr(mi, "_on_windows", lambda: False)
    assert mi.unusable_directory_name("a" * 256) == "mission name is too long: 255 bytes at most"

    monkeypatch.setattr(mi, "_on_windows", lambda: True)
    assert mi.unusable_directory_name("a" * 256) == "mission name is too long: 255 UTF-16 code units at most"
    assert mi.unusable_directory_name("CON", label="id") == "id is a reserved DOS device name on Windows"


def test_index_missions_by_id_continues_after_empty_and_duplicate(caplog):
    """Pin `continue` (not `break`) on empty keys/duplicates and exact collision warning text."""
    items = [
        {"id": "", "name": ""},
        {"id": "dup", "name": "dirA"},
        {"id": " dup ", "name": "dirB"},
        {"id": "third", "name": "dirC"},
    ]
    with caplog.at_level(logging.WARNING, logger="arena.resources.mission_identifier"):
        indexed = mi.index_missions_by_id(items)

    assert list(indexed.keys()) == ["dup", "third"]
    assert indexed["dup"]["name"] == "dirA"
    assert indexed["third"]["name"] == "dirC"
    assert [r.getMessage() for r in caplog.records] == [
        "[missions] 'dirA' and 'dirB' both resolve to the id 'dup'; keeping the first",
    ]


@pytest.mark.parametrize(
    ("item", "prefer_root", "expected"),
    [
        ({"root_mission_id": "r", "id": "i", "name": "n"}, True, "r"),
        ({"id": "i", "name": "n"}, True, "i"),
        ({"name": "n"}, True, "n"),
        ({"root_mission_id": "r", "id": "i", "name": "n"}, False, "i"),
    ],
)
def test_mission_item_id_fallback_chain(item, prefer_root, expected):
    """Pin key precedence for prefer_root=True and prefer_root=False."""
    assert mi.mission_item_id(item, prefer_root=prefer_root) == expected

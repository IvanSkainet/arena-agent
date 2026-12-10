"""The generator must prove full matrix and closure and check both locks."""
from __future__ import annotations

import io
from unittest import TestCase

import pytest

from arena import termux_requirements as refresh
from arena.termux_artifacts import usable_hashes
from arena.termux_validation import validate_closure

CHECK = TestCase()
VERSIONS = ("3.10", "3.11", "3.12", "3.13", "3.14")


def _artifact(filename, kind, requires, digest):
    return {"filename": filename, "packagetype": kind, "requires_python": requires,
            "digests": {"sha256": digest * 64}}


def test_partial_artifacts_must_cover_every_python() -> None:
    wheel = _artifact("demo-1.0-cp310-cp310-android_24_arm64_v8a.whl", "bdist_wheel", ">=3.10", "a")
    sdist = _artifact("demo-1.0.tar.gz", "sdist", ">=3.11", "b")
    CHECK.assertEqual(usable_hashes({"urls": [wheel]}, VERSIONS), [])
    CHECK.assertEqual(usable_hashes({"urls": [wheel, sdist]}, VERSIONS), ["a" * 64, "b" * 64])


def test_abi3_wheel_covers_newer_interpreters_but_not_older_ones() -> None:
    wheel = _artifact("demo-1.0-cp311-abi3-android_24_arm64_v8a.whl", "bdist_wheel", ">=3.10", "a")
    CHECK.assertEqual(usable_hashes({"urls": [wheel]}, VERSIONS), [])
    CHECK.assertEqual(usable_hashes({"urls": [wheel]}, VERSIONS[1:]), ["a" * 64])


@pytest.mark.parametrize("requirement", ["missing>=1", "demo>=2", 'missing; python_version < "3.11"'])
def test_closure_rejects_missing_or_incompatible_dependency(requirement) -> None:
    def fetch(url):
        return {"info": {"requires_dist": [requirement]}}
    with pytest.raises(RuntimeError, match="does not satisfy"):
        validate_closure([("demo", "1.0", ["a" * 64])], fetch, VERSIONS)


def test_closure_ignores_dependencies_inactive_on_every_target() -> None:
    def fetch(url):
        return {"info": {"requires_dist": ['missing; sys_platform == "win32"']}}
    validate_closure([("demo", "1.0", ["a" * 64])], fetch, VERSIONS)


def _generation(monkeypatch, tmp_path):
    main, optional, sdk = tmp_path / "main.txt", tmp_path / "optional.txt", tmp_path / "mcp.txt"
    rows, extras, sdk_rows = [("demo", "1.0", ["a" * 64])], [("extra", "1.0", ["b" * 64])], [("sdk", "1.0", ["c" * 64])]
    monkeypatch.setattr(refresh, "TARGET", main)
    monkeypatch.setattr(refresh, "OPTIONAL_TARGET", optional)
    monkeypatch.setattr(refresh, "MCP_TARGET", sdk)

    def collect_rows(packages, optional=False, versions=None):
        if optional:
            return extras
        return sdk_rows if versions else rows

    monkeypatch.setattr(refresh, "_collect_rows", collect_rows)
    monkeypatch.setattr(refresh, "_fetch", lambda url: {"info": {"requires_dist": []}})
    monkeypatch.setattr(refresh.sys, "argv", ["refresh", "--check"])
    main.write_text(refresh.render(rows))
    optional.write_text(refresh.render(extras, header=refresh.OPTIONAL_HEADER))
    sdk.write_text(refresh.render(sdk_rows, header=refresh.MCP_HEADER))
    return main, optional


def test_check_verifies_optional_lock_and_never_writes(monkeypatch, tmp_path) -> None:
    main, optional = _generation(monkeypatch, tmp_path)
    CHECK.assertEqual(refresh.main(), 0)
    original = main.read_bytes()
    optional.unlink()
    CHECK.assertEqual(refresh.main(), 1)
    CHECK.assertEqual(main.read_bytes(), original)
    CHECK.assertFalse(optional.exists())


@pytest.mark.parametrize("injection", ["--extra-index-url https://example.test\n", "unverified\n"])
def test_check_detects_injected_options_or_unpinned_requirements(monkeypatch, tmp_path, injection) -> None:
    main, _ = _generation(monkeypatch, tmp_path)
    main.write_text(main.read_text() + injection)
    CHECK.assertEqual(refresh.main(), 1)


def test_closure_failure_does_not_write_either_lock(monkeypatch, tmp_path) -> None:
    main, optional = _generation(monkeypatch, tmp_path)
    before = (main.read_bytes(), optional.read_bytes())
    monkeypatch.setattr(refresh.sys, "argv", ["refresh"])
    monkeypatch.setattr(refresh, "_fetch", lambda url: {"info": {"requires_dist": ["missing>=1"]}})
    CHECK.assertEqual(refresh.main(), 2)
    CHECK.assertEqual((main.read_bytes(), optional.read_bytes()), before)


@pytest.mark.parametrize("unresolved", ["main", "optional", "sdk"])
def test_a_lock_that_cannot_be_resolved_stops_the_generation_before_anything_is_written(monkeypatch, tmp_path, unresolved) -> None:
    """One package without an answer from PyPI, in any of the three locks: exit 2, and all three files stay as they were."""
    main_lock, optional_lock = _generation(monkeypatch, tmp_path)
    locks = (main_lock, optional_lock, tmp_path / "mcp.txt")
    before = [lock.read_bytes() for lock in locks]
    resolved = refresh._collect_rows

    def collect_rows(packages, optional=False, versions=None):
        asked = "main"
        if optional:
            asked = "optional"
        elif versions:
            asked = "sdk"
        return None if asked == unresolved else resolved(packages, optional=optional, versions=versions)

    monkeypatch.setattr(refresh, "_collect_rows", collect_rows)
    monkeypatch.setattr(refresh.sys, "argv", ["refresh"])
    CHECK.assertEqual(refresh.main(), 2)
    CHECK.assertEqual([lock.read_bytes() for lock in locks], before)


def test_malformed_json_follows_controlled_collect_failure(monkeypatch, capsys) -> None:
    monkeypatch.setattr(refresh, "_open_pypi", lambda *args, **kwargs: io.BytesIO(b'not JSON'))
    CHECK.assertIsNone(refresh._collect_rows(("demo",)))
    CHECK.assertIn("FAILED", capsys.readouterr().err)


def test_fetch_preserves_stdlib_https_proxy_handling(monkeypatch) -> None:
    import urllib.request

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:8080")
    opener = refresh._pypi_opener()
    proxies = [vars(handler)["proxies"].get("https") for handler in vars(opener)["handlers"]
               if isinstance(handler, urllib.request.ProxyHandler)]
    CHECK.assertIn("http://proxy.example.test:8080", proxies)
    calls = []

    def open_request(request, timeout):
        calls.append((request.full_url, timeout))
        return io.BytesIO(b'{}')
    monkeypatch.setattr(opener, "open", open_request)
    monkeypatch.setattr(refresh, "_pypi_opener", lambda: opener)
    CHECK.assertEqual(refresh._fetch("https://pypi.org/pypi/demo/json"), {})
    CHECK.assertEqual(calls, [("https://pypi.org/pypi/demo/json", refresh.TIMEOUT_S)])


@pytest.mark.parametrize("marker", ['sys_platform == "android"', 'python_version == "3.10"'])
def test_target_active_markers_cannot_use_runner_environment(marker) -> None:
    def fetch(url):
        return {"info": {"requires_dist": ["missing; " + marker]}}
    with pytest.raises(RuntimeError, match="does not satisfy"):
        validate_closure([("demo", "1.0", [])], fetch, VERSIONS)


@pytest.mark.parametrize("marker", ['python_full_version >= "3.11.4"',
                                    'implementation_version >= "3.11.4"'])
def test_unknown_patch_markers_block_generation(marker) -> None:
    def fetch(url):
        return {"info": {"requires_dist": ["missing; " + marker]}}
    with pytest.raises(RuntimeError, match="cannot prove"):
        validate_closure([("demo", "1.0", [])], fetch, VERSIONS)


@pytest.mark.parametrize("tag", ["cp314-cp314t", "cp314-cp313", "cp3-abi3", "cp3x-abi3"])
def test_incompatible_or_malformed_abi_cannot_supply_coverage(tag) -> None:
    wheel = _artifact("demo-1.0-" + tag + "-android_24_arm64_v8a.whl", "bdist_wheel", ">=3.10", "a")
    CHECK.assertEqual(usable_hashes({"urls": [wheel]}, ("3.14",)), [])


@pytest.mark.parametrize("url", ["https://evil.test/x", "http://pypi.org/x", "ftp://pypi.org/x",
                                 "https://pypi.org/pypi/redirected/json"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_cannot_supply_metadata(url, status) -> None:
    import urllib.error
    import urllib.request

    request = urllib.request.Request("https://pypi.org/pypi/demo/json")
    opener = refresh._pypi_opener()
    CHECK.assertFalse(any(isinstance(handler, urllib.request.HTTPRedirectHandler)
                          for handler in vars(opener)["handlers"]))
    with pytest.raises(urllib.error.HTTPError) as raised:
        opener.error("http", request, io.BytesIO(b'untrusted'), status, "Redirect", {"Location": url})
    CHECK.assertEqual(raised.value.code, status)


@pytest.mark.parametrize("metadata", [{}, {"info": {}}, {"info": {"requires_dist": "missing"}},
                                      {"info": {"requires_dist": [7]}}])
def test_unknown_dependency_metadata_fails_closed(metadata) -> None:
    with pytest.raises(RuntimeError, match="dependency metadata"):
        validate_closure([("demo", "1.0", [])], lambda url: metadata, VERSIONS)


def test_unbounded_abi_suffix_is_rejected_without_integer_conversion() -> None:
    wheel = _artifact("demo-1.0-cp3" + "9" * 5000 + "-abi3-android_24_arm64_v8a.whl",
                      "bdist_wheel", ">=3.10", "a")
    CHECK.assertEqual(usable_hashes({"urls": [wheel]}, ("3.14",)), [])


@pytest.mark.parametrize("platform", ["android_25_arm64_v8a", "android_37_arm64_v8a",
                                      "android_24_x86_64", "android_aarch64",
                                      "not_android_24_arm64_v8a", "android_0_aarch64"])
def test_wheel_only_release_above_api_floor_or_wrong_platform_is_unusable(platform):
    wheel = _artifact(f"demo-1.0-py3-none-{platform}.whl", "bdist_wheel", ">=3.10", "a")
    CHECK.assertEqual(usable_hashes({"info": {}, "urls": [wheel]}, ("3.10",)), [])


def test_py3_none_android_wheel_at_api_floor_is_usable():
    wheel = _artifact("demo-1.0-py3-none-android_24_arm64_v8a.whl", "bdist_wheel", ">=3.10", "a")
    CHECK.assertEqual(usable_hashes({"info": {}, "urls": [wheel]}, ("3.10",)), ["a" * 64])


def test_wheel_tags_never_accept_unicode_digits():
    from arena import termux_artifacts

    CHECK.assertFalse(termux_artifacts._platform_matches("android_٢٤_arm64_v8a"))
    CHECK.assertFalse(termux_artifacts._stable_abi_interpreter("cp3٣", "3.10"))


@pytest.mark.parametrize("interpreter,abi", [
    ("cp315", "cp315"), ("cp316", "cp316"), ("py315", "none"), ("py316", "none"),
])
def test_published_future_wheel_hash_is_retained_without_supplying_matrix_coverage(interpreter, abi):
    source = _artifact("demo-1.0.tar.gz", "sdist", ">=3.10", "a")
    wheel = _artifact(f"demo-1.0-{interpreter}-{abi}-any.whl",
                      "bdist_wheel", ">=3.10", "b")
    CHECK.assertEqual(usable_hashes({"urls": [source, wheel]}, VERSIONS), ["a" * 64, "b" * 64])
    CHECK.assertEqual(usable_hashes({"urls": [wheel]}, VERSIONS), [])


@pytest.mark.parametrize("change", [
    {"yanked": True}, {"requires_python": "<3.15"}, {"requires_python": ">=>3.10"},
    {"filename": "demo-1.0-cp315-cp315t-android_24_arm64_v8a.whl"},
    {"filename": "demo-1.0-py315-abi3-any.whl"},
    {"filename": "demo-1.0-cp315-cp315-android_25_arm64_v8a.whl"},
])
def test_extra_wheel_hash_still_requires_valid_metadata_platform_and_abi(change):
    source = _artifact("demo-1.0.tar.gz", "sdist", ">=3.10", "a")
    wheel = _artifact("demo-1.0-cp315-cp315-android_24_arm64_v8a.whl",
                      "bdist_wheel", ">=3.10", "b")
    wheel.update(change)
    CHECK.assertEqual(usable_hashes({"urls": [source, wheel]}, VERSIONS), ["a" * 64])


def _extra_fetch(url):
    if "/client/" in url:
        return {"info": {"requires_dist": ["tool[crypto]>=1"]}}
    if "/tool/" in url:
        return {"info": {
            "requires_dist": ['lib>=3; extra == "crypto"', 'other; extra == "dev"'],
            "provides_extra": ["crypto", "dev"],
        }}
    raise AssertionError(url)


def test_extra_dependencies_are_checked_against_the_selected_lock() -> None:
    rows = [("client", "1.0", ["a" * 64]), ("tool", "1.0", ["a" * 64])]
    validate_closure(rows, _extra_fetch, VERSIONS, installed=[("lib", "3.1", [])])


def test_missing_dependency_of_a_requested_extra_fails_closed() -> None:
    rows = [("client", "1.0", ["a" * 64]), ("tool", "1.0", ["a" * 64])]
    with pytest.raises(RuntimeError, match="does not satisfy"):
        validate_closure(rows, _extra_fetch, VERSIONS)


def test_a_requested_extra_the_selected_release_does_not_provide_fails_closed() -> None:
    def fetch(url):
        if "/client/" in url:
            return {"info": {"requires_dist": ["tool[crytpo]>=1"]}}
        return _extra_fetch(url)

    rows = [("client", "1.0", ["a" * 64]), ("tool", "1.0", ["a" * 64])]
    with pytest.raises(RuntimeError, match="does not provide extra: crytpo"):
        validate_closure(rows, fetch, VERSIONS, installed=[("lib", "3.1", [])])


def test_pinned_package_resolves_to_the_pinned_release_only(monkeypatch) -> None:
    requested = []

    def fetch(url):
        requested.append(url)
        return {"urls": [_artifact("mcp-2.3.0.tar.gz", "sdist", ">=3.10", "c")]}

    monkeypatch.setattr(refresh, "_fetch", fetch)
    assert refresh.collect("mcp") == ("2.3.0", ["c" * 64])
    assert requested == ["https://pypi.org/pypi/mcp/2.3.0/json"]


def test_check_fails_when_the_sdk_lock_is_stale_and_writes_nothing(monkeypatch, tmp_path) -> None:
    """The third lock is checked like the other two."""
    _generation(monkeypatch, tmp_path)
    sdk = tmp_path / "mcp.txt"
    sdk.write_text(sdk.read_text() + "unverified\n")
    before = sdk.read_bytes()
    assert refresh.main() == 1
    assert sdk.read_bytes() == before


def test_a_run_without_check_writes_the_sdk_lock_with_its_own_header(monkeypatch, tmp_path) -> None:
    """Regeneration produces all three files, and the SDK file says what it is."""
    _generation(monkeypatch, tmp_path)
    monkeypatch.setattr(refresh, "ROOT", tmp_path)
    monkeypatch.setattr(refresh.sys, "argv", ["refresh"])
    (tmp_path / "mcp.txt").unlink()
    assert refresh.main() == 0
    assert "sdk==1.0" in (tmp_path / "mcp.txt").read_text()
    assert "The MCP SDK and what it needs" in (tmp_path / "mcp.txt").read_text()


def test_the_sdk_lock_is_selected_for_python_311_and_newer(monkeypatch) -> None:
    """#790 put the floor on the SDK matrix: both selectors take 3.11, each still names its own."""
    release = {"urls": [_artifact("demo-2.0.tar.gz", "sdist", ">=3.11", "d")]}
    project = {"releases": {"2.0": [{"yanked": False}]}}
    monkeypatch.setattr(refresh, "_fetch", lambda url: release if url.endswith("/2.0/json") else project)
    assert refresh.collect("demo", refresh.MCP_PYTHON_VERSIONS) == ("2.0", ["d" * 64])
    assert refresh.collect("demo") == ("2.0", ["d" * 64])

    too_new = {"urls": [_artifact("demo-3.0.tar.gz", "sdist", ">=3.12", "e")]}
    only_new = {"releases": {"3.0": [{"yanked": False}]}}
    monkeypatch.setattr(refresh, "_fetch", lambda url: too_new if url.endswith("/3.0/json") else only_new)
    with pytest.raises(RuntimeError, match="3.11, 3.12"):
        refresh.collect("demo", refresh.MCP_PYTHON_VERSIONS)
    with pytest.raises(RuntimeError, match="3.11, 3.12"):
        refresh.collect("demo")
    # The two matrices are the same today, so only a matrix of the caller's shows that it is the one used.
    assert refresh.collect("demo", ("3.12", "3.13")) == ("3.0", ["e" * 64])


def test_the_sdk_packages_are_not_in_the_mandatory_lists() -> None:
    """The main lock stays what every phone can install: nothing of the SDK, nothing listed twice."""
    mandatory = {name.replace("_", "-") for name in (*refresh.DIRECT, *refresh.TRANSITIVE)}
    assert not mandatory & set(refresh.MCP)
    assert "3.10" not in refresh.MCP_PYTHON_VERSIONS

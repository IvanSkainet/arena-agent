"""Validate selected metadata against the complete on-device dependency lock."""
from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from packaging.requirements import Requirement
else:
    try:
        from packaging.requirements import Requirement
    except ImportError:
        from pip._vendor.packaging.requirements import Requirement


def _name(value: str) -> str:
    return value.lower().replace("_", "-").replace(".", "-")


def _environment(version: str, system: str, platform: str) -> dict[str, str]:
    """Build one reproducible target, not the generator host's environment."""
    return {"implementation_name": "cpython", "implementation_version": version + ".0",
            "os_name": "posix", "platform_machine": "aarch64", "platform_release": "",
            "platform_system": system, "platform_version": "",
            "python_full_version": version + ".0", "python_version": version,
            "platform_python_implementation": "CPython", "sys_platform": platform, "extra": ""}


def _environments(versions: tuple[str, ...], extra: str = ""):
    for version in versions:
        for system, platform in (("Android", "android"), ("Linux", "linux")):
            env = _environment(version, system, platform)
            env["extra"] = extra
            yield env


def _check_marker(marker: str) -> None:
    """Refuse conditions whose truth depends on an unspecified device build."""
    if any(key in marker for key in ("platform_release", "platform_version",
                                     "python_full_version", "implementation_version")):
        raise RuntimeError(f"cannot prove device-specific dependency marker: {marker}")


def _active(requirement: Requirement, versions: tuple[str, ...], extra: str = "") -> bool:
    if requirement.marker is None:
        return True
    _check_marker(str(requirement.marker))
    return any(requirement.marker.evaluate(env) for env in _environments(versions, extra))


def _satisfied(requirement: Requirement, known: dict[str, str]) -> None:
    version = known.get(_name(requirement.name))
    if version is None or not requirement.specifier.contains(version, prereleases=True):
        raise RuntimeError(f"selected lock does not satisfy {requirement}")


def _extra_dependencies(detail: dict, package: str, extras: set[str],
                        versions: tuple[str, ...]) -> list[Requirement]:
    """Dependencies that the requested extras of a selected release add."""
    selected = []
    for text in _requirements(detail, package):
        dependency = Requirement(text)
        if dependency.marker is None or "extra" not in str(dependency.marker):
            continue
        if any(_active(dependency, versions, extra) for extra in extras):
            selected.append(dependency)
    return selected


def _check_extras_provided(requirement: Requirement, detail: dict) -> None:
    provided = {_name(extra) for extra in _requirement_list(detail["info"].get("provides_extra"), requirement.name)}
    missing = [extra for extra in requirement.extras if _name(extra) not in provided]
    if missing:
        raise RuntimeError(f"selected release of {requirement.name} does not provide extra: {', '.join(sorted(missing))}")


def _validate_extra(requirement: Requirement, known: dict[str, str], versions: tuple[str, ...],
                    fetch: Callable[[str], dict]) -> None:
    detail = fetch(f"https://pypi.org/pypi/{requirement.name}/{known[_name(requirement.name)]}/json")
    dependencies = _extra_dependencies(detail, requirement.name, requirement.extras, versions)
    _check_extras_provided(requirement, detail)
    for dependency in dependencies:
        if dependency.url or dependency.extras:
            raise RuntimeError(f"unsupported dependency URL/extras in selected release: {dependency}")
        _satisfied(dependency, known)


def _validate_requirement(
    text: str, known: dict[str, str], versions: tuple[str, ...], fetch: Callable[[str], dict],
) -> None:
    requirement = Requirement(text)
    if not _active(requirement, versions):
        return
    if requirement.url:
        raise RuntimeError(f"unsupported dependency URL in selected release: {requirement}")
    _satisfied(requirement, known)
    if requirement.extras:
        _validate_extra(requirement, known, versions, fetch)


def _requirement_list(value, package: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise RuntimeError(f"invalid dependency metadata for {package}")
    return value


def _requirements(detail: dict, package: str) -> list[str]:
    info = detail.get("info")
    if not isinstance(info, dict) or "requires_dist" not in info:
        raise RuntimeError(f"missing dependency metadata for {package}")
    return _requirement_list(info["requires_dist"], package)


def validate_closure(
    rows: list[tuple[str, str, list[str]]], fetch: Callable[[str], dict],
    versions: tuple[str, ...], *, installed: list[tuple[str, str, list[str]]] | None = None,
) -> None:
    """Validate real requires_dist without executing downloaded package code."""
    known = {_name(package): version for package, version, _ in [*(installed or []), *rows]}
    for package, version, _ in rows:
        detail = fetch(f"https://pypi.org/pypi/{package}/{version}/json")
        for requirement in _requirements(detail, package):
            _validate_requirement(requirement, known, versions, fetch)

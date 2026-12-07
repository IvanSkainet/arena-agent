"""Create private missing parents and pin POSIX directory components without links.

Existing shared parents are validated, never chmodded. Keep the descriptor open
through the file operation: checking a pathname and closing it is not a lease.
Windows lacks Python dir_fd operations; deployment ACLs remain authoritative.
"""
from __future__ import annotations

import contextlib
import errno
import os
import secrets
import stat
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

# Android forbids hard links to applications: the Python built for it has no
# os.link at all, and link() itself answers EACCES there (#768).
_os_link = getattr(os, "link", None)
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
# What link() answers where hard links are not to be had: Android (EACCES),
# a file system without them (EPERM, or "operation not supported").
_NO_HARD_LINKS = frozenset({errno.EACCES, errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP})
_LINK_KEYWORDS = frozenset({"src_dir_fd", "dst_dir_fd", "follow_symlinks"})


def _child_directory(parent_fd: int, name: str, flags: int) -> int:
    try:
        return os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        return os.open(name, flags, dir_fd=parent_fd)


def is_linked_path(path: Path) -> bool:
    """Reject all Windows reparse tags, including on Python before 3.12."""
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(metadata.st_mode) or bool(getattr(metadata, "st_reparse_tag", 0))


def _windows_components(path: Path) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        try:
            current.mkdir(mode=0o700)
        except FileExistsError:
            pass
        if is_linked_path(current):
            raise OSError("refusing a linked private parent")
        if not current.is_dir():
            raise NotADirectoryError(str(current))


@contextlib.contextmanager
def pinned_directory(path: Path) -> Generator[int | None, None, None]:
    absolute = Path(os.path.abspath(path))
    if os.name == "nt":
        _windows_components(absolute)
        yield None
        return
    # O_PATH/O_SEARCH needs only search permission, retaining legitimate 0300
    # state directories without granting owner read access for known files.
    access = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))
    flags = access | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(absolute.anchor, flags)
    try:
        for part in absolute.parts[1:]:
            child = _child_directory(fd, part, flags)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def create_staged_file(target: Path, parent_fd: int | None) -> tuple[int, Path]:
    if parent_fd is None:
        fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
        return fd, Path(name)
    name = f".{target.name}.{secrets.token_hex(16)}.tmp"
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600, dir_fd=parent_fd)
    return fd, target.parent / name


def unlink_staged(path: Path, parent_fd: int | None) -> None:
    if parent_fd is None:
        path.unlink()
    else:
        os.unlink(path.name, dir_fd=parent_fd)


def directory_matches(path: Path, parent_fd: int | None) -> bool:
    if parent_fd is None:
        return True
    try:
        current = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    pinned = os.fstat(parent_fd)
    return (current.st_dev, current.st_ino) == (pinned.st_dev, pinned.st_ino)


def link_without_replacing(source: Any, destination: Any, **kwargs: Any) -> None:
    """Publish a staged file under its final name: atomically, and never over an existing file."""
    # Takes what os.link takes and is a hard link wherever the system has one.
    # Where it has none, the staged file is moved with
    # renameat2(RENAME_NOREPLACE): the same guarantee, a second publisher gets
    # FileExistsError, and the staged name no longer exists afterwards.
    if _os_link is None:
        _rename_without_replacing(source, destination, kwargs)
        return
    try:
        _os_link(source, destination, **kwargs)
    except OSError as refused:
        if os.name == "nt" or refused.errno not in _NO_HARD_LINKS:
            raise
        _rename_after_refusal(refused, source, destination, kwargs)


def _rename_after_refusal(refused: OSError, source: Any, destination: Any, kwargs: dict[str, Any]) -> None:
    try:
        _rename_without_replacing(source, destination, kwargs)
    except FileExistsError:
        raise
    except OSError as unavailable:
        # The last failure says what the system lacks; the refusal of the link stays in the chain.
        raise unavailable from refused


def _rename_without_replacing(source: Any, destination: Any, kwargs: dict[str, Any]) -> None:
    unexpected = sorted(kwargs.keys() - _LINK_KEYWORDS)
    if unexpected:
        # os.link refuses a keyword it does not know; a misspelt dir_fd must
        # not publish relative to the working directory here either.
        raise TypeError(f"link_without_replacing() got an unexpected keyword argument {unexpected[0]!r}")
    destination_fd = kwargs.get("dst_dir_fd")
    result = _renameat2()(
        _directory(kwargs.get("src_dir_fd")), os.fsencode(source),
        _directory(destination_fd), os.fsencode(destination), _RENAME_NOREPLACE,
    )
    if result != 0:
        import ctypes

        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), os.fspath(source), None, os.fspath(destination))
    _keep_private(destination, destination_fd)


def _directory(descriptor: int | None) -> int:
    return _AT_FDCWD if descriptor is None else descriptor


def _keep_private(name: Any, parent_fd: int | None) -> None:
    # Some file systems reset the mode across a rename (AGENTS.md, file-mode
    # discipline). The mode is set through a descriptor of the file itself,
    # so a name swapped in afterwards is never the one that is changed.
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)


def _renameat2() -> Any:
    # bionic exports renameat2 from Android 11 (API 30); glibc from 2.28.
    unavailable = "publishing without replacement needs hard links or renameat2 (on Android: version 11 or newer)"
    if os.name == "nt":
        raise OSError(errno.ENOSYS, unavailable)
    import ctypes

    try:
        function = ctypes.CDLL(None, use_errno=True).renameat2
    except (AttributeError, OSError) as missing:
        raise OSError(errno.ENOSYS, unavailable) from missing
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    return function

"""File path sandbox helpers for upload/download endpoints.

Security posture (v4.42.0 hardening pass)
-----------------------------------------

Every file-touching REST endpoint (upload / download / view /
edit / create) routes through the validators in this module.
Two independent layers of defence:

1. **Home-scope check.** ``resolve_home_path`` resolves the
   requested path through ``expanduser`` + ``resolve`` (which
   follows symlinks) and rejects anything outside the caller’s home,
   the workspace root and the agent state directory. Blocks classic path
   traversal and symlinks that escape all allowed trees.
2. **Sensitive-file blocklist.** Even inside the user's home,
   certain files must never be readable / writable via the
   HTTP surface:

   * The bridge's own token file (``token.txt``): reading it
     hands the caller the master bearer that would otherwise
     be revocable.
   * User-scoped credentials (``.ssh/*``, ``.aws/credentials``,
     ``.gnupg/**``, ``.docker/config.json``, ``.netrc``,
     ``.git-credentials``, browser password stores).
   * Shell history that commonly contains pasted secrets
     (``.bash_history``, ``.zsh_history``, ``.python_history``).
   * The user account database of the bridge itself
     (``users.json``).

   These are matched **both** by basename (backward compat with
   ``SENSITIVE_FILE_BASENAMES``) **and** by dotted-prefix
   (``.ssh/authorized_keys``, ``.aws/credentials/main``, and
   nested paths inside these directories). The prefix check is
   the v4.42.0 addition -- pre-v4.42.0 only basenames were
   blocked, which meant ``.ssh/authorized_keys`` was readable
   and writable via ``fs.view`` / ``fs.edit``.

3. **Endpoint-parity.** Pre-v4.42.0, ``validate_download_target``
   did the home-scope check but skipped the sensitive-basename
   check that ``validate_view_target`` performed. Any authed
   agent could ``GET /v1/download?path=token.txt`` and retrieve
   the master token. v4.42.0 makes ``validate_download_target``
   run the same sensitivity check as ``validate_view_target``
   so the sub-agent role model (multi-agent tokens introduced
   in v3.86.0) actually holds.

Threat model
------------

The blocklist is meant to survive the following adversaries:

* **Authed narrow-scope agent** (multi-agent bearer token with
  limited role) trying to escalate by exfiltrating the master
  token or credential material.
* **Authed operator** who accidentally aims a script at a
  credential file (``curl -X GET .../v1/download?path=.ssh/id_ed25519``
  in a debug session).
* **Compromised web extension / browser** presenting a stolen
  bearer, walking the filesystem for anything valuable.

It is NOT meant to defend against a caller with shell
access to the bridge host itself -- at that point they can
read the files directly. The blocklist is about the HTTP
surface being no more permissive than the shell would be for
an unprivileged account.
"""
from __future__ import annotations

import errno
import os
from pathlib import Path, PurePath

from arena.home import agent_home
from arena.resources.mission_identifier import NAME_MAX_UNITS, _component_units, _on_windows


def jail_roots(home: Path, root: Path, extra_roots: tuple[Path, ...] | None = None) -> tuple[Path, ...]:
    """Allowed caller-home, workspace and agent-state trees.

    The agent's own state directory is included for #B-030.

    An agent that cannot read the queue it just wrote, or the workspace it was
    pointed at, is not being kept safe -- it is being kept blind. ``extra_roots``
    replaces the state directory for callers that need a different third tree.
    """
    additional = (agent_home(),) if extra_roots is None else extra_roots
    return (home, root, *additional)


def inside_any(resolved: Path, allowed: tuple[Path, ...]) -> bool:
    """Is `resolved` one of `allowed` or below one of them?

    `Path.relative_to` answers this with `ValueError`, which mixes "outside" in
    with every other reason a comparison can fail; a membership test says
    "outside" and nothing else.
    """
    return any(resolved == one.resolve() or one.resolve() in resolved.parents for one in allowed)


def _validate_target(target: str, root: Path) -> tuple[Path, None] | tuple[None, str]:
    """The caller's string as a path, or why it is not one.

    Every refusal here is the caller's to correct: a missing or traversing
    path, an embedded NUL (`resolve()` answers it with `ValueError`, which the
    boundary check would read as "outside the home" -- a 403 about a question
    nobody asked, the same call `usable_cwd` makes since #270), and a name that
    cannot be expanded (`~Qm` names a user with no home and `expanduser`
    answers that with `RuntimeError` -- a 500 out of a fixable request, #290).
    """
    if not target:
        return None, "missing path"
    if ".." in Path(target).parts:
        return None, "path traversal not allowed"
    if "\x00" in target:
        return None, "path is not a usable path (embedded NUL)"
    try:
        target_path = Path(target).expanduser()
    except (RuntimeError, OSError, ValueError) as exc:
        return None, f"path is not a usable path ({type(exc).__name__})"
    return (target_path if target_path.is_absolute() else root / target_path), None


TOO_LONG_ERROR = "path is not a usable path (a name in it, or the whole path, is too long)"


# `Path.exists()` and `Path.is_file()` answer False for a path that is not
# there and raise `OSError: [Errno 36] File name too long` for one that cannot
# be there, so every validator below that asks them turned such a request into
# a 500 (#650). The filesystem is asked, because the limit and the unit it is
# counted in are the filesystem's: bytes on ext4, something else elsewhere,
# and a name of bytes that are not text is one byte each on disk whatever its
# length as a string (review of #660: a fixed count of 255 refused names the
# filesystem takes).
#
# * `lstat` of the path answers for the whole path and for every name whose
#   parent exists.
# * Under a parent that does not exist the filesystem says "not found" and
#   nothing about the names after it; create and upload then accepted the path
#   and failed in `mkdir` or the write. Each of those names is asked about in
#   the nearest directory that does exist, which is where it would be made.
#
# On Windows the refusal of a long name does not come as `ENAMETOOLONG`, so
# there the names are counted, in the UTF-16 units NTFS counts in. The anchor
# (a drive, or the server and share of a UNC path) is not a name.
#
# Any other answer of `lstat` is not this function's: a path that may not be
# looked at goes on to the checks that already decide about it.
def _too_long_for_the_filesystem(path: Path) -> bool:
    """Whether the filesystem refuses this path for its length."""
    if _on_windows() and _a_name_is_over_the_count(path):
        return True
    answer = _lstat_errno(path)
    if answer != errno.ENOENT:
        return answer == errno.ENAMETOOLONG
    base = next((parent for parent in path.parents if _lstat_errno(parent) != errno.ENOENT), path.parent)
    return any(_lstat_errno(base / name) == errno.ENAMETOOLONG for name in path.relative_to(base).parts)


def _a_name_is_over_the_count(path: PurePath) -> bool:
    """Whether a name in this path, the anchor apart, is longer than a name may be."""
    names = path.parts[1:] if path.anchor else path.parts
    return any(_component_units(name) > NAME_MAX_UNITS for name in names)


def _lstat_errno(path: Path) -> int | None:
    """The errno `lstat` refuses this path with; None when it does not refuse."""
    try:
        os.lstat(path)
    except OSError as exc:
        return exc.errno
    return None


def resolve_home_path(
    target: str, *, root: Path, home: Path,
    extra_roots: tuple[Path, ...] | None = None,
) -> tuple[Path, None, int] | tuple[None, str, int]:
    """Resolve a caller-supplied path inside the home jail.

    The return type is a union of two tuples rather than
    ``tuple[Path | None, str | None, int]`` because the states are mutually
    exclusive: a caller that has checked the error holds a real Path. The
    looser form made every following ``target_path.<attr>`` read as an
    attribute access on None -- 16 of the 71 bad-argument-type findings.
    """
    target_path, problem = _validate_target(target, root)
    if problem is not None:
        return None, problem, 400
    assert target_path is not None  # the guard above already proved this
    try:
        resolved = target_path.resolve()
        inside = inside_any(resolved, jail_roots(home, root, extra_roots))
    except ValueError:
        return None, OUTSIDE_ROOTS_ERROR, 403
    except (OSError, RuntimeError) as exc:
        # `resolve()` is a syscall too: an over-long component is
        # `OSError: [Errno 36]` and a broken mount is an OSError as well,
        # neither of which the caller can read as "outside the home"
        # (cubic). Same refusal as the expansion above, same reason.
        return None, f"path is not a usable path ({type(exc).__name__})", 400
    if not inside:
        return None, OUTSIDE_ROOTS_ERROR, 403
    # A path that is off-limits is not asked about. What the filesystem says
    # about a name under `.ssh` depends on what is there (with nothing in the
    # way the name is "too long", with a file in the way it is "not a
    # directory"), and the answer must not tell a caller which. Such a path
    # goes on to the check that refuses it, whatever is there (review of #660).
    if _is_off_limits(target_path):
        return target_path, None, 200
    # The path as it was asked for, and the one its links lead to: a link to
    # a name that is too long passes the first and fails every later check.
    if _too_long_for_the_filesystem(target_path) or _too_long_for_the_filesystem(resolved):
        return None, TOO_LONG_ERROR, 400
    return target_path, None, 200


# Canonical set of sensitive file basenames that must never be read, written,
# listed, viewed, created, or edited through any fs endpoint (REST or MCP).
# This is the single source of truth — import it instead of redefining locally.
#
# v4.42.0 additions: everything from the audit "credential material" list
# that has a plausible bare-basename form (many credential files are only
# meaningful inside a specific subdirectory, so they are covered by
# ``SENSITIVE_DIR_PREFIXES`` below rather than duplicated here).
OUTSIDE_ROOTS_ERROR = "path outside allowed filesystem roots"

SENSITIVE_FILE_BASENAMES = frozenset({
    # Bridge itself
    "token.txt", "users.json",
    # Env / dotenv files (any depth)
    ".env",
    # SSH private keys, both classic filenames and common variants
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    "id_rsa.pub", "id_ed25519.pub", "id_ecdsa.pub", "id_dsa.pub",
    # Common credential dotfiles at ~/
    ".netrc", ".ssh_config",
    # v4.42.0 additions
    ".git-credentials",       # git credential-store default location
    ".pypirc",                # PyPI publishing credentials
    ".npmrc",                 # npm auth tokens
    ".docker",                # docker config directory
    ".dockercfg",             # legacy docker config
    ".kube",                  # kubectl config
    ".gitconfig",             # sometimes contains signing keys / URL creds
    # Shell history frequently contains pasted secrets
    ".bash_history", ".zsh_history", ".sh_history", ".ash_history",
    ".fish_history", ".python_history", ".psql_history", ".mysql_history",
    ".rediscli_history", ".sqlite_history", ".node_repl_history",
})


# Dotted-prefix directories whose entire subtree is off-limits.
# Path is matched against the resolved-relative-to-home tuple:
# any component of the resolved path that matches (or a segment
# that starts with these prefixes) blocks the request.
#
# The check is deliberately conservative -- a directory whose
# NAME is one of these is treated as sensitive even if it isn't
# in the "official" location. So ``.ssh`` anywhere under $HOME
# is blocked, not just ``~/.ssh``. Rationale: an attacker
# staging a rogue ``~/projects/.ssh/authorized_keys`` would
# otherwise squeak through.
SENSITIVE_DIR_PREFIXES: frozenset[str] = frozenset({
    ".ssh",           # SSH keys, authorized_keys, known_hosts
    ".aws",           # AWS credentials + config
    ".gnupg",         # GPG keyring
    ".docker",        # docker config.json (auth tokens)
    ".kube",          # kubernetes contexts
    ".config/gh",     # GitHub CLI auth
    ".config/git",    # git credentials via helper
    ".mozilla",       # Firefox profile (logins.json)
    ".config/google-chrome",  # Chrome profile (Login Data)
    ".config/chromium",       # Chromium profile
    "autonomy",               # v4.102.0: operator execution posture (agent must not read/edit)
})


# Backcompat alias for the name introduced in v3.2.0 (kept so existing imports
# and the documented surface keep working). Points at the same object.
_EDIT_BLOCKED_BASENAMES = SENSITIVE_FILE_BASENAMES


# Files that grant code execution when *written*, though they are harmless to
# read. The lists above answer "what must not leak"; this one answers "what
# must not be replaced" -- a different question the threat model had not been
# asked.
#
# Measured: an authed caller could
# ``POST /v1/upload?path=/home/user/.bashrc`` and the next shell the operator
# opened executed their content. That is not a file disclosure, it is code
# execution on the next login, needing no privilege escalation at all.
# ``.ssh/authorized_keys`` was already refused; ``.bashrc``, ``.profile``,
# ``.zshrc``, XDG autostart entries and anything on PATH under
# ``~/.local/bin`` were not.
#
# Read access is deliberately untouched: an agent legitimately inspects shell
# configuration, and blocking that would break real work for no gain.
EXECUTION_ON_WRITE_BASENAMES: frozenset[str] = frozenset({
    # POSIX shells: sourced on interactive/login shells
    ".bashrc", ".bash_profile", ".bash_login", ".bash_logout",
    ".profile", ".zshrc", ".zprofile", ".zshenv", ".zlogin", ".zlogout",
    ".kshrc", ".cshrc", ".tcshrc", ".login",
    # Editors / multiplexers that execute their config on start
    ".inputrc", ".vimrc", ".ideavimrc", ".tmux.conf", ".screenrc",
    # Windows PowerShell profiles
    "Microsoft.PowerShell_profile.ps1", "profile.ps1",
})

# Directory subtrees where anything written is executed or auto-started.
EXECUTION_ON_WRITE_DIR_PREFIXES: frozenset[str] = frozenset({
    ".config/autostart",   # XDG desktop autostart (.desktop runs at login)
    ".config/fish",        # fish config.fish + conf.d
    ".config/systemd",     # systemd --user units
    ".local/bin",          # conventionally on PATH: replacing a binary hijacks it
    ".bashrc.d", ".profile.d", ".zshrc.d",
    "bin",                 # ~/bin, also conventionally on PATH
})


def _contains_part_seq(parts: tuple[str, ...], want: tuple[str, ...]) -> bool:
    """True when ``want`` appears as consecutive segments of ``parts``.

    The windows are built from ``range(len(parts))`` on purpose: slices
    that start too late are shorter than ``want`` and can never compare
    equal, so the upper-bound arithmetic (``len(parts) - len(want) + 1``)
    is not needed to be correct -- and its ``+1`` constants produced
    *equivalent* mutants that survived every behavioural test while a
    shrinking variant of the same line would have been a real hole. This
    form has no constants to mutate; a mutant that mangles the window
    slice is caught by the parity tests placing prefixes at every depth.

    v4.169.33: used to be two hand-rolled sliding windows, each with 2
    surviving equivalent mutants out of 216 total for this file.
    """
    n = len(want)
    return any(parts[i:i + n] == want for i in range(len(parts)))


def _execution_on_write_error(target_path: Path, home: Path, *,
                              action: str) -> tuple[str, int] | None:
    """Refuse writes that would run code later. ``None`` when the path is clear."""
    blocked_names = {name.casefold() for name in EXECUTION_ON_WRITE_BASENAMES}
    if any(name.casefold() in blocked_names for name in (target_path.name, target_path.resolve().name)):
        return (f"{action} {target_path.name} is not allowed: it is executed "
                "on shell startup, so writing it would be code execution"), 403
    try:
        rel = target_path.resolve().relative_to(home.resolve())
    except (ValueError, OSError):
        return None  # outside home: the caller's own root check owns that
    parts = tuple(part.casefold() for part in rel.parts)
    for prefix in sorted(EXECUTION_ON_WRITE_DIR_PREFIXES):
        want = tuple(prefix.casefold().split("/"))
        if _contains_part_seq(parts, want):
            return (f"{action} files under {prefix}/ is not allowed: "
                    "they are executed or auto-started"), 403
    return None


def _path_hits_sensitive_prefix(target_path: Path, home: Path) -> str | None:
    """Return the offending prefix when ``target_path`` lives
    inside one of the sensitive directory prefixes, or ``None``
    when the path is clear.

    Matched against the path relative to ``home``. Two match
    modes:

    * Exact segment match anywhere in the path (``a/b/.ssh/c``
      hits ``.ssh``).
    * Full-prefix match for multi-segment prefixes (``.config/gh``
      matches when consecutive segments are ``.config`` then
      ``gh``).

    Multi-segment prefixes handle the ``.config`` case where
    only *some* subdirectories are sensitive (``.config/git``
    yes, ``.config/htop`` no).

    Returns the human-readable prefix name so the caller can
    include it in the error message.
    """
    try:
        rel = target_path.resolve().relative_to(home.resolve())
    except ValueError:
        # Path escaped home; the caller already returned 403 for
        # that case, this is belt+suspenders.
        return None
    parts = tuple(part.casefold() for part in rel.parts)
    if not parts:
        return None
    for prefix in SENSITIVE_DIR_PREFIXES:
        segs = prefix.casefold().split("/")
        # Single-segment prefix: match anywhere in the path.
        if len(segs) == 1:
            if segs[0] in parts:
                return prefix
            continue
        # Multi-segment prefix: match consecutive segments.
        if _contains_part_seq(parts, tuple(segs)):
            return prefix
    return None


def _sensitivity_error(target_path: Path, home: Path, *,
                       action: str) -> tuple[str, int] | None:
    """Composite check used by every validator: returns
    ``(message, http_status)`` when the target is off-limits.

    Combines the basename blocklist and the sensitive-directory
    prefix scan. The message names the specific file / prefix
    so an operator debugging a 403 can tell which rule fired.

    ``action`` is a verb the caller can inject into the error
    message ("reading", "editing", "creating") so the same
    helper stays generic across every fs verb.
    """
    what = _off_limits_as(target_path, home)
    return None if what is None else (f"{action} {what} is not allowed", 403)


def _off_limits_as(target_path: Path, home: Path) -> str | None:
    """What of this path is off-limits, as the refusal names it; None when nothing is."""
    blocked_names = {name.casefold() for name in SENSITIVE_FILE_BASENAMES}
    if any(name.casefold() in blocked_names for name in (target_path.name, target_path.resolve().name)):
        return target_path.name
    hit = _path_hits_sensitive_prefix(target_path, home)
    return None if hit is None else f"files under {hit}/"


# For `resolve_home_path`, which must not ask the filesystem about a path the
# sensitivity check is going to refuse. A path that cannot be examined is left
# to that check: the watch answers it with a 400 of its own.
def _is_off_limits(target_path: Path) -> bool:
    """Whether the sensitivity check refuses this path."""
    try:
        return _off_limits_as(target_path, _policy_base(target_path)) is not None
    except (OSError, RuntimeError):
        return False


def _policy_base(target_path: Path) -> Path:
    """Check every resolved component, including the allowed root itself.

    A jail can have multiple disjoint roots, and one can itself be named
    `.ssh` or be nested under `.config/gh`. Looking only below one root
    lets a wider jail silently bypass the existing sensitive/write policies.
    """
    return Path(target_path.resolve().anchor)


def validate_watch_target(target: str, *, root: Path, home: Path) -> tuple[Path | None, str | None, int]:
    """Apply the same containment and sensitivity policy to watch metadata."""
    path, error, status = resolve_home_path(target, root=root, home=home)
    if error:
        return None, error, status
    if path is None:
        return None, "watch path is not usable", 400
    try:
        sensitivity = _sensitivity_error(path, _policy_base(path), action="watching")
    except (OSError, RuntimeError):
        return None, "watch path is not usable", 400
    if sensitivity is not None:
        return None, sensitivity[0], sensitivity[1]
    return path, None, 200


def _write_policy_error(target_path: Path, action: str) -> tuple[str, int] | None:
    """Keep sensitivity ahead of execution-on-write checks for every writer."""
    base = _policy_base(target_path)
    return (_sensitivity_error(target_path, base, action=action)
            or _execution_on_write_error(target_path, base, action=action))


def validate_upload_target(target: str, *, root: Path, home: Path, bridge_py: Path) -> tuple[Path | None, str | None, int]:
    target_path, err, status = resolve_home_path(target, root=root, home=home)
    if err:
        message = "upload path must be inside an allowed filesystem root" if err == OUTSIDE_ROOTS_ERROR else err
        return None, message, status
    assert target_path is not None  # the guard above already proved this
    if target_path.resolve() == bridge_py.resolve():
        return None, "cannot overwrite the bridge itself", 403
    # v4.42.0: upload now runs the same sensitivity check as
    # view/edit. Previously an authed caller could upload a
    # replacement ``token.txt`` or ``.ssh/authorized_keys``,
    # which would be a straight escalation path.
    policy_error = _write_policy_error(target_path, "uploading")
    if policy_error is not None:
        return None, policy_error[0], policy_error[1]
    shape = _writable_shape_error(target_path, action="upload")
    if shape is not None:
        return None, shape[0], shape[1]
    return target_path, None, 200


def _target_shape_error(target_path: Path, *,
                        action: str) -> tuple[str, int] | None:
    """The target itself, when it cannot hold bytes."""
    if target_path.is_dir():
        return f"{action} path is a directory, not a file", 400
    if target_path.exists() and not target_path.is_file():
        # A FIFO is not a directory and not a missing file, so it used to
        # reach `write_bytes()` and park the event loop there until a
        # reader appeared -- one request stalling the bridge (cubic).
        return f"{action} path is not a regular file", 400
    return None


def _parent_shape_error(target_path: Path, *,
                        action: str) -> tuple[str, int] | None:
    """The first parent component that cannot become a directory."""
    for parent in target_path.parents:
        if parent.is_dir():
            return None  # a symlink to a real directory is fine
        if parent.exists() or parent.is_symlink():
            # `exists()` follows symlinks, so a dangling one answered False
            # to every shape check and the refusal still arrived as a 500
            # out of `mkdir(parents=True)` (cubic).
            return (f"{action} path is not usable: {parent.name} "
                    "is not a directory"), 400
    return None


def _writable_shape_error(target_path: Path, *,
                          action: str) -> tuple[str, int] | None:
    """Refuse targets that cannot be a file, before anyone writes bytes.

    Found by the Schemathesis gate (#258): ``?path=~`` reached
    ``write_bytes()`` on a directory and the IsADirectoryError surfaced as
    an opaque 500. The same hole exists one level up -- a parent component
    that is not a directory makes ``mkdir(parents=True)`` raise. Every one
    of these is a caller mistake, so it gets a 400 that names the problem
    instead of "Internal error".
    """
    try:
        return (_target_shape_error(target_path, action=action)
                or _parent_shape_error(target_path, action=action))
    except OSError as exc:
        return f"{action} path is not usable ({type(exc).__name__})", 400


def validate_download_target(target: str, *, root: Path, home: Path) -> tuple[Path | None, str | None, int]:
    target_path, err, status = resolve_home_path(target, root=root, home=home)
    if err:
        return None, err, status
    assert target_path is not None  # the guard above already proved this
    # v4.42.0 critical fix: pre-v4.42.0 this function skipped
    # the sensitivity check that its sibling ``validate_view_target``
    # performed. Any authed caller could
    # ``GET /v1/download?path=token.txt`` and pull the master
    # bearer token -- turning the multi-agent narrow-scope
    # tokens introduced in v3.86.0 into a full-privilege
    # escalation path.
    #
    # Sensitivity check runs BEFORE the existence check so a
    # 403 "downloading X is not allowed" answer is returned
    # regardless of whether the file happens to exist -- otherwise
    # an attacker could probe existence via the 403-vs-404 side
    # channel (e.g. know from a 403 that ``~/.aws/credentials``
    # exists on this box). Same discipline that view/edit already
    # follow.
    sens = _sensitivity_error(target_path, _policy_base(target_path), action="downloading")
    if sens is not None:
        return None, sens[0], sens[1]
    if not target_path.exists() or not target_path.is_file():
        return None, "file not found", 404
    return target_path, None, 200


def validate_edit_target(target: str, *, root: Path, home: Path, bridge_py: Path) -> tuple[Path | None, str | None, int]:
    """Validate target for fs.edit: must exist, be inside home, not be blocked."""
    target_path, err, status = resolve_home_path(target, root=root, home=home)
    if err:
        return None, err, status
    assert target_path is not None  # the guard above already proved this
    policy_error = _write_policy_error(target_path, "editing")
    if policy_error is not None:
        return None, policy_error[0], policy_error[1]
    if target_path.resolve() == bridge_py.resolve():
        return None, "cannot edit the bridge itself", 403
    if not target_path.exists() or not target_path.is_file():
        return None, "file not found", 404
    return target_path, None, 200


def validate_view_target(target: str, *, root: Path, home: Path) -> tuple[Path | None, str | None, int]:
    """Validate target for fs.view: must exist as a file, be inside home, not be sensitive."""
    target_path, err, status = resolve_home_path(target, root=root, home=home)
    if err:
        return None, err, status
    assert target_path is not None  # the guard above already proved this
    sens = _sensitivity_error(target_path, _policy_base(target_path), action="viewing")
    if sens is not None:
        return None, sens[0], sens[1]
    if not target_path.exists() or not target_path.is_file():
        return None, "file not found", 404
    return target_path, None, 200


def validate_create_target(target: str, *, root: Path, home: Path, bridge_py: Path) -> tuple[Path | None, str | None, int]:
    """Validate target for fs.create: must not exist, be inside home, not be sensitive/bridge."""
    target_path, err, status = resolve_home_path(target, root=root, home=home)
    if err:
        message = "create path must be inside an allowed filesystem root" if err == OUTSIDE_ROOTS_ERROR else err
        return None, message, status
    assert target_path is not None  # the guard above already proved this
    policy_error = _write_policy_error(target_path, "creating")
    if policy_error is not None:
        return None, policy_error[0], policy_error[1]
    if target_path.resolve() == bridge_py.resolve():
        return None, "cannot overwrite the bridge itself", 403
    if target_path.exists():
        return None, f"file already exists: {target_path.name} (use PATCH /v1/fs/edit to modify)", 409
    return target_path, None, 200

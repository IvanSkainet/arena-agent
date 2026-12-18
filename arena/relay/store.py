"""File-backed message store for the operator <-> agent relay.

One JSON file per message, atomic writes, no database. The bridge already
owns a state directory and the tasks queue proved the shape works; this
is the same idea for prose instead of commands.

Design notes worth keeping:

* **Claiming is atomic.** `claim_next` uses `os.rename`, which is atomic
  on POSIX and on Windows when source and destination share a volume.
  Two agents polling at once therefore cannot both receive the same
  message -- the loser's rename raises and it moves to the next file.
* **Waiting is polling, deliberately.** A 200ms stat loop is unglamorous
  and it works identically on Windows, macOS and Linux, across network
  drives, and with no dependency. inotify/ReadDirectoryChangesW would be
  three implementations and a class of platform bugs this project has
  been bitten by before (bugs #52, #63, #68 were all "worked on the
  author's OS").
* **Nothing here executes anything.** That is the whole point of not
  reusing `arena/tasks`.
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import secrets
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from arena import private_paths
from arena.relay.ordering import ordering_prefix as _ordering_prefix, sorted_mailbox as _sorted_mailbox

# Cap a single message. The relay is for instructions and answers, not
# file transfer -- there is /v1/fs for that. An unbounded field here would
# let one message fill the operator's disk.
MAX_BODY_BYTES = 64 * 1024
# The most a question may grant its own answer (`meta.reply_max_bytes`). The
# field is caller-supplied text like the rest of `meta`, so it is capped here
# and not trusted for more.
MAX_GRANTED_REPLY_BYTES = 1024 * 1024
# A claim lock is `<inbox file name>.lock` in `claimed/`. It is empty unless
# its message was withdrawn by its sender (`take_withdrawal_lock`), and the
# lock of a withdrawal has its mark from the moment it has its name.
LOCK_SUFFIX = ".lock"
# What a withdrawal writes its mark to before it publishes it as the lock.
DRAFT_SUFFIX = ".draft"
REPLY_LOCK_SUFFIX = ".reply.lock"
WITHDRAWN_MARK = b"withdrawn\n"
# `prune` removes nothing younger than this, whatever it is asked for. An
# entry that young may be the lock of a claim or of a withdrawal that is
# still between two of its steps, and a lock removed there frees a message
# that is being handed out or taken back (#856).
MIN_PRUNE_AGE_S = 60.0

POLL_INTERVAL_S = 0.2
POLL_FRESH_S = 60.0
MESSAGE_ID_RE = re.compile(r"^[0-9a-f]{12}$")
LOGGER = logging.getLogger(__name__)


def validate_message_id(value: Any) -> str:
    """Return the stripped message id, or raise ValueError if it is not one."""
    message_id = str(value or "").strip()
    if not MESSAGE_ID_RE.fullmatch(message_id):
        raise ValueError("message id must be exactly 12 lowercase hexadecimal characters")
    return message_id


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _required_float(value: Any, *, field_name: str) -> float:
    parsed = _optional_float(value)
    if parsed is None:
        raise ValueError(f"relay message {field_name} must be a finite number")
    return parsed


@dataclass
class RelayMessage:
    """One message in a relay mailbox: inbox, claimed, or reply."""

    id: str
    body: str
    sender: str
    created_at: float
    meta: dict[str, Any] = field(default_factory=dict)
    lifecycle: str = "queued"
    claimed_at: float | None = None
    busy_at: float | None = None
    replied_at: float | None = None
    claimed_by: str = ""
    reply_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON shape stored on disk."""
        return {
            "id": self.id,
            "body": self.body,
            "sender": self.sender,
            "created_at": self.created_at,
            "meta": self.meta,
            "lifecycle": self.lifecycle,
            "claimed_at": self.claimed_at,
            "busy_at": self.busy_at,
            "replied_at": self.replied_at,
            "claimed_by": self.claimed_by,
            "reply_id": self.reply_id,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RelayMessage:
        """Build a message from its stored JSON shape; missing fields become empty."""
        return cls(
            id=str(raw.get("id", "")),
            body=str(raw.get("body", "")),
            sender=str(raw.get("sender", "unknown")),
            created_at=_required_float(raw.get("created_at"), field_name="created_at"),
            meta=raw.get("meta") or {},
            lifecycle=str(raw.get("lifecycle") or "queued"),
            claimed_at=_optional_float(raw.get("claimed_at")),
            busy_at=_optional_float(raw.get("busy_at")),
            replied_at=_optional_float(raw.get("replied_at")),
            claimed_by=str(raw.get("claimed_by") or ""),
            reply_id=str(raw.get("reply_id") or ""),
        )


def mailbox_dirs(root: Path) -> tuple[Path, Path, Path]:
    """Create and return the inbox, claimed and replies directories of a mailbox."""
    inbox = root / "inbox"
    claimed = root / "claimed"
    replies = root / "replies"
    for d in (inbox, claimed, replies):
        d.mkdir(parents=True, exist_ok=True)
    return inbox, claimed, replies


def mailbox_paths(root: Path) -> tuple[Path, Path, Path]:
    """The inbox, claimed and replies directories of a mailbox, without creating them.

    For callers that only look. A status probe for a channel nobody has
    used must not leave an empty mailbox behind: every directory under
    ``channels/`` is a channel, and ``GET /openai/v1/models`` lists them
    (#856). ``glob`` over a directory that does not exist finds nothing,
    which is the right answer for a mailbox that does not exist.
    """
    return root / "inbox", root / "claimed", root / "replies"


def take_lock(lock: Path) -> bool:
    """Create ``lock`` if it does not exist; True only for the caller that created it.

    ``os.open`` with ``O_CREAT | O_EXCL`` fails when the file exists on every
    platform, which is the one guarantee the claim paths rest on (see
    ``claim_next``). A lock that cannot be created for any other reason is
    not ours either.
    """
    try:
        handle = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return False
    os.close(handle)
    return True


def take_withdrawal_lock(lock: Path) -> bool:
    """Take the claim lock of a message its sender takes back. True only when it is ours and marked."""
    # ``prune`` reads the mark: the lock of a withdrawn message takes the inbox
    # file with it, where an unmarked lock ages out and frees its message for
    # the next claimer (#856).
    #
    # The lock of a withdrawal is never empty (#855). The mark is written to
    # a private draft first, and the draft is then published under the name
    # of the lock with a hard link, which fails when the name is taken. So
    # the name appears with the mark already in it, or does not appear:
    # an empty lock always belongs to a claimer, `prune` has nothing to
    # guess, and a failure before the link leaves the shared name untouched.
    draft = _marked_draft(lock)
    if draft is None:
        return False
    try:
        return _publish_lock(draft, lock)
    finally:
        # The second name of the lock after a link, or the draft of a lock
        # that was not taken. A rename has already used it up.
        with contextlib.suppress(OSError):
            draft.unlink(missing_ok=True)


def _marked_draft(lock: Path) -> Path | None:
    """Write the mark of a withdrawal to a private file next to ``lock``. None when that cannot be done."""
    # The name ends in neither `.json` nor `.lock`, so no reader of
    # `claimed/` takes it for a message or for a lock. One that a crash
    # leaves behind is removed by `prune` like any other old entry.
    # O_BINARY: without it Windows opens the file as text and writes the
    # line end of the mark as two bytes, and `prune` does not know the mark.
    draft = lock.with_name(f"{lock.name}.{secrets.token_hex(8)}{DRAFT_SUFFIX}")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    try:
        handle = os.open(str(draft), flags, 0o600)
    except OSError:
        return None
    try:
        marked = os.write(handle, WITHDRAWN_MARK) == len(WITHDRAWN_MARK)
    except OSError:
        marked = False
    finally:
        os.close(handle)
    if marked:
        return draft
    with contextlib.suppress(OSError):
        draft.unlink()
    return None


def _publish_lock(draft: Path, lock: Path) -> bool:
    """Give the marked draft the name of the lock, unless the name is taken. True when it is ours."""
    try:
        private_paths.link_without_replacing(draft, lock)
    except FileExistsError:
        # A claimer has the message, or another withdrawal took it back.
        return False
    except FileNotFoundError:
        # The draft is gone: this caller stalled for longer than `prune`
        # leaves an entry alone. Nothing was published.
        return False
    except OSError:
        return _publish_without_links(draft, lock)
    return True


def _publish_without_links(draft: Path, lock: Path) -> bool:
    """The same on a file system that has neither hard links nor a rename that does not replace."""
    if os.name == "nt":
        # FAT, exFAT and some shares. `os.rename` does not replace an
        # existing file on Windows, so it publishes the draft as well.
        try:
            os.rename(draft, lock)
        except OSError:
            return False
        return True
    return _mark_in_place(lock)


def _mark_in_place(lock: Path) -> bool:
    """Create the lock and then write the mark into it: the method before #855, kept as the last resort."""
    # POSIX without hard links and without renameat2 has no "create only if
    # absent, with content". Here the lock is empty between its creation
    # and the write. `prune` does not touch an entry that young
    # (``MIN_PRUNE_AGE_S``), and a lock that was removed in that moment all
    # the same is noticed below. A lock that could not be marked is given up
    # again: nothing was done under it, so releasing the name loses nothing
    # and delivers nothing twice. What stays open on such a file system: a
    # write and an unlink that both fail leave an empty lock, and a caller
    # that stalls for longer than the floor of `prune` can mark a lock that
    # `prune` has already read as empty.
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    try:
        handle = os.open(str(lock), flags, 0o600)
    except OSError:
        return False
    try:
        marked = os.write(handle, WITHDRAWN_MARK) == len(WITHDRAWN_MARK)
    except OSError:
        marked = False
    on_disk = _still_linked(handle)
    os.close(handle)
    if not on_disk:
        # Removed while it was empty. POSIX lets the write above succeed all
        # the same, into a file no claimer can see. The name is free, or is
        # another claimer's lock by now: it is not ours to keep or to remove.
        return False
    if not marked:
        with contextlib.suppress(OSError):
            lock.unlink()
    return marked


def _still_linked(handle: int) -> bool:
    """Does the open file still have a name? True when that cannot be told."""
    try:
        return os.fstat(handle).st_nlink > 0
    except OSError:
        return True


def _prune_entry(inbox: Path, replies: Path, path: Path) -> None:
    """Delete one entry of ``claimed/``, and first the file it keeps from being delivered.

    A marked lock takes its inbox file with it. The tombstone of a consumed
    reply takes the reply file with it: when that file outlived its delivery
    (the delete failed), the tombstone is all that keeps the next reader from
    being given the same answer. If the file cannot be removed now either,
    the error leaves this function before the tombstone is touched (#856).
    """
    if path.name.endswith(REPLY_LOCK_SUFFIX):
        (replies / path.name.removesuffix(REPLY_LOCK_SUFFIX)).unlink(missing_ok=True)
    elif _is_withdrawal_lock(path):
        (inbox / path.name.removesuffix(LOCK_SUFFIX)).unlink(missing_ok=True)
    path.unlink()


def _is_withdrawal_lock(path: Path) -> bool:
    if path.suffix != LOCK_SUFFIX:
        return False
    return path.read_bytes() == WITHDRAWN_MARK


def claim_lock_path(root: Path, file_name: str) -> Path:
    """Where the claim lock of the inbox file ``file_name`` lives."""
    return root / "claimed" / (file_name + LOCK_SUFFIX)


def _write_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON so a reader never sees a half-written file.

    A partially written message would be parsed as corrupt and dropped,
    which on a channel whose whole job is not losing the operator's words
    is not an acceptable failure mode.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # Never give an unfinished file the same suffix mailbox readers glob.
    # On Windows a concurrent read of `.tmp-*.json` kept the handle open and
    # made os.replace fail with WinError 32 during a live daemon repair reply.
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".partial")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def record_agent_poll(
    root: Path,
    *,
    session_id: str = "",
    now: Any = time.time,
) -> None:
    """Persist one listener heartbeat shared by HTTP and MCP surfaces."""
    _write_atomic(
        root / "agent_activity.json",
        {
            "polled_at": float(now()),
            "session_id": (session_id or "")[:128],
        },
    )


def agent_poll_age(root: Path, *, now: Any = time.time) -> float | None:
    """Return seconds since the agent last polled, or None when it has not."""
    path = root / "agent_activity.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        polled_at = _optional_float(raw.get("polled_at"))
    except (OSError, TypeError, ValueError):
        return None
    if polled_at is None:
        return None
    return max(0.0, float(now()) - polled_at)


@dataclass(frozen=True)
class Envelope:
    """Who a message is from, its optional attributes, and its size limit.

    An empty ``sender`` means the function's own default: ``operator`` when
    queuing a message, ``agent`` when answering one.
    """

    sender: str = ""
    meta: dict[str, Any] | None = None
    max_bytes: int = MAX_BODY_BYTES


@dataclass(frozen=True)
class WaitClock:
    """The time source and the sleep a wait uses; the defaults are the real clock."""

    now: Any = time.monotonic
    sleep: Any = time.sleep


def send_message(root: Path, body: str, envelope: Envelope = Envelope()) -> RelayMessage:
    """Queue a message for the agent. Raises ValueError on bad input.

    ``envelope.max_bytes`` exists for callers that relay a whole prompt rather
    than an operator's sentence (the OpenAI-compatible gateway, #730). The
    default stays at ``MAX_BODY_BYTES`` so the operator surface is unchanged.
    """
    sender = envelope.sender or "operator"
    meta = envelope.meta
    max_bytes = envelope.max_bytes
    if not isinstance(body, str) or not body.strip():
        raise ValueError("message body is required")
    encoded = body.encode("utf-8")
    if len(encoded) > max_bytes:
        raise ValueError(
            f"message is {len(encoded)} bytes; the relay caps a single "
            f"message at {max_bytes} (use /v1/fs for files)"
        )
    inbox, _claimed, _replies = mailbox_dirs(root)
    # One clock reading for both the record and the filename, so the stored
    # created_at can never disagree with the name it is sorted by.
    created_ns = time.time_ns()
    msg = RelayMessage(
        id=uuid.uuid4().hex[:12],
        body=body,
        sender=sender,
        created_at=created_ns / 1_000_000_000,
        meta=meta or {},
    )
    # A plain sort over these names is the delivery order (see
    # _ordering_prefix). The id stays last so lifecycle's `*-<id>.json`
    # lookup keeps working.
    name = f"{_ordering_prefix(created_ns)}-{msg.id}.json"
    _write_atomic(inbox / name, msg.to_dict())
    return msg


def queued_files(root: Path) -> list[Path]:
    """The inbox files an agent can still be given, oldest first. Creates nothing.

    A message its sender took back, whose file could not be deleted, stays
    in ``inbox/`` behind its marked lock until ``prune`` removes both.
    ``claim_next`` never delivers it, so it is not counted or listed as
    waiting either (#856). A lock without the mark is a claim in progress:
    that message is still on its way to an agent and is counted.
    """
    inbox = mailbox_paths(root)[0]
    return [path for path in sorted(inbox.glob("*.json")) if not _withdrawn(root, path.name)]


def is_withdrawn(root: Path, file_name: str) -> bool:
    """Whether the marked lock of a withdrawal is in place for the inbox file ``file_name``."""
    return _withdrawn(root, file_name)


def _withdrawn(root: Path, file_name: str) -> bool:
    try:
        return claim_lock_path(root, file_name).read_bytes() == WITHDRAWN_MARK
    except OSError:
        return False


def inbox_depth(root: Path) -> int:
    """Return how many messages wait in the inbox. Creates nothing."""
    return len(queued_files(root))


def list_messages(root: Path, *, limit: int = 50) -> list[dict[str, Any]]:
    """Return up to ``limit`` messages per mailbox state, as dicts."""
    inbox, claimed, replies = mailbox_paths(root)
    out: list[dict[str, Any]] = []
    for state, folder in (("inbox", inbox), ("claimed", claimed), ("replies", replies)):
        found = queued_files(root) if folder is inbox else sorted(folder.glob("*.json"))
        for path in found[:limit]:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                out.append({"id": path.stem, "state": state, "error": "unreadable"})
                continue
            raw["state"] = state
            out.append(raw)
    return out[:limit]


def claim_next(root: Path) -> RelayMessage | None:
    """Take the oldest message exactly once. None when the inbox is empty.

    v4.166.0: this used `os.rename`, and the whole Windows matrix went red
    with `lost -29 message(s)` -- a NEGATIVE count, meaning messages were
    delivered *more* than once. On POSIX `os.rename` silently replaces an
    existing destination and the loser of a race gets FileNotFoundError,
    so the claim held; Windows semantics differ enough that it did not,
    and 16 threads found it in CI while 300 messages across 16 threads on
    Linux never reproduced it locally.

    Rather than reason about which platform guarantees what, the claim now
    rests on something both agree on: `os.open` with `O_CREAT | O_EXCL`
    fails if the file already exists, everywhere. The winner creates a
    lock file named after the message; everyone else moves on. A
    duplicated instruction is worse than a lost one -- "delete the branch"
    run twice is a different outcome than run once -- so this is the one
    property worth paying an extra syscall for.
    """
    inbox, claimed, _replies = mailbox_dirs(root)
    for path in _sorted_mailbox(inbox):
        if not take_lock(claim_lock_path(root, path.name)):
            # Another claimer owns this one, or the caller that queued it
            # took it back (`exchange.withdraw` takes the same lock).
            continue

        target = claimed / path.name
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # Unreadable: do not jam the queue behind it. Move it aside so
            # it can be inspected, and keep the lock so nobody retries it.
            try:
                os.replace(path, target)
            except OSError:
                pass
            continue
        claimed_at = time.time()
        raw.update({"lifecycle": "claimed", "claimed_at": claimed_at})
        try:
            msg = RelayMessage.from_dict(raw)
        except (TypeError, ValueError):
            # Structurally corrupt JSON is not deliverable work. Keep it in
            # claimed/ behind the permanent claim lock for bounded incident
            # inspection, then continue to the next healthy queue entry.
            with contextlib.suppress(OSError):
                os.replace(path, target)
            continue
        try:
            # os.replace, not os.rename: defined to overwrite on BOTH
            # platforms, so a leftover file from an earlier crash cannot
            # wedge the queue.
            os.replace(path, target)
        except OSError:
            # The bytes are already in hand and the lock is ours. Preserve a
            # durable inspection/resume copy even when the source move fails.
            # The locked inbox entry cannot be claimed again.
            try:
                _write_atomic(target, raw)
            except OSError:
                # Delivery still remains exactly once, matching the historic
                # contract; status will expose the lock as an incident.
                pass
        else:
            # Persist lifecycle metadata after the atomic claim. Failure here
            # does not lose the claimed bytes; directory state still proves
            # the claim and resume treats old records as claimed.
            try:
                _write_atomic(target, raw)
            except OSError:
                pass
        return msg
    return None


def wait_for_message(root: Path, *, timeout: float = 25.0,
                     now: Any = time.monotonic,
                     sleep: Any = time.sleep) -> RelayMessage | None:
    """Long-poll for the next message.

    `now`/`sleep` are injectable so tests drive the clock instead of
    racing it -- the metrics staleness gate had to be rewritten for
    exactly that reason.
    """
    deadline = now() + max(0.0, timeout)
    while True:
        msg = claim_next(root)
        if msg is not None:
            return msg
        if now() >= deadline:
            return None
        sleep(POLL_INTERVAL_S)


def _checked_reply_target(in_reply_to: str, body: str) -> str:
    """Return the validated message id a reply answers, or raise ValueError."""
    if not isinstance(in_reply_to, str) or not in_reply_to.strip():
        raise ValueError("in_reply_to is required")
    target_id = validate_message_id(in_reply_to)
    if not isinstance(body, str) or not body.strip():
        raise ValueError("reply body is required")
    return target_id


def _granted_reply_bytes(root: Path, target_id: str) -> int:
    """The reply size the question itself asked for, or 0 when it asked for none.

    A sender that was allowed a prompt larger than ``MAX_BODY_BYTES`` (the
    OpenAI gateway takes 1 MiB) says so in the question's ``meta`` as
    ``reply_max_bytes``. Without it a prompt that needs a long answer is
    accepted, the answer is refused at 64 KiB, and the program that asked
    waits for a reply the relay will never take (#856).
    """
    granted = _claimed_meta(root, target_id).get("reply_max_bytes")
    if not isinstance(granted, int):
        return 0
    return min(granted, MAX_GRANTED_REPLY_BYTES)


def _json_object(path: Path) -> dict[str, Any]:
    """The JSON object in a file; empty when it cannot be read or is not an object."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _claimed_meta(root: Path, target_id: str) -> dict[str, Any]:
    """The ``meta`` of a claimed message; empty when there is no such message.

    ``target_id`` is an id ``validate_message_id`` has passed. Read-only and
    forgiving on purpose: a reply to a message that was never claimed (a
    legacy or orphan reply) is still accepted, so "not found" is an answer
    here and not an error.
    """
    claimed = mailbox_paths(root)[1]
    for path in sorted(claimed.glob(f"*-{target_id}.json")):
        raw = _json_object(path)
        if str(raw.get("id") or "") != target_id:
            continue
        meta = raw.get("meta")
        return meta if isinstance(meta, dict) else {}
    return {}


def _check_reply_size(body: str, cap: int) -> None:
    size = len(body.encode("utf-8"))
    if size > cap:
        raise ValueError(f"reply is {size} bytes; cap is {cap}")


def post_reply(root: Path, in_reply_to: str, body: str, envelope: Envelope = Envelope(sender="agent")) -> RelayMessage:
    """Answer a message. The operator picks this up with `read_replies`.

    ``envelope.meta`` carries optional reply attributes (for example ``format``);
    ``in_reply_to`` always wins over a caller-supplied key of that name.

    The size cap is ``envelope.max_bytes`` (``MAX_BODY_BYTES`` unless the
    caller says otherwise), or what the question granted in its own
    ``meta.reply_max_bytes`` when that is larger; see ``_granted_reply_bytes``.
    """
    sender = envelope.sender or "agent"
    meta = envelope.meta
    target_id = _checked_reply_target(in_reply_to, body)
    _check_reply_size(body, max(envelope.max_bytes, _granted_reply_bytes(root, target_id)))
    replies = mailbox_dirs(root)[2]
    # read_replies sorts these names too, so replies need the same ordering
    # guarantee as inbox messages -- two answers in one tick must not swap.
    replied_ns = time.time_ns()
    replied_at = replied_ns / 1_000_000_000
    msg = RelayMessage(
        id=uuid.uuid4().hex[:12],
        body=body,
        sender=sender,
        created_at=replied_at,
        meta={**(meta or {}), "in_reply_to": target_id},
        lifecycle="replied",
    )
    name = f"{_ordering_prefix(replied_ns)}-{msg.id}.json"
    _write_atomic(replies / name, msg.to_dict())
    # The durable original remains in claimed/. Mark it replied so a fresh
    # Arena session never resumes completed work after the operator has already
    # consumed the reply. Legacy/orphan replies remain supported.
    try:
        # lifecycle is built on this module, so the import back happens here,
        # when a reply is posted, and not at module load. Pylint is told that
        # this one edge of the cycle is deliberate.
        from arena.relay.lifecycle import mark_replied  # pylint: disable=cyclic-import,import-outside-toplevel

        mark_replied(
            root,
            target_id,
            replied_at=replied_at,
            reply_id=msg.id,
        )
    except (ValueError, OSError) as exc:
        # The correlated reply is already durable and must still be delivered.
        # Record lifecycle degradation without logging the reply body.
        LOGGER.warning("relay lifecycle mark_replied failed for %s: %s", target_id, exc)
    return msg


def read_replies(
    root: Path, *, in_reply_to: str = "", consume: bool = True, limit: int = 0
) -> list[RelayMessage]:
    """Collect replies, optionally filtered to one conversation.

    ``limit`` stops after that many (0: all of them). A caller that hands
    one reply on must ask for one: every reply this returns with
    ``consume=True`` is gone from disk, so taking all of them and using the
    first threw the rest away without a trace (#856).

    v4.166.2 (bug #73): the consuming path had exactly the defect
    `claim_next` was hardened against in v4.166.0, and it survived
    because the fix was applied to the agent's direction only. Reading
    the file and then unlinking it is two steps; two readers that both
    complete step one before either reaches step two both return the
    same reply, and `unlink(missing_ok=True)` swallows the evidence.

    Measured before the fix: 300 replies drained by 16 threads produced
    **542 deliveries, 96 of them duplicates**. Two operator consoles
    long-polling `/v1/relay/replies` at once -- or one console plus one
    `arena-relay` -- is enough to hit it, and a duplicated answer is the
    same class of harm as a duplicated instruction.

    v4.166.5 (bug #75): the v4.166.2 fix used `os.unlink` as the claim,
    reasoning that exactly one caller can succeed at removing a path.
    That is true on POSIX and **false on Windows**, where a delete flags
    the file and the directory entry survives until the last handle
    closes -- two threads both see `unlink` return cleanly and both
    deliver the reply. Windows and macOS CI went red with *15 replies
    delivered more than once* while Linux stayed green.

    v4.166.4 then tried `os.replace` onto a per-caller unique name.
    macOS went green, **Windows still reported 72 duplicates**. Three
    guesses about what Windows guarantees, three failures; the pattern
    is the guessing, not the primitive.

    So this now uses the one mechanism that has actually survived this
    CI matrix: the `O_EXCL` lock in `claimed/` that `claim_next` has
    used since v4.166.0. `os.open` with `O_CREAT | O_EXCL` fails when
    the file exists on every platform, and -- the part the v4.166.4
    draft got wrong -- the lock is **never removed by the claim**. A
    marker that gets deleted frees its own name and lets a second reader
    back in, which is how the intermediate attempt reintroduced
    duplicates. The lock is a permanent tombstone; `prune()` is what
    eventually clears `claimed/`.

    `consume=False` (used by `/v1/relay/status` for a depth count) takes
    no locks and deletes nothing, so counting can never eat a reply.
    """
    # Nothing is created for a look; `claimed/` is made only when there is
    # a reply to put a tombstone for.
    _inbox, claimed, replies = mailbox_paths(root)
    found: list[RelayMessage] = []
    for path in _sorted_mailbox(replies):
        if 0 < limit <= len(found):
            break
        msg = _stored_reply(path, in_reply_to)
        if msg is None:
            continue
        ours = _take_reply(claimed, path) if consume else True
        if ours:
            found.append(msg)
    return found


def _stored_reply(path: Path, in_reply_to: str) -> RelayMessage | None:
    """The reply in one file of ``replies/``; None when it is not a reply the caller asked for."""
    # A file that is not a JSON object is malformed history like any other:
    # it is passed over, its bytes stay, and the replies after it are read.
    # Read with no filter, such a file used to raise and block them all.
    raw = _json_object(path)
    if in_reply_to and _reply_target(raw) != in_reply_to:
        return None
    try:
        return RelayMessage.from_dict(raw)
    except (TypeError, ValueError):
        return None


def _reply_target(raw: dict[str, Any]) -> Any:
    """The ``meta.in_reply_to`` of a decoded reply file; empty when it has none."""
    meta = raw.get("meta")
    return meta.get("in_reply_to") if isinstance(meta, dict) else ""


def _take_reply(claimed: Path, path: Path) -> bool:
    """Claim one reply for this reader and remove its file. False when another reader has it."""
    # The tombstone lives in claimed/, not next to the reply, so it survives
    # the reply's removal and cannot be recycled.
    claimed.mkdir(parents=True, exist_ok=True)
    if not take_lock(claimed / (path.name + REPLY_LOCK_SUFFIX)):
        return False
    if not os.path.lexists(path):
        # The bytes in hand were read before the tombstone was ours, and the
        # file went away in between. Only something that had the reply first
        # removes it: a reader that delivered it, or `prune` clearing a
        # delivered reply together with its old tombstone - and then the name
        # was free for the lock above. Delivering now would be the second
        # time (#856).
        return False
    # The bytes are in hand and the tombstone is ours, so the reply is
    # delivered exactly once even if the removal below fails.
    with contextlib.suppress(OSError):
        os.unlink(path)
    return True


def prune(root: Path, *, older_than_seconds: float = 7 * 86400,
          keep_recent: int = 200) -> dict[str, int]:
    """Delete claimed messages the operator will never look at again.

    v4.166.0: nothing removed anything. Measured before adding this --
    500 messages read and answered left **1000 files** in `claimed/`
    (the message plus its lock), growing forever. Small in bytes, but an
    unbounded file count is the kind of thing that is fine for a month
    and then makes `glob` slow and a backup noisy.

    Only `claimed/` is pruned. `inbox/` holds messages nobody has read,
    and deleting those on a timer would silently discard the operator's
    words -- exactly the failure this whole channel exists to avoid. The
    one exception is a message its own sender took back and could not
    delete (`take_withdrawal_lock`): it goes with its lock.
    `replies/` is consumed on read, so it empties itself.

    Two conditions, both must hold: older than the age limit AND outside
    the newest `keep_recent`. The count floor means a burst of traffic
    cannot age everything out at once and leave nothing to inspect after
    an incident.

    Whatever the age limit, nothing younger than ``MIN_PRUNE_AGE_S`` goes.

    Creates nothing: a mailbox with no ``claimed/`` has nothing to prune.
    """
    inbox, claimed, replies = mailbox_paths(root)
    entries = sorted(claimed.glob("*"), key=lambda p: p.name)
    cutoff = time.time() - max(MIN_PRUNE_AGE_S, older_than_seconds)
    protected = {p.name for p in entries[-keep_recent:]} if keep_recent > 0 else set()

    removed = 0
    failed = 0
    for path in entries:
        if path.name in protected:
            continue
        try:
            if path.stat().st_mtime >= cutoff:
                continue
            _prune_entry(inbox, replies, path)
            removed += 1
        except OSError:
            # A file that cannot be removed is not worth failing a
            # housekeeping pass over -- Windows raises PermissionError for
            # anything another process still has open -- so it is counted
            # as a failure and retried next time.
            failed += 1
            continue
    # `failed` is the field that matters here. The first version returned
    # only `removed`, so a pass that deleted 5 of 10 and hit
    # PermissionError on the rest -- routine on Windows, where anything
    # another process holds open cannot be unlinked -- reported
    # "removed: 5" and read as success. A housekeeping report that
    # overstates itself is the token-note problem from bug #66, quieter.
    #
    # `remaining` is recounted from disk rather than derived from
    # `len(entries) - removed`. The two agree today; recounting cannot
    # drift if the skip conditions above ever change.
    return {"removed": removed, "failed": failed,
            "remaining": len(list(claimed.glob("*")))}


def wait_for_reply(
    root: Path, in_reply_to: str, *, timeout: float = 300.0, clock: WaitClock = WaitClock()
) -> RelayMessage | None:
    """Wait for a reply to ``in_reply_to``; return it, or None when the timeout passes."""
    now, sleep = clock.now, clock.sleep
    deadline = now() + max(0.0, timeout)
    while True:
        found = read_replies(root, in_reply_to=in_reply_to, consume=True, limit=1)
        if found:
            return found[0]
        if now() >= deadline:
            return None
        sleep(POLL_INTERVAL_S)

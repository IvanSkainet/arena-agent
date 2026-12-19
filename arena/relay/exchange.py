"""Request/response exchange over the relay mailbox (#730).

The mailbox was built for an operator who leaves a note and comes back
later. A program that holds an HTTP connection open and expects an answer
on it needs three more things, all of which live here:

* **Wait without parking a worker.** ``store.wait_for_reply`` sleeps in a
    thread; a request that may legitimately wait minutes for a live agent
    would pin one of the bridge's ``max_concurrent`` workers for all of it.
    ``await_reply`` polls from the event loop and borrows a worker only for
    the directory scan.
* **Tell "nobody is there" from "somebody is slow".** A queued message that
    no agent has polled for is a different failure from a claimed message
    the agent has not answered yet, and the caller deserves to know which
    (503 against 504 on the HTTP surface).
* **Take back what will never be read.** When the caller gives up, a
    message still sitting in the inbox is withdrawn so the agent does not
    spend a turn answering a connection that no longer exists.

Nothing here knows about OpenAI or any other wire format.
"""

from __future__ import annotations

import asyncio
import contextlib
import glob
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from arena.relay import store

REPLIED = "replied"
NO_AGENT = "no_agent"
TIMEOUT = "timeout"
DISCONNECTED = "disconnected"

POLL_INTERVAL_S = 0.25
WITHDRAW_TRIES = 3
WITHDRAW_RETRY_S = 0.02
ATTACHMENTS_DIR = "requests"
ATTACHMENT_MAX_AGE_S = 86400.0


@dataclass(frozen=True)
class Outcome:
    """How one exchange ended. ``reply`` is set only for ``REPLIED``."""

    status: str
    reply: store.RelayMessage | None = None
    waited_s: float = 0.0


@dataclass(frozen=True)
class WaitPolicy:
    """Limits for one exchange.

    ``timeout_s``: total patience. ``absent_grace_s``: how long a queued
    message may sit with no agent polling before the exchange is declared
    unanswerable. The grace exists because an agent between two polls is
    not an absent agent.
    """

    timeout_s: float = 300.0
    absent_grace_s: float = 20.0
    interval_s: float = POLL_INTERVAL_S


def _queued_path(root: Path, message_id: str) -> Path | None:
    inbox = store.mailbox_paths(root)[0]
    wanted = store.validate_message_id(message_id)
    matches = sorted(inbox.glob(f"*-{glob.escape(wanted)}.json"))
    return matches[0] if matches else None


def is_queued(root: Path, message_id: str) -> bool:
    """True while nobody has claimed the message."""
    return _queued_path(root, message_id) is not None


def _remove_queued(path: Path, pause: Callable[[float], None] | None) -> bool:
    """Delete a queued file whose claim lock is ours. False when it is still there.

    Windows refuses to delete a file another handle has open, and a status
    call reads every inbox file for a moment. Three short tries cover that.
    Without a ``pause`` there is one try: a second one straight after the
    first meets the same open handle.
    """
    if _unlinked(path):
        return True
    if pause is None:
        return False
    for _ in range(WITHDRAW_TRIES - 1):
        pause(WITHDRAW_RETRY_S)
        if _unlinked(path):
            return True
    return False


def _unlinked(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def withdraw(root: Path, message_id: str, *, pause: Callable[[float], None] | None = time.sleep) -> bool:
    """Take back a message nobody claimed. False when an agent has it.

    ``pause`` is the wait between tries at deleting the file. The default
    blocks the calling thread for at most 40 ms; a caller on the event loop
    passes ``None`` and gets one try.

    The decision is the claim lock ``store.claim_next`` takes, not the
    removal of the file: whoever creates ``claimed/<name>.lock`` owns the
    message, and only one caller can create it. Deleting the inbox file
    and looking at whether that worked is not the same thing --
    ``claim_next`` holds its lock and reads the message before it moves the
    file, so a delete in that window succeeds and the agent still gets the
    message. Then the caller is told "nobody is there", retries, and the
    agent answers both copies (#856).

    True therefore means: no agent has this message and none ever will.
    The lock stays behind as a tombstone and is cleared by ``store.prune``
    like every other entry of ``claimed/``. A file that could not be
    deleted stays in the inbox, unclaimable behind the lock; the lock has
    its mark from the moment it exists, so ``store.prune`` removes the file
    together with it and the message does not come back when the tombstone
    goes. When the mark cannot be written no lock is made and the answer
    is False: the message is still in the queue, and the caller is not
    told that it was taken back.

    The answer is given after the delete was tried, not before (#855): the
    file is gone (deleted here, or by a cleanup together with the lock),
    or it is still there and the lock is seen in place. A file that is
    still there with no lock of a withdrawal in front of it can be
    claimed, and then the answer is False.
    """
    path = _queued_path(root, message_id)
    if path is None:
        return False
    lock = store.claim_lock_path(root, path.name)
    lock.parent.mkdir(parents=True, exist_ok=True)
    if not store.take_withdrawal_lock(lock):
        return False
    if _remove_queued(path, pause):
        return True
    # Still there after the last try. It is taken back while the lock holds,
    # and also when both are gone by now: `store.prune` removes the file of a
    # marked lock before the lock, so no claimer saw the file without it.
    return store.withdrawal_holds(root, path.name) or not path.exists()


def has_listener(root: Path) -> bool:
    """Has an agent polled this channel recently enough to be listening?

    The same freshness rule `POST /v1/relay/send` reports as
    ``agent_polling``, in one place so a caller that wants to know before it
    queues anything asks the same question the queue would ask later.
    """
    age = store.agent_poll_age(root)
    return age is not None and age < store.POLL_FRESH_S


def agent_present(root: Path, message_id: str) -> bool:
    """Is anyone going to answer this message?

    Yes if it was claimed (someone is working on it) or if an agent polled
    this mailbox recently enough to be considered listening.
    """
    if not is_queued(root, message_id):
        return True
    return has_listener(root)


def _take_reply(root: Path, message_id: str) -> store.RelayMessage | None:
    """Consume the oldest reply to ``message_id``, and only that one.

    An agent that answers the same request twice has written two replies.
    One is delivered; the other stays in ``replies/``, where
    ``GET /v1/relay/replies`` shows it, rather than being consumed and
    dropped because the caller wanted a single answer (#856).
    """
    found = store.read_replies(root, in_reply_to=message_id, consume=True, limit=1)
    return found[0] if found else None


def _never_gone() -> bool:
    return False


@dataclass(frozen=True)
class Hooks:
    """Caller-supplied behaviour for the wait loop.

    ``run`` executes a blocking callable off the loop. ``is_gone`` reports
    that the caller hung up; it is an ordinary function, because the answer
    is a fact the caller already holds (the state of its connection) and
    not something to wait for. ``tick`` runs once per loop turn and is where
    a streaming surface sends its keepalive; None when there is nothing to
    send.
    """

    run: Callable[[Callable[[], Any]], Awaitable[Any]]
    is_gone: Callable[[], bool] = _never_gone
    tick: Callable[[], Awaitable[None]] | None = None
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


async def _left(hooks: Hooks, root: Path, message_id: str, waited: float) -> Outcome:
    """The caller hung up: take the question back if nobody has it yet."""
    await hooks.run(lambda: withdraw(root, message_id))
    return Outcome(status=DISCONNECTED, waited_s=waited)


async def _at_deadline(hooks: Hooks, root: Path, message_id: str, waited: float) -> Outcome:
    """Decide what a request whose timeout has passed gets back."""
    # Read the mailbox once more before deciding. A reply that landed
    # after the take at the top of the loop is an answer the agent
    # already paid for, and the docstring promises it is delivered in
    # the same turn (#856, cubic P3).
    late = await hooks.run(lambda: _take_reply(root, message_id))
    if late is not None:
        return Outcome(status=REPLIED, reply=late, waited_s=waited)
    # Asked before the deadline is reported, because the two stories
    # are different and the caller acts on them differently: "your
    # agent did not answer in time" blames a session that never
    # existed when nothing is polling. A short `X-Relay-Timeout` used
    # to reach this branch before the grace check ever ran (#856,
    # found by the fuzz gate).
    listening = await hooks.run(lambda: has_listener(root))
    # "Nobody is there" is only said about a message this call took back
    # itself. One that could not be withdrawn is in an agent's hands, and
    # the honest word for that is "timeout".
    withdrawn = await hooks.run(lambda: withdraw(root, message_id))
    status = NO_AGENT if withdrawn and not listening else TIMEOUT
    return Outcome(status=status, waited_s=waited)


async def _abandoned(hooks: Hooks, root: Path, message_id: str) -> bool:
    """After the grace: True when the message was unclaimed, nobody polls, and it is now withdrawn.

    False keeps the caller waiting. That covers the race the check alone
    cannot see: an agent that polls and claims between "nobody is there"
    and the withdrawal makes the withdrawal fail, and its answer is on the
    way.
    """
    if await hooks.run(lambda: agent_present(root, message_id)):
        return False
    return await hooks.run(lambda: withdraw(root, message_id))


async def await_reply(root: Path, message_id: str, policy: WaitPolicy, hooks: Hooks) -> Outcome:
    """Wait for the agent's answer to ``message_id``.

    Order of checks inside one turn matters: a reply that has arrived is
    delivered even if the deadline passed in the same turn, because the
    agent did the work and throwing it away helps nobody.
    """
    started = hooks.clock()
    while True:
        reply = await hooks.run(lambda: _take_reply(root, message_id))
        waited = hooks.clock() - started
        if reply is not None:
            return Outcome(status=REPLIED, reply=reply, waited_s=waited)
        if hooks.is_gone():
            return await _left(hooks, root, message_id, waited)
        if waited >= policy.timeout_s:
            return await _at_deadline(hooks, root, message_id, waited)
        if waited >= policy.absent_grace_s and await _abandoned(hooks, root, message_id):
            return Outcome(status=NO_AGENT, waited_s=waited)
        if hooks.tick is not None:
            await hooks.tick()
        await hooks.sleep(policy.interval_s)


def attachment_dir(root: Path, token: str) -> Path:
    """Where the files of one request go. Creates nothing."""
    return root / ATTACHMENTS_DIR / store.validate_message_id(token)


def new_attachment_dir(root: Path, token: str) -> Path:
    """Create a directory for files that travel with one request.

    Owner-only: what lands here is the prompt text and the decoded images of
    one conversation, the same kind of material the relay keeps private
    elsewhere (`agentctl_extras.maintenance` enforces 0700 on relay
    directories) (#856, cubic P2). The mode is set after creation because
    ``mkdir`` applies the process umask to new parents and to a directory
    that already existed.
    """
    folder = attachment_dir(root, token)
    folder.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):  # a filesystem that has no mode to give
        folder.chmod(0o700)
    return folder


def discard_attachment_dir(root: Path, token: str) -> None:
    """Remove the files of a request that was refused, and ``requests/`` if that leaves it empty.

    A refusal that has already written an image (the second image was bad,
    the prompt came out too large) must not leave the first one on disk for
    a day (#856). ``rmdir`` only removes an empty directory, so another
    request's folder keeps ``requests/`` where it is.
    """
    shutil.rmtree(attachment_dir(root, token), ignore_errors=True)
    with contextlib.suppress(OSError):
        (root / ATTACHMENTS_DIR).rmdir()


def prune_attachments(
    root: Path, *, older_than_seconds: float = ATTACHMENT_MAX_AGE_S, now: Callable[[], float] = time.time
) -> int:
    """Delete request attachment folders older than the limit.

    Prompts and decoded images are only useful while the exchange is
    live or freshly debugged; kept forever they are the largest thing the
    relay writes.
    """
    base = root / ATTACHMENTS_DIR
    try:
        entries = list(base.iterdir())
    except OSError:
        return 0
    cutoff = now() - max(0.0, older_than_seconds)
    removed = 0
    for path in entries:
        with contextlib.suppress(OSError):
            if path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
    return removed

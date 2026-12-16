"""
Request/response exchange over the relay mailbox (#730).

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
    """
    Limits for one exchange.

    ``timeout_s``: total patience. ``absent_grace_s``: how long a queued
    message may sit with no agent polling before the exchange is declared
    unanswerable. The grace exists because an agent between two polls is
    not an absent agent.
    """

    timeout_s: float = 300.0
    absent_grace_s: float = 20.0
    interval_s: float = POLL_INTERVAL_S


def _queued_path(root: Path, message_id: str) -> Path | None:
    inbox, _claimed, _replies = store.mailbox_dirs(root)
    wanted = store.validate_message_id(message_id)
    matches = sorted(inbox.glob(f"*-{glob.escape(wanted)}.json"))
    return matches[0] if matches else None


def is_queued(root: Path, message_id: str) -> bool:
    """True while nobody has claimed the message."""
    return _queued_path(root, message_id) is not None


def withdraw(root: Path, message_id: str) -> bool:
    """
    Remove a message nobody claimed. False when it is already taken.

    Losing the race with a claim is fine and expected: ``claim_next``
    renames the file, the unlink here then fails, and the agent simply
    answers a caller that has left. That reply is pruned like any other.
    """
    path = _queued_path(root, message_id)
    if path is None:
        return False
    try:
        path.unlink()
    except OSError:
        return False
    return True


def has_listener(root: Path) -> bool:
    """
    Has an agent polled this channel recently enough to be listening?

    The same freshness rule `POST /v1/relay/send` reports as
    ``agent_polling``, in one place so a caller that wants to know before it
    queues anything asks the same question the queue would ask later.
    """
    age = store.agent_poll_age(root)
    return age is not None and age < store.POLL_FRESH_S


def agent_present(root: Path, message_id: str) -> bool:
    """
    Is anyone going to answer this message?

    Yes if it was claimed (someone is working on it) or if an agent polled
    this mailbox recently enough to be considered listening.
    """
    if not is_queued(root, message_id):
        return True
    return has_listener(root)


def _take_reply(root: Path, message_id: str) -> store.RelayMessage | None:
    found = store.read_replies(root, in_reply_to=message_id, consume=True)
    return found[0] if found else None


async def _never_gone() -> bool:
    return False


async def _no_tick() -> None:
    return None


@dataclass(frozen=True)
class Hooks:
    """
    Caller-supplied behaviour for the wait loop.

    ``run`` executes a blocking callable off the loop. ``is_gone`` reports
    that the caller hung up. ``tick`` runs once per loop turn and is where
    a streaming surface sends its keepalive.
    """

    run: Callable[[Callable[[], Any]], Awaitable[Any]]
    is_gone: Callable[[], Awaitable[bool]] = _never_gone
    tick: Callable[[], Awaitable[None]] = _no_tick
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


async def _give_up(hooks: Hooks, root: Path, message_id: str, outcome: Outcome) -> Outcome:
    """Withdraw the question from the mailbox, then report ``outcome``."""
    await hooks.run(lambda: withdraw(root, message_id))
    return outcome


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
    if not await hooks.run(lambda: agent_present(root, message_id)):
        return await _give_up(hooks, root, message_id, Outcome(status=NO_AGENT, waited_s=waited))
    return await _give_up(hooks, root, message_id, Outcome(status=TIMEOUT, waited_s=waited))


async def await_reply(root: Path, message_id: str, policy: WaitPolicy, hooks: Hooks) -> Outcome:
    """
    Wait for the agent's answer to ``message_id``.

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
        if await hooks.is_gone():
            return await _give_up(hooks, root, message_id, Outcome(status=DISCONNECTED, waited_s=waited))
        if waited >= policy.timeout_s:
            return await _at_deadline(hooks, root, message_id, waited)
        if waited >= policy.absent_grace_s and not await hooks.run(lambda: agent_present(root, message_id)):
            return await _give_up(hooks, root, message_id, Outcome(status=NO_AGENT, waited_s=waited))
        await hooks.tick()
        await hooks.sleep(policy.interval_s)


def new_attachment_dir(root: Path, token: str) -> Path:
    """
    Create a directory for files that travel with one request.

    Owner-only: what lands here is the prompt text and the decoded images of
    one conversation, the same kind of material the relay keeps private
    elsewhere (`agentctl_extras.maintenance` enforces 0700 on relay
    directories) (#856, cubic P2). The mode is set after creation because
    ``mkdir`` applies the process umask to new parents and to a directory
    that already existed.
    """
    folder = root / ATTACHMENTS_DIR / store.validate_message_id(token)
    folder.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):  # a filesystem that has no mode to give
        folder.chmod(0o700)
    return folder


def prune_attachments(
    root: Path, *, older_than_seconds: float = ATTACHMENT_MAX_AGE_S, now: Callable[[], float] = time.time
) -> int:
    """
    Delete request attachment folders older than the limit.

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

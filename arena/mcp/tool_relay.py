"""MCP tools for the operator mailbox: relay.check, relay.reply, relay.send.

Why these exist
---------------
The relay already works over HTTP and from a terminal, but both require
somebody to *remember* it. An MCP tool turns the mailbox into something
the agent can see in its own tool list and reach for on its own -- the
difference between a channel that exists and a channel that gets used.

`relay.check` is deliberately **non-blocking by default**. A tool that
parks the session for 25 seconds every time it is called teaches the
agent not to call it. The default is "look now, tell me what is there",
which costs milliseconds and can be done between steps without thinking
about it. `wait` is available for the cases where the agent has genuinely
finished and wants to give the operator a moment to respond.

The honesty rule from the HTTP layer carries over: `relay.send` reports
whether an operator-side reader is plausibly there, and never claims a
message was received when it was only queued.

Cross-process note: these tools read the same directory the HTTP
endpoints use, so a message left in the Dashboard, from `bin/arena-relay`
or by a previous session is visible here. `claim_next` renames the file,
so two concurrent sessions cannot both act on the same instruction.
"""
from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from arena.mcp.tool_utils import text_content
from arena.relay import answers, channels, lifecycle, store

# Same cap as the HTTP layer, and for the same reason: a longer block
# outlives typical proxy idle timeouts and wastes a worker.
MAX_WAIT_S = 25.0


def _relay_root(ctx) -> Path:
    """Where the mailbox lives.

    Resolved through the same ROOT_AGENT the HTTP handlers use so all
    three surfaces (MCP, REST, CLI) share one queue. Falling back to a
    private directory would silently split the conversation in two, which
    is worse than failing.
    """
    getter = getattr(ctx, "relay_root", None)
    if callable(getter):
        resolved = getter()
        # The context declares this as Callable[[], Any], so narrow it here
        # rather than handing an unknown straight to Path().
        if isinstance(resolved, Path):
            return resolved
        return Path(str(resolved))
    # No fallback on purpose. The first version of this function fell back
    # to `bridge_dir`, which on the operator's machine is a DIFFERENT path
    # from the ROOT_AGENT the HTTP handlers use -- so a message sent from
    # the Dashboard was invisible to relay.check and vice versa. Verified
    # by running both surfaces against one bridge: the mailbox silently
    # split in two, which is worse than an error because both halves look
    # like they work.
    raise RuntimeError(
        "relay tools were wired without relay_root; refusing to guess a "
        "directory, because guessing wrong splits the mailbox in two"
    )


def _refused(reason: object) -> dict[str, Any]:
    """An MCP error result that carries the reason as its text."""
    return {"isError": True, "content": [{"type": "text", "text": f"ERROR: {reason}"}]}


def _accepted_arguments(name: str) -> frozenset[str]:
    """The argument names the tool's own schema lists."""
    for tool in RELAY_MCP_TOOLS:
        if tool["name"] == name:
            return frozenset(tool["inputSchema"]["properties"])
    return frozenset()


def _mailbox(ctx, name: str, args: dict[str, Any]) -> Path:
    """The mailbox this call is about: the root one, or the channel it names.

    Raises ``ValueError`` for an argument the tool does not have and for a
    malformed channel name. The first matters more than it looks: every
    schema here says ``additionalProperties: false``, but nothing enforced
    it, so ``relay.check {"channel": "bot"}`` on a bridge without channels
    was answered from the operator's own mailbox, and the caller claimed a
    message that was never meant for it (#855).
    """
    unknown = sorted(set(args) - _accepted_arguments(name))
    if unknown:
        raise ValueError(
            f"{name} has no argument {', '.join(repr(key) for key in unknown)}; "
            f"it takes {', '.join(sorted(_accepted_arguments(name)))}"
        )
    channel = args.get("channel")
    if channel is not None and not isinstance(channel, str):
        # `0` or `false` is not "no channel": read as one, the call would
        # go to the operator's mailbox and claim a message meant for it.
        raise ValueError(f"channel must be a string, not {type(channel).__name__}")
    return channels.channel_root(_relay_root(ctx), channel or "")


def _reply_envelope(args: dict[str, Any]) -> store.Envelope:
    """Who answers and in what format; a ``json`` reply is checked before it is stored.

    The same check `POST /v1/relay/reply` makes, at the same moment: while
    the agent can still correct the reply, not when the program that asked
    fails to parse it.
    """
    reply_format = answers.normalize_format(args.get("format"))
    if reply_format != answers.FORMAT_JSON:
        return store.Envelope(sender="agent")
    answers.parse_structured(str(args.get("body") or ""))
    return store.Envelope(sender="agent", meta={"format": reply_format})


@dataclass(frozen=True)
class _Call:
    """One relay tool call: its arguments, the mailbox it is about, and the relay directory that mailbox is in."""

    args: dict[str, Any]
    root: Path
    base: Path

    def text(self, key: str) -> str:
        """The argument as text; empty when it is absent or null."""
        return str(self.args.get(key) or "")

    @property
    def channel(self) -> str:
        """The channel the call names; empty for the operator's mailbox."""
        return self.text("channel")

    @property
    def also(self) -> str:
        """The ``channel`` argument to repeat in the call a result suggests, or nothing."""
        return f', channel="{self.channel}"' if self.channel else ""

    @property
    def alone(self) -> str:
        """The same, for a suggested call that has no other argument."""
        return f'(channel="{self.channel}")' if self.channel else ""


def _clamp_wait(raw: Any) -> float:
    """The wait in seconds, kept between 0 and the limit; 0 for anything that is not a number."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if value != value:
        return 0.0
    return max(0.0, min(value, MAX_WAIT_S))


def _clamp_limit(raw: Any) -> int:
    """The number of rows, kept between 1 and 200; 50 for anything that is not a number."""
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return 50
    return max(1, min(value, 200))


def _status(call: _Call) -> dict[str, Any]:
    """relay.status: the lifecycle of the mailbox, and the names of the channels."""
    snapshot = lifecycle.relay_snapshot(call.root, limit=_clamp_limit(call.args.get("limit", 50)))
    snapshot["channels"] = channels.list_channels(call.base)
    return text_content(json.dumps(snapshot, ensure_ascii=False, indent=2))


def _resume(call: _Call) -> dict[str, Any]:
    """relay.resume: hand back unfinished claimed or busy work."""
    try:
        msg = lifecycle.resume_claimed(call.root, call.text("message_id").strip())
    except ValueError as exc:
        return _refused(exc)
    if msg is None:
        return text_content(
            "No unfinished claimed message is available to resume. "
            f"Call relay.status{call.alone} before claiming new work."
        )
    age = max(0.0, time.time() - msg.created_at)
    return text_content(
        f"Resumable {msg.lifecycle} message from {msg.sender} "
        f"(id {msg.id}, sent {age:.0f}s ago, meta="
        f"{json.dumps(msg.meta, ensure_ascii=False)}):\n\n{msg.body}\n\n"
        "This is durable transport state, not conversation memory. "
        f"Read canonical host files, then call relay.busy(message_id=\"{msg.id}\", "
        f"session_id=\"...\"{call.also}) before authoring."
    )


def _busy(call: _Call) -> dict[str, Any]:
    """relay.busy: mark a claimed message as being worked on."""
    target = call.text("message_id").strip()
    if not target:
        return _refused("message_id is required")
    try:
        msg = lifecycle.mark_busy(call.root, target, claimed_by=call.text("session_id"), kind=call.text("kind"))
    except ValueError as exc:
        return _refused(exc)
    return text_content(f"Message {msg.id} is now busy under session {msg.claimed_by or '(unspecified)'}.")


def _nothing_claimed(call: _Call) -> str:
    """What `relay.check` says when it claimed nothing: unfinished work is pointed at, an empty channel is named."""
    if lifecycle.outstanding_depth(call.root):
        return (
            "No queued messages. Durable claimed/busy work exists; "
            f"call relay.status{call.alone}, then relay.resume{call.alone} after confirming the "
            "previous agent session is no longer active."
        )
    if call.channel:
        # Its messages are not the operator's, so the answer does not say they are.
        return f'No messages waiting on channel "{call.channel}".'
    return "No operator messages waiting."


def _check(call: _Call) -> dict[str, Any]:
    """relay.check: claim the oldest queued message, waiting for one when asked."""
    # Presence bookkeeping must never block durable message delivery.
    with contextlib.suppress(OSError):
        store.record_agent_poll(call.root, session_id=call.text("session_id"))
    wait = _clamp_wait(call.args.get("wait", 0))
    msg = store.wait_for_message(call.root, timeout=wait) if wait > 0 else store.claim_next(call.root)
    if msg is None:
        return text_content(_nothing_claimed(call))
    age = max(0.0, time.time() - msg.created_at)
    return text_content(
        f"Claimed message from {msg.sender} (id {msg.id}, sent "
        f"{age:.0f}s ago, meta={json.dumps(msg.meta, ensure_ascii=False)}):\n\n"
        f"{msg.body}\n\nMark active processing with "
        f"relay.busy(message_id=\"{msg.id}\", session_id=\"...\"{call.also}). "
        f"Reply with relay.reply(in_reply_to=\"{msg.id}\", body=\"...\"{call.also}).")


def _reply(call: _Call) -> dict[str, Any]:
    """relay.reply: answer a claimed message."""
    target = call.text("in_reply_to").strip()
    if not target:
        return _refused("in_reply_to is required (the id from relay.check)")
    try:
        store.post_reply(call.root, target, call.args.get("body", ""), _reply_envelope(call.args))
    except ValueError as exc:
        return _refused(exc)
    return text_content(f"Replied to {target}.")


def _send(call: _Call) -> dict[str, Any]:
    """relay.send: queue a message from the agent."""
    # The agent starting a thread, e.g. asking a question mid-task rather
    # than guessing.
    try:
        msg = store.send_message(call.root, call.args.get("body", ""), store.Envelope(sender="agent"))
    except ValueError as exc:
        return _refused(exc)
    return text_content(
        f"Queued as {msg.id}. The operator sees this in the Dashboard "
        f"Relay tab or via `arena-relay recv`. Nothing guarantees they are "
        f"looking right now -- use relay.check(wait=25) if you need an "
        f"answer before continuing.")


def handle_relay_tool(name: str, args: dict[str, Any], *, ctx) -> dict[str, Any] | None:
    """Handle relay.* MCP tools. Returns None for names we do not own."""
    # The table is written here, by name, because the handler-namespace
    # check reads the tool names a `handle_*_tool` function mentions.
    handlers: dict[str, Callable[[_Call], dict[str, Any]]] = {
        "relay.status": _status,
        "relay.resume": _resume,
        "relay.busy": _busy,
        "relay.check": _check,
        "relay.reply": _reply,
        "relay.send": _send,
    }
    handler = handlers.get(name)
    if handler is None:
        return None
    try:
        root = _mailbox(ctx, name, args)
    except (RuntimeError, ValueError) as exc:
        return _refused(exc)
    return handler(_Call(args, root, _relay_root(ctx)))


# One wording for the five tools that take it; without it a tool works on
# the operator mailbox, as before. `relay.send` has no channel: a program on
# the gateway gets answers to its requests and nothing else, so a message
# sent to a channel would have no reader but the session that sent it.
_CHANNEL = {
    "type": "string",
    "description": (
        "Relay channel to work on instead of the operator mailbox, by the name "
        "relay.status lists. A program on the OpenAI-compatible gateway is on "
        "the channel of its `model`; a model id that is not already a channel "
        "name is folded into one (`gateway/Andy.v2` is `andy-v2-26d9513a`), so "
        "the name in relay.status is the one that works. Omit for the operator "
        "mailbox."),
}

RELAY_MCP_TOOLS: list[dict[str, Any]] = [
    {"name": "relay.status",
     "description": (
         "Inspect durable relay lifecycle without claiming work. Reports "
         "queued, claimed, busy, replied, repair and unread-reply depths, "
         "plus bounded message metadata and the names of the relay channels. "
         "Call this first in a fresh session."),
     "inputSchema": {"type": "object", "properties": {
         "limit": {"type": "integer", "default": 50,
                   "description": "Maximum message metadata rows (1-200)"},
         "channel": _CHANNEL},
         "required": [], "additionalProperties": False}},
    {"name": "relay.check",
     "description": (
         "Check the operator mailbox for instructions left from the "
         "Dashboard or a terminal. Returns the oldest unread message and "
         "marks it claimed. Cheap and non-blocking by default -- call it "
         "between steps. Pass wait=25 to block until something arrives. With "
         "`channel` it takes the next request a program sent to that channel "
         "through the OpenAI-compatible gateway, and marks this session as "
         "the one answering there."),
     "inputSchema": {"type": "object", "properties": {
         "wait": {"type": "number", "default": 0,
                  "description": "Seconds to block waiting (0-25, default 0)"},
         "session_id": {"type": "string",
                        "description": "Optional Agent Mode session correlation label"},
         "channel": _CHANNEL},
         "required": [], "additionalProperties": False}},
    {"name": "relay.resume",
     "description": (
         "Resume durable claimed/busy work after the previous agent session "
         "has stopped. Does not fabricate memory: it returns the original "
         "transport packet and requires canonical host-file inspection."),
     "inputSchema": {"type": "object", "properties": {
         "message_id": {"type": "string",
                        "description": "Optional exact message id; oldest unfinished when omitted"},
         "channel": _CHANNEL},
         "required": [], "additionalProperties": False}},
    {"name": "relay.busy",
     "description": (
         "Mark a claimed relay message as actively processed by this agent "
         "session so operator status distinguishes claimed from busy."),
     "inputSchema": {"type": "object", "properties": {
         "message_id": {"type": "string", "description": "Claimed message id"},
         "session_id": {"type": "string",
                        "description": "Agent-session correlation label"},
         "kind": {"type": "string", "enum": ["message", "turn", "repair"],
                  "description": "Application packet kind after canonical inspection"},
         "channel": _CHANNEL},
         "required": ["message_id"], "additionalProperties": False}},
    {"name": "relay.reply",
     "description": (
         "Answer an operator message returned by relay.check. The reply "
         "appears in the Dashboard Relay tab and in `arena-relay recv`. For a "
         "message taken from a `channel`, pass the same channel: the reply "
         "goes to the program that is waiting on the gateway. format=json "
         "lets that reply carry tool calls or an error instead of plain text."),
     "inputSchema": {"type": "object", "properties": {
         "in_reply_to": {"type": "string",
                         "description": "Message id from relay.check"},
         "body": {"type": "string", "description": "Reply text"},
         "format": {"type": "string", "enum": ["text", "json"], "default": "text",
                    "description": (
                        "text: the body is the answer. json: the body is a JSON object "
                        "with `content` and/or `tool_calls` "
                        "([{\"name\": ..., \"arguments\": {...}}]), or `error`; it is "
                        "checked before it is stored.")},
         "channel": _CHANNEL},
         "required": ["in_reply_to", "body"], "additionalProperties": False}},
    {"name": "relay.send",
     "description": (
         "Send a message to the operator without being asked -- a question "
         "mid-task, or a heads-up. It is queued; the operator may not be "
         "looking. Does not block."),
     "inputSchema": {"type": "object", "properties": {
         "body": {"type": "string", "description": "Message text"}},
         "required": ["body"], "additionalProperties": False}},
]

# The names come from the schemas, so a tool cannot be listed without one.
RELAY_TOOL_NAMES = frozenset(tool["name"] for tool in RELAY_MCP_TOOLS)

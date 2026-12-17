"""HTTP surface for the operator <-> agent mailbox.

Five endpoints, all authenticated like everything else on the bridge:

    POST /v1/relay/send      operator queues a message
    GET  /v1/relay/poll      agent claims the next one (long-poll)
    POST /v1/relay/reply     agent answers a claimed message
    GET  /v1/relay/replies   operator collects answers (long-poll)
    GET  /v1/relay/status    queue depth + is anyone actually listening

The long-poll is what makes this feel like a conversation instead of a
dead drop, and it is also the part that needs care. Two rules:

**The wait must never exceed the client's patience.** `wait` is clamped
to `MAX_WAIT_S`; a request that parks a worker thread for minutes is a
denial of service against a bridge that only has `max_concurrent`
workers. The default is deliberately under the 30s that most proxies and
tunnels use as an idle timeout.

**Polling must be recorded even when it finds nothing.** That is how
`send` can tell the operator "an agent is listening" rather than printing
"sent" into the void. Getting this backwards -- reporting delivery to
nobody -- is the same failure as the token-rotation note in bug #66.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from aiohttp import web

from arena.handler_helpers import authed
from arena.relay import answers, channels, lifecycle, store

# A long-poll longer than this risks being cut by a tunnel or proxy
# mid-flight, which looks to the caller like a lost message.
MAX_WAIT_S = 25.0

# How recently an agent must have polled before `send` will claim someone
# is listening. Generous enough to cover one full long-poll cycle plus
# the round trip.
POLL_FRESH_S = store.POLL_FRESH_S


@dataclass(frozen=True)
class RelayHandlers:
    """The five relay routes, as handler callables."""
    relay_send: Callable[..., Any]
    relay_poll: Callable[..., Any]
    relay_reply: Callable[..., Any]
    relay_replies: Callable[..., Any]
    relay_status: Callable[..., Any]


def _clamp_wait(raw: Any, *, default: float = 0.0) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value != value:  # NaN
        return default
    return max(0.0, min(value, MAX_WAIT_S))


# How often housekeeping runs. Tied to activity rather than a timer: the
# relay has no background loop of its own, and adding one for a directory
# that grows by a few files a day would cost more than it saves.
PRUNE_EVERY_S = 3600.0


def _channel_root(ctx: Any, request: web.Request, data: Any = None):
    """Mailbox directory for the channel named in the body or the query.

    Raises ``ValueError`` for a malformed name; the empty name is the
    original operator mailbox, so existing callers are unaffected.
    """
    named = data.get("channel") if isinstance(data, dict) else None
    return channels.channel_root(ctx.relay_root(), named or request.query.get("channel", ""))


def _checked_reply_meta(data: dict[str, Any]) -> dict[str, Any]:
    """Validate an optional reply ``format`` while the agent can still fix it."""
    reply_format = answers.normalize_format(data.get("format"))
    if reply_format == answers.FORMAT_JSON:
        answers.parse_structured(str(data.get("body") or ""))
        return {"format": reply_format}
    return {}


async def _maybe_prune(ctx, last_prune: dict[str, float], loop, root) -> None:
    """Housekeeping, at most hourly, never on the critical path.

    v4.166.0: `claimed/` grew forever. Measured: 500 messages read
    and answered left 1000 files behind. A `prune()` function nobody
    calls is a button nobody presses, so it is wired to ordinary
    traffic instead -- and failures here are swallowed, because a
    housekeeping error must not turn a working `send` into a 500.
    """
    # One clock per mailbox. With a single shared one, whichever channel
    # spoke first after each hour took the turn and the others were never
    # pruned however much traffic they had (#856).
    key = str(root)
    now = time.monotonic()
    if key in last_prune and now - last_prune[key] < PRUNE_EVERY_S:
        return
    last_prune[key] = now
    try:
        await loop.run_in_executor(ctx.executor, lambda: store.prune(root))
    except Exception:  # nosec B110 -- housekeeping must never fail a request
        pass


async def _send(ctx, last_prune: dict[str, float], request: web.Request) -> web.Response:
    """POST /v1/relay/send — queue a message for the agent."""
    try:
        data = await request.json()
    except Exception as exc:  # noqa: BLE001 -- any parse error is a 400
        return ctx.cors_json_response(
            {"ok": False, "error": f"invalid json: {exc}"}, status=400)

    body = data.get("body", "")
    sender = str(data.get("sender") or "operator")[:64]
    loop = asyncio.get_running_loop()
    try:
        root = _channel_root(ctx, request, data)
        msg = await loop.run_in_executor(
            ctx.executor, lambda: store.send_message(
                root, body, store.Envelope(sender=sender, meta=data.get("meta") or {})))
    except ValueError as exc:
        return ctx.cors_json_response(
            {"ok": False, "error": str(exc)}, status=400)

    age = store.agent_poll_age(root)
    polling = age is not None and age < POLL_FRESH_S
    depth = await loop.run_in_executor(
        ctx.executor, lambda: store.inbox_depth(root))
    await _maybe_prune(ctx, last_prune, loop, root)
    ctx.audit({"type": "relay.send", "id": msg.id, "sender": sender,
               "bytes": len(body.encode("utf-8")), "agent_polling": polling})
    return ctx.cors_json_response({
        "ok": True,
        "id": msg.id,
        "lifecycle": "queued",
        "inbox_depth": depth,
        # The honest bit: say whether anyone is actually there.
        "agent_polling": polling,
        "last_poll_age_s": age,
    })


async def _poll(ctx, request: web.Request) -> web.Response:
    """GET /v1/relay/poll?wait=25 — agent claims the next message."""
    # Record interest FIRST. An agent that polls an empty inbox is
    # still an agent that is listening, and the operator needs to
    # know that before deciding whether to wait for a reply. The heartbeat
    # is file-backed so MCP Agent Mode polls and HTTP polls share it.
    wait = _clamp_wait(request.query.get("wait", "25"), default=25.0)
    try:
        root = _channel_root(ctx, request)
    except ValueError as exc:
        return ctx.cors_json_response({"ok": False, "error": str(exc)}, status=400)
    loop = asyncio.get_running_loop()
    # Heartbeat persistence is advisory. Keep its blocking disk I/O and
    # failures isolated from the durable message-claim path.
    with contextlib.suppress(OSError):
        await loop.run_in_executor(
            ctx.executor,
            lambda: store.record_agent_poll(
                root,
                session_id=request.query.get("session_id") or "",
            ),
        )
    msg = await loop.run_in_executor(
        ctx.executor, lambda: store.wait_for_message(root, timeout=wait))
    if msg is None:
        return ctx.cors_json_response({"ok": True, "message": None})
    ctx.audit({"type": "relay.claim", "id": msg.id, "sender": msg.sender})
    return ctx.cors_json_response({"ok": True, "message": msg.to_dict()})


async def _reply(ctx, request: web.Request) -> web.Response:
    """POST /v1/relay/reply — agent answers a claimed message."""
    try:
        data = await request.json()
    except Exception as exc:  # noqa: BLE001
        return ctx.cors_json_response(
            {"ok": False, "error": f"invalid json: {exc}"}, status=400)
    loop = asyncio.get_running_loop()
    try:
        root = _channel_root(ctx, request, data)
        meta = _checked_reply_meta(data)
        msg = await loop.run_in_executor(
            ctx.executor, lambda: store.post_reply(
                root, str(data.get("in_reply_to") or ""),
                data.get("body", ""),
                store.Envelope(sender=str(data.get("sender") or "agent")[:64], meta=meta)))
    except ValueError as exc:
        return ctx.cors_json_response(
            {"ok": False, "error": str(exc)}, status=400)
    ctx.audit({"type": "relay.reply", "id": msg.id,
               "in_reply_to": data.get("in_reply_to")})
    return ctx.cors_json_response({"ok": True, "id": msg.id})


async def _replies(ctx, request: web.Request) -> web.Response:
    """GET /v1/relay/replies?in_reply_to=&wait=0 — collect answers."""
    target = request.query.get("in_reply_to", "")
    wait = _clamp_wait(request.query.get("wait", "0"))
    try:
        root = _channel_root(ctx, request)
    except ValueError as exc:
        return ctx.cors_json_response({"ok": False, "error": str(exc)}, status=400)
    loop = asyncio.get_running_loop()
    if wait > 0 and target:
        msg = await loop.run_in_executor(
            ctx.executor,
            lambda: store.wait_for_reply(root, target, timeout=wait))
        found = [msg] if msg is not None else []
    else:
        found = await loop.run_in_executor(
            ctx.executor,
            lambda: store.read_replies(root, in_reply_to=target))
    return ctx.cors_json_response(
        {"ok": True, "replies": [m.to_dict() for m in found]})


async def _status(ctx, request: web.Request) -> web.Response:
    """GET /v1/relay/status — depth, and whether an agent is polling."""
    try:
        root = _channel_root(ctx, request)
    except ValueError as exc:
        return ctx.cors_json_response({"ok": False, "error": str(exc)}, status=400)
    loop = asyncio.get_running_loop()
    depth = await loop.run_in_executor(
        ctx.executor, lambda: store.inbox_depth(root))
    snapshot = await loop.run_in_executor(
        ctx.executor, lambda: lifecycle.relay_snapshot(root))
    return ctx.cors_json_response({
        "ok": True,
        # Compatibility field retained; queued_depth is the explicit name.
        "inbox_depth": depth,
        **snapshot,
        "max_wait_s": MAX_WAIT_S,
        "channels": await loop.run_in_executor(
            ctx.executor, lambda: channels.list_channels(ctx.relay_root())),
    })


def make_relay_handlers(ctx) -> RelayHandlers:
    """Build the relay endpoints.

    `ctx` supplies `relay_root()` (a Path), plus the usual bridge
    plumbing: require_auth, record_request, cors_json_response, executor,
    audit.
    """
    # The listener heartbeat itself is persisted by the store so HTTP and MCP
    # calls share one truth and a bridge restart cannot create split status.
    last_prune: dict[str, float] = {}

    @authed(ctx)
    async def handle_v1_relay_send(request: web.Request) -> web.Response:
        """POST /v1/relay/send — queue a message for the agent."""
        return await _send(ctx, last_prune, request)

    @authed(ctx)
    async def handle_v1_relay_poll(request: web.Request) -> web.Response:
        """GET /v1/relay/poll?wait=25 — agent claims the next message."""
        return await _poll(ctx, request)

    @authed(ctx)
    async def handle_v1_relay_reply(request: web.Request) -> web.Response:
        """POST /v1/relay/reply — agent answers a claimed message."""
        return await _reply(ctx, request)

    @authed(ctx)
    async def handle_v1_relay_replies(request: web.Request) -> web.Response:
        """GET /v1/relay/replies?in_reply_to=&wait=0 — collect answers."""
        return await _replies(ctx, request)

    @authed(ctx)
    async def handle_v1_relay_status(request: web.Request) -> web.Response:
        """GET /v1/relay/status — depth, and whether an agent is polling."""
        return await _status(ctx, request)

    return RelayHandlers(
        relay_send=handle_v1_relay_send,
        relay_poll=handle_v1_relay_poll,
        relay_reply=handle_v1_relay_reply,
        relay_replies=handle_v1_relay_replies,
        relay_status=handle_v1_relay_status,
    )

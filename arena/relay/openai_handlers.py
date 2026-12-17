"""OpenAI-compatible endpoints answered by a live agent session (#730).

    GET  /openai/v1/models
    POST /openai/v1/chat/completions
    POST /openai/v1/responses
    POST /openai/v1/embeddings      (always an honest refusal)

Any program that can talk to an OpenAI-style endpoint can be pointed at
``http://<bridge>/openai/v1`` with the bridge token as its API key. The
request is queued on a relay channel named after ``model``; an agent takes
it with ``/v1/relay/poll?channel=<name>`` (or the ``relay.check`` tool) and
answers with ``/v1/relay/reply``. The HTTP connection stays open meanwhile.

There is no model behind this, so the failure modes are stated rather
than hidden:

* **503 ``agent_unavailable``** -- nobody is polling the channel. The
    bridge cannot wake a session that is not running.
* **504 ``agent_timeout``** -- an agent is there but did not answer in
    time. Marked ``x-should-retry: false``: resending the same prompt to the
    same busy agent only queues a duplicate.

The routes sit outside ``/v1/*`` on purpose: they follow someone else's
contract and must not be mistaken for the bridge's own API.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiohttp import web

from arena.handler_errors import JsonBodyError
from arena.handler_helpers import json_object_body
from arena.relay import answers, channels, exchange, openai_format as fmt, store

MAX_PROMPT_BYTES = 1024 * 1024
DEFAULT_TIMEOUT_S = 300.0
MIN_TIMEOUT_S = 1.0
MAX_TIMEOUT_S = 900.0
ABSENT_GRACE_S = 20.0
# Patience for a channel that no agent has polled recently. The grace above
# is for a race -- a lightly-polled agent claims the message a few seconds
# after it arrives -- and on a channel with no listener there is no race to
# win, only a connection held open. 25s would be the honest number for a
# 25-second poll loop, but it is longer than most clients' read timeout, so
# what they would get is a socket error instead of the 503 that tells them
# what to do; this is one poll round trip instead.
NO_LISTENER_GRACE_S = 2.0
KEEPALIVE_S = 10.0
RETRY_AFTER_S = 15
PRUNE_EVERY_S = 3600.0
TIMEOUT_HEADER = "X-Relay-Timeout"
NO_RETRY = {"x-should-retry": "false"}
SSE_HEADERS = {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}


@dataclass(frozen=True)
class OpenAIHandlers:
    """The three OpenAI-compatible route handlers."""

    models: Callable[..., Any]
    chat_completions: Callable[..., Any]
    responses: Callable[..., Any]
    embeddings: Callable[..., Any]


@dataclass(frozen=True)
class _Failure:
    status: int
    message: str
    kind: str
    # None is a real envelope value: some refusals report `"code": null` (#259).
    code: str | None
    headers: dict[str, str]
    # The JSON type of a body refused for its shape (#259), None otherwise.
    received: str | None = None
    # The request field a refusal is about (`messages`, `input`), None otherwise.
    param: str | None = None


@dataclass(frozen=True)
class _Job:
    """One accepted request, queued and waiting for its answer."""

    root: Path
    channel: str
    message_id: str
    request_id: str
    created: int

    @property
    def stamp(self) -> fmt.Stamp:
        """The model, request id, and creation time every body of this job carries."""
        return fmt.Stamp(model=self.rendered.model, request_id=self.request_id, created=self.created)
    rendered: fmt.Rendered


@dataclass(frozen=True)
class _Turn:
    """One queued request as the wire and the wait see it: the job, its wire format, and its patience."""

    job: _Job
    wire: Any
    policy: exchange.WaitPolicy


def clamp_timeout(raw: Any) -> float:
    """Caller-requested patience, kept inside a survivable range."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S
    if math.isnan(value):
        return DEFAULT_TIMEOUT_S
    return max(MIN_TIMEOUT_S, min(value, MAX_TIMEOUT_S))


def _sse_data(payload: Any) -> bytes:
    if isinstance(payload, str):
        return f"data: {payload}\n\n".encode()
    try:
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()
    except UnicodeEncodeError:
        # A lone surrogate: JSON may hold one (``"\ud800"`` in an accepted
        # reply), UTF-8 may not. The answer without a stream sends it as
        # that escape; the stream does the same and does not fail (#856).
        return f"data: {json.dumps(payload)}\n\n".encode("ascii")


def _sse_event(event: dict[str, Any]) -> bytes:
    return f"event: {event['type']}\n".encode() + _sse_data(event)


class _ChatWire:
    """Chat Completions: how to speak it once an answer exists."""

    render = staticmethod(fmt.render_chat)

    @staticmethod
    def body(job: _Job, answer: answers.Answer) -> dict[str, Any]:
        """The whole Chat Completions body for a finished answer."""
        return fmt.chat_completion(answer, job.stamp)

    @staticmethod
    def opening(job: _Job) -> list[bytes]:
        """The first chunk, which names the role before any text."""
        return [
            _sse_data(fmt.chat_first_chunk(job.stamp))
        ]

    @staticmethod
    def closing(job: _Job, answer: answers.Answer) -> list[bytes]:
        """The text chunks, the usage chunk when asked for, then [DONE]."""
        chunks = fmt.chat_chunks(
            answer,
            job.stamp,
            include_usage=job.rendered.include_usage,
        )
        return [_sse_data(chunk) for chunk in chunks] + [_sse_data("[DONE]")]

    @staticmethod
    def failing(job: _Job, failure: _Failure) -> list[bytes]:
        """One error event in place of the rest of the stream."""
        del job
        payload = fmt.error_payload(failure.message, kind=failure.kind, refusal=fmt.Refusal(code=failure.code))
        return [_sse_data(payload)]


class _ResponsesWire:
    """Responses API: the same three moments, different events."""

    render = staticmethod(fmt.render_responses)

    @staticmethod
    def body(job: _Job, answer: answers.Answer) -> dict[str, Any]:
        """The whole Responses object for a finished answer."""
        return fmt.response_object(
            job.stamp,
            status="completed",
            output=fmt.response_items(answer, job.request_id),
        )

    @staticmethod
    def opening(job: _Job) -> list[bytes]:
        """The events that open the response, before any text exists."""
        events = fmt.response_start_events(job.stamp)
        return [_sse_event(event) for event in fmt.number_events(events)]

    @staticmethod
    def closing(job: _Job, answer: answers.Answer) -> list[bytes]:
        """The events that carry the answer and close the response."""
        events = fmt.response_finish_events(
            answer, job.stamp
        )
        return [_sse_event(event) for event in fmt.number_events(events, start=2)]

    @staticmethod
    def failing(job: _Job, failure: _Failure) -> list[bytes]:
        """One response.failed event in place of the rest of the stream."""
        event = fmt.response_failed_event(failure.message, failure.code, job.stamp)
        return [_sse_event(fmt.number_events([event], start=2)[0])]


def _failure_for(outcome: exchange.Outcome, channel: str, timeout: float) -> _Failure | None:
    """Translate how the exchange ended into what the caller is told."""
    if outcome.status == exchange.NO_AGENT:
        return _Failure(
            503,
            f"no agent session is polling relay channel '{channel}'; the bridge cannot wake one, start it and retry",
            "server_error",
            "agent_unavailable",
            {"Retry-After": str(RETRY_AFTER_S)},
        )
    if outcome.status == exchange.TIMEOUT:
        return _Failure(
            504,
            f"the agent on relay channel '{channel}' did not answer within {timeout:g} s",
            "server_error",
            "agent_timeout",
            dict(NO_RETRY),
        )
    if outcome.status == exchange.DISCONNECTED:
        return _Failure(499, "client closed the connection", "server_error", "client_closed", {})
    return None


def _answer_of(outcome: exchange.Outcome) -> answers.Answer:
    reply = outcome.reply
    if reply is None:
        return answers.Answer()
    return answers.parse_reply(reply.body, reply.meta.get("format"))


def _declined(answer: answers.Answer) -> _Failure | None:
    if not answer.error_message:
        return None
    return _Failure(answer.error_status, answer.error_message, "server_error", "agent_declined", dict(NO_RETRY))


@dataclass(frozen=True)
class _Intake:
    """Where an accepted request is queued, under which channel name, and in which wire format."""

    root: Path
    channel: str
    wire: Any


class _Attachments:
    """The folder one request's files go to. It is made when the first file is written.

    A request that is refused before it wrote anything therefore never
    touches the disk, and does not make a channel exist by being wrong.
    """

    def __init__(self, root: Path, token: str) -> None:
        """Remember where the folder would be; nothing is created yet."""
        self.root = root
        self.token = token
        self.request_path = exchange.attachment_dir(root, token) / "request.json"
        self._images = 0
        self._made = False

    def _folder(self) -> Path:
        self._made = True
        return exchange.new_attachment_dir(self.root, self.token)

    def save_image(self, raw: bytes, ext: str) -> str:
        """Write one decoded image and return its path."""
        self._images += 1
        path = self._folder() / f"image-{self._images}.{ext}"
        path.write_bytes(raw)
        return str(path)

    def save_request(self, data: Any, kind: str) -> None:
        """Write the request body next to the images, without the bytes that are in those files."""
        text = json.dumps(fmt.strip_image_data(data, kind), ensure_ascii=False, indent=1)
        (self._folder() / self.request_path.name).write_text(text, encoding="utf-8")

    def discard(self) -> None:
        """Remove what a refused request wrote, down to a channel directory nothing else is in."""
        if not self._made:
            return
        exchange.discard_attachment_dir(self.root, self.token)
        with contextlib.suppress(OSError):
            self.root.rmdir()  # only an empty directory goes


def _checked_transcript(rendered: fmt.Rendered, request_path: Path) -> str:
    """The text the agent reads, or a 413 when it is over the limit."""
    body = fmt.transcript(rendered, request_path=str(request_path))
    if len(body.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise fmt.RequestError(
            f"prompt is larger than {MAX_PROMPT_BYTES} bytes of text",
            fmt.Refusal(status=413, code="context_length_exceeded"),
        )
    return body


def _queue_request(intake: _Intake, data: Any, files: _Attachments) -> _Job:
    root, channel = intake.root, intake.channel
    rendered = intake.wire.render(data, files.save_image)
    body = _checked_transcript(rendered, files.request_path)
    files.save_request(data, rendered.kind)
    meta = {
        "kind": rendered.kind,
        "model": rendered.model,
        "channel": channel,
        "stream": rendered.stream,
        "tools": list(rendered.tools),
        "images": list(rendered.images),
        "request_path": str(files.request_path),
        # The answer may be as long as the question was allowed to be;
        # `store.post_reply` reads this (#856).
        "reply_max_bytes": MAX_PROMPT_BYTES,
    }
    msg = store.send_message(
        root, body, store.Envelope(sender=f"openai:{channel}", meta=meta, max_bytes=MAX_PROMPT_BYTES)
    )
    return _Job(
        root=root,
        channel=channel,
        message_id=msg.id,
        request_id=files.token,
        created=int(time.time()),
        rendered=rendered,
    )


def _queue(intake: _Intake, data: Any) -> _Job:
    """Blocking part of accepting a request: files, then the mailbox.

    Whatever stops it -- a malformed message, a bad image, a prompt over
    the limit, a full disk -- the files it wrote on the way are removed
    before the refusal leaves (#856).
    """
    files = _Attachments(intake.root, uuid.uuid4().hex[:12])
    try:
        return _queue_request(intake, data, files)
    except BaseException:
        files.discard()
        raise


def _bridge_failure(exc: Exception) -> _Failure:
    """An exception nobody expected, as the 500 an OpenAI client can read."""
    return _Failure(500, f"{type(exc).__name__}: {exc}", "server_error", "bridge_error", {})


def _too_large(exc: web.HTTPRequestEntityTooLarge) -> _Failure:
    """The body is over the bridge's own request limit: 413 in OpenAI's envelope, not a 500."""
    detail = f" ({exc.text})" if exc.text else ""
    return _Failure(
        413,
        f"the request body is larger than the bridge accepts{detail}",
        "invalid_request_error",
        "request_too_large",
        {},
    )


class _Stream:
    """An open SSE response: frames out, and a keepalive when it has been quiet."""

    def __init__(self, resp: web.StreamResponse) -> None:
        """Wrap a response that has already been prepared."""
        self.resp = resp
        self.last_write = time.monotonic()

    async def write(self, frames: list[bytes]) -> None:
        """Send the frames in order."""
        for frame in frames:
            await self.resp.write(frame)
        self.last_write = time.monotonic()

    async def keepalive(self) -> None:
        """Send a comment line if nothing was written for ``KEEPALIVE_S``."""
        if time.monotonic() - self.last_write >= KEEPALIVE_S:
            await self.write([b": keepalive\n\n"])

    async def finish(self, frames: list[bytes]) -> None:
        """Send the last frames and close the stream."""
        await self.write(frames)
        await self.resp.write_eof()


class _Gateway:
    """The OpenAI-compatible endpoints, bound to one relay handler context."""

    def __init__(self, ctx) -> None:
        """Keep the handler context and the housekeeping clock."""
        self.ctx = ctx
        self.last_prune: dict[str, float] = {}

    def handlers(self) -> OpenAIHandlers:
        """Return the four gateway endpoints, ready to register."""
        return OpenAIHandlers(
            models=self.handle_v1_openai_models,
            chat_completions=self.handle_v1_openai_chat_completions,
            responses=self.handle_v1_openai_responses,
            embeddings=self.handle_v1_openai_embeddings,
        )

    def _error(self, failure: _Failure) -> web.Response:
        resp = self.ctx.cors_json_response(
            fmt.error_payload(
                failure.message,
                kind=failure.kind,
                refusal=fmt.Refusal(code=failure.code, param=failure.param, received=failure.received),
            ),
            status=failure.status,
        )
        resp.headers.update(failure.headers)
        return resp

    def _denied(self, request: web.Request) -> web.Response | None:
        refused = self.ctx.require_auth(request)
        if not refused:
            self.ctx.record_request()
            return None
        if refused.status == 429:
            retry = refused.headers.get("Retry-After", str(RETRY_AFTER_S))
            return self._error(
                _Failure(
                    429,
                    "too many failed authentication attempts, try again later",
                    "rate_limit_error",
                    "rate_limit_exceeded",
                    {"Retry-After": retry},
                )
            )
        return self._error(
            _Failure(refused.status, "missing or invalid bridge token", "authentication_error", "invalid_api_key", {})
        )

    async def _run(self, func: Callable[[], Any]) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self.ctx.executor, func)

    async def _maybe_prune(self, root: Path) -> None:
        """Housekeeping for one channel, at most hourly, never failing the request.

        The clock is per channel: with one shared clock the channel that
        spoke first after each hour took the turn and the rest were never
        pruned. And it clears ``claimed/`` as well as the attachments: a
        gateway channel is never written to through ``/v1/relay/send``,
        which was the only caller of ``store.prune``, so its claimed
        messages and lock files were kept forever (#856).
        """
        key = str(root)
        now = time.monotonic()
        if key in self.last_prune and now - self.last_prune[key] < PRUNE_EVERY_S:
            return
        self.last_prune[key] = now

        def sweep() -> None:
            store.prune(root)
            exchange.prune_attachments(root)

        with contextlib.suppress(Exception):  # housekeeping must never fail a request
            await self._run(sweep)

    def _stream_headers(self) -> dict[str, str]:
        """SSE headers, plus the CORS headers every other answer of the gateway carries.

        They are read off the response the context builds for a plain
        answer, so the two kinds of answer cannot drift apart: a browser
        client that may read the JSON result may read the stream (#856).
        """
        shared = self.ctx.cors_json_response({}).headers
        cors = {name: value for name, value in shared.items() if name.lower().startswith("access-control-")}
        return {**cors, **SSE_HEADERS}

    @staticmethod
    def _take_back(job: _Job) -> None:
        """Withdraw the question of a request that ended without an answer being waited for.

        ``await_reply`` withdraws on its own way out. This is for the ways
        out that do not pass through it: the caller left while the stream
        was being opened or a keepalive was being written, the handler was
        cancelled, something raised. Otherwise the message stays queued and
        an agent spends a turn answering a connection that is gone (#856).
        A message an agent already holds is left alone: `withdraw` says no.
        This runs on the event loop, so it does not wait to retry a delete.
        """
        with contextlib.suppress(Exception):
            exchange.withdraw(job.root, job.message_id, pause=None)

    def _hooks(self, request: web.Request, tick: Callable[[], Any] | None = None) -> exchange.Hooks:
        def is_gone() -> bool:
            transport = request.transport
            return transport is None or transport.is_closing()

        return exchange.Hooks(run=self._run, is_gone=is_gone, tick=tick)

    def _audit(self, job: _Job, status: str | None, waited: float) -> None:
        self.ctx.audit(
            {
                "type": "relay.openai",
                "kind": job.rendered.kind,
                "channel": job.channel,
                "id": job.message_id,
                "status": status,
                "waited_s": round(waited, 3),
            }
        )

    async def _settle(self, turn: _Turn, hooks: exchange.Hooks) -> tuple[_Failure | None, answers.Answer]:
        """Wait for the agent; return the failure to report, if any, and the answer."""
        outcome = await exchange.await_reply(turn.job.root, turn.job.message_id, turn.policy, hooks)
        answer = _answer_of(outcome)
        failure = _failure_for(outcome, turn.job.channel, turn.policy.timeout_s) or _declined(answer)
        self._audit(turn.job, failure.code if failure else outcome.status, outcome.waited_s)
        return failure, answer

    async def _plain(self, request: web.Request, turn: _Turn) -> web.Response:
        failure, answer = await self._settle(turn, self._hooks(request))
        if failure:
            return self._error(failure)
        return self.ctx.cors_json_response(turn.wire.body(turn.job, answer))

    async def _streamed(self, request: web.Request, turn: _Turn) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers=self._stream_headers())
        await resp.prepare(request)
        # From here on the status line is sent. Nothing may leave this
        # method as an exception: `_guarded` would answer it with a second
        # response on the same connection (#856).
        stream = _Stream(resp)
        try:
            await stream.write(turn.wire.opening(turn.job))
            failure, answer = await self._settle(turn, self._hooks(request, stream.keepalive))
            frames = turn.wire.failing(turn.job, failure) if failure else turn.wire.closing(turn.job, answer)
            await stream.finish(frames)
        except ConnectionError:
            # The caller left; there is nobody to tell.
            self._take_back(turn.job)
        except Exception as exc:  # pylint: disable=broad-exception-caught  # noqa: BLE001 -- reported inside the stream
            self._take_back(turn.job)
            self.ctx.record_request(is_error=True, count_request=False)
            with contextlib.suppress(ConnectionError):
                await stream.finish(turn.wire.failing(turn.job, _bridge_failure(exc)))
        return resp

    async def _answer(self, request: web.Request, job: _Job, wire: Any) -> web.StreamResponse:
        """Wait and answer; a request that ends in an exception is taken back first.

        Everything after the question is queued happens in here, the sweep
        and the look for a listener included: a handler cancelled at either
        of those awaits used to leave its question in the inbox (#856).
        """
        try:
            await self._maybe_prune(job.root)
            # Asked after queueing and before waiting, because it decides how
            # long this connection stays open. A channel nobody has polled is
            # not a race worth 20 seconds of silence: the caller needs the 503
            # with Retry-After, and any client with a shorter read timeout would
            # otherwise see a socket error instead of an answer.
            listening = await self._run(lambda: exchange.has_listener(job.root))
            policy = exchange.WaitPolicy(
                timeout_s=clamp_timeout(request.headers.get(TIMEOUT_HEADER)),
                absent_grace_s=ABSENT_GRACE_S if listening else NO_LISTENER_GRACE_S,
            )
            turn = _Turn(job, wire, policy)
            if job.rendered.stream:
                return await self._streamed(request, turn)
            return await self._plain(request, turn)
        except BaseException:
            self._take_back(job)
            raise

    async def _queued(self, intake: _Intake, data: Any) -> _Job:
        """Queue the question off the loop.

        A handler that is cancelled here does not stop the worker: the
        question can reach the inbox after the handler is gone, with nobody
        left to take it back. So the worker is not abandoned - when it
        finishes, what it queued is withdrawn (#856).
        """
        queueing = asyncio.get_running_loop().run_in_executor(self.ctx.executor, lambda: _queue(intake, data))
        try:
            return await asyncio.shield(queueing)
        except asyncio.CancelledError:
            queueing.add_done_callback(self._take_back_late)
            raise

    def _take_back_late(self, queueing: asyncio.Future) -> None:
        if queueing.cancelled() or queueing.exception() is not None:
            return
        self._take_back(queueing.result())

    async def _serve(self, request: web.Request, wire: Any) -> web.StreamResponse:
        try:
            # The read is the shared one, the envelope is not: `parse_json_body`
            # would hand back the bridge's `{"ok": false, "error": "..."}`, and
            # an OpenAI SDK reads `error.message`/`error.type` (#730). The
            # refusal itself - the sentence, the type word, a 413 left alone -
            # is `json_object_body`'s, so the gateway obeys the same rule as
            # every other documented endpoint instead of dialecting (#259).
            data = await json_object_body(request)
        except JsonBodyError as exc:
            # `received` arrives only when there is a JSON type to name: the
            # helper leaves it None for a body that never parsed, and the
            # document marks the field optional for exactly that reason.
            return self._error(_Failure(400, str(exc), "invalid_request_error", "invalid_json", {}, exc.received))
        except web.HTTPRequestEntityTooLarge as exc:
            # The shared reader lets this one through on purpose (#259): the
            # answer to it is "send less", not "fix the syntax". Left to the
            # catch-all below it became `500 bridge_error` (#856).
            return self._error(_too_large(exc))
        channel = channels.slug_channel(data.get("model"))
        root = channels.channel_root(self.ctx.relay_root(), channel)
        try:
            job = await self._queued(_Intake(root, channel, wire), data)
        except fmt.RequestError as exc:
            return self._error(
                _Failure(exc.status, str(exc), "invalid_request_error", exc.code, {}, exc.received, exc.param)
            )
        return await self._answer(request, job, wire)

    async def _guarded(self, request: web.Request, wire: Any) -> web.StreamResponse:
        refused = self._denied(request)
        if refused is not None:
            return refused
        try:
            return await self._serve(request, wire)
        # Whatever went wrong, the caller must get an OpenAI-shaped 500.
        except Exception as exc:  # pylint: disable=broad-exception-caught  # noqa: BLE001
            self.ctx.record_request(is_error=True, count_request=False)
            return self._error(_bridge_failure(exc))

    async def handle_v1_openai_models(self, request: web.Request) -> web.Response:
        """GET /openai/v1/models -- one entry per relay channel, and the default one.

        ``agent`` is always in the list, whether or not anything was sent to
        it yet: it is where a request without a usable ``model`` is queued,
        so it is a name that works. Listing it only when the list would
        otherwise be empty made the answer depend on what other programs had
        done (#856).
        """
        refused = self._denied(request)
        if refused is not None:
            return refused
        try:
            names = await self._run(lambda: channels.list_channels(self.ctx.relay_root()))
        except OSError as exc:
            self.ctx.record_request(is_error=True, count_request=False)
            return self._error(_bridge_failure(exc))
        return self.ctx.cors_json_response(fmt.models_list(sorted({*names, channels.DEFAULT_CHANNEL})))

    async def handle_v1_openai_chat_completions(self, request: web.Request) -> web.StreamResponse:
        """POST /openai/v1/chat/completions -- answered by the live agent."""
        return await self._guarded(request, _ChatWire)

    async def handle_v1_openai_responses(self, request: web.Request) -> web.StreamResponse:
        """POST /openai/v1/responses -- answered by the live agent."""
        return await self._guarded(request, _ResponsesWire)

    # No await in the body, and still a coroutine: aiohttp takes no other kind of handler.
    async def handle_v1_openai_embeddings(self, request: web.Request) -> web.Response:  # NOSONAR
        """POST /openai/v1/embeddings -- refused: an agent is not a vector model."""
        refused = self._denied(request)
        if refused is not None:
            return refused
        return self._error(
            _Failure(
                501,
                "embeddings are not available: this endpoint is answered by a live agent "
                "session, which cannot produce vectors",
                "invalid_request_error",
                "embeddings_unsupported",
                dict(NO_RETRY),
            )
        )


def make_openai_handlers(ctx) -> OpenAIHandlers:
    """Build the gateway endpoints on the relay's handler context."""
    return _Gateway(ctx).handlers()

"""Bounded delivery of native-forwarder events on the runner's existing tunnel."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import unquote, urlsplit

import httpx
from websockets.exceptions import ConnectionClosed

from omnigent.errors import ErrorCode
from omnigent.runner.transports.ws_tunnel.frames import (
    EVENT_USAGE_SEQ_CAPABILITY,
    EventAckFrame,
    EventBatchFrame,
    encode_frame,
)

_logger = logging.getLogger(__name__)
_EVENTS_PATH = re.compile(r"/v1/sessions/([^/]+)/events$")
_MAX_EVENTS = 32
_MAX_BATCH_BYTES = 256 * 1024
_MAX_PENDING_BATCHES = 34  # Two active workers plus 32 queued batches.
_USAGE_TYPE = "external_session_usage"
# A usage report not acknowledged within this bound goes over HTTP instead, so
# the cost a budget check reads lags HTTP delivery by at most this much.
_USAGE_TUNNEL_TIMEOUT_S = 2.0
# Acknowledgement error telling the runner to post this session's usage over HTTP.
USAGE_USE_HTTP_ERROR = "use_http"
# How long a session stays on HTTP after a ``use_http`` answer. Bounded, so a
# server that turns usage-over-tunnel off and on again gets the session back
# without a runner restart, while asking it at most once per period.
_USAGE_HTTP_PIN_S = 300.0


class TunnelIngestUnsupported(Exception):
    """The connected server does not support event ingestion on this tunnel."""


@dataclass
class _QueuedEvents:
    """An admitted source batch retaining its lock and acknowledged prefix."""

    session_id: str
    events: list[dict[str, Any]]
    result: asyncio.Future[EventAckFrame]
    lock: asyncio.Lock
    applied: int = 0
    pass_through: bool = False
    trace_context: dict[str, str] | None = None


class RunnerEventDispatcher:
    """Queue source-replayable events; retain them until a server acknowledgement.

    Each forwarder awaits delivery before advancing its on-disk source cursor.
    A disconnected socket cancels only the current attempt: the worker waits
    for the next ready tunnel generation and retransmits source-keyed items.
    """

    def __init__(self) -> None:
        self._state = "disconnected"
        self._state_changed = asyncio.Event()
        self._ever_ready = False
        self._capabilities: frozenset[str] = frozenset()
        self._generation = 0
        self._send: Callable[[str], Awaitable[None]] | None = None
        self._pending: dict[str, asyncio.Future[EventAckFrame]] = {}
        self._queue: asyncio.Queue[_QueuedEvents] = asyncio.Queue(maxsize=_MAX_PENDING_BATCHES)
        # Retries retain their admission slot, leaving room to requeue without
        # both workers blocking behind producers that filled the queue.
        self._capacity = asyncio.BoundedSemaphore(_MAX_PENDING_BATCHES)
        self._locks: dict[str, asyncio.Lock] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._outstanding = 0
        self._last_dispatch_at: float | None = None

    @property
    def has_pending(self) -> bool:
        """Keep the runner alive while durable source events await an ACK."""
        return self._outstanding > 0

    @property
    def is_ready(self) -> bool:
        """Whether the current tunnel generation accepts events right now."""
        return self._state == "ready"

    @property
    def generation(self) -> int:
        """Count of ready tunnel generations, which changes on each event.ready."""
        return self._generation

    def supports(self, capability: str) -> bool:
        """Whether the ready tunnel generation advertised *capability*."""
        return self._state == "ready" and capability in self._capabilities

    @property
    def last_dispatch_at(self) -> float | None:
        """Loop time of the last server-acknowledged batch, if any.

        The runner idle watchdog reads this so an actively forwarding native
        sub-agent counts as runner work while its parent session is idle.
        """
        return self._last_dispatch_at

    def _set_state(self, state: str) -> None:
        self._state = state
        changed = self._state_changed
        self._state_changed = asyncio.Event()
        changed.set()

    def connected(self, send: Callable[[str], Awaitable[None]]) -> None:
        """Start capability negotiation for this connection generation."""
        self._send = send
        self._set_state("negotiating")

    async def _mode(self, *, initial_fallback: bool, preview: bool = False) -> bool:
        """Return tunnel support for this connection, waiting through outages."""
        while True:
            state = self._state
            changed = self._state_changed
            if state == "ready":
                return True
            if state == "unsupported":
                return False
            if state == "negotiating":
                try:
                    await asyncio.wait_for(changed.wait(), timeout=0.5)
                except TimeoutError:
                    if self._state == "negotiating":
                        self._set_state("unsupported")
                continue
            if initial_fallback and not self._ever_ready:
                try:
                    await asyncio.wait_for(changed.wait(), timeout=0.5)
                except TimeoutError:
                    return False
            elif preview:
                await asyncio.wait_for(changed.wait(), timeout=1.0)
            else:
                await changed.wait()

    async def wait_for_first_ready(self) -> bool:
        """Use HTTP on an old server, but retain work through a real outage."""
        if self._ever_ready and self._state == "disconnected":
            return True
        return await self._mode(initial_fallback=True)

    def ready(
        self, send: Callable[[str], Awaitable[None]], capabilities: Iterable[str] = ()
    ) -> None:
        """Enable delivery only after the current tunnel receives event.ready."""
        self._send = send
        self._ever_ready = True
        self._capabilities = frozenset(capabilities)
        self._generation += 1
        self._set_state("ready")

    def disconnected(self) -> None:
        """Wake pending attempts; source events remain queued for replay."""
        self._send = None
        self._set_state("disconnected")
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionError("runner tunnel disconnected"))
        self._pending.clear()

    def acknowledge(self, ack: EventAckFrame) -> None:
        """Resolve only an acknowledgement from the current tunnel generation."""
        future = self._pending.pop(ack.id, None)
        if future is not None and not future.done():
            future.set_result(ack)

    async def submit(
        self,
        session_id: str,
        events: list[dict[str, Any]],
        *,
        pass_through: bool = False,
        trace_context: dict[str, str] | None = None,
    ) -> EventAckFrame:
        """Backpressure the producer until its ordered batch is acknowledged.

        With *pass_through*, the first acknowledgement is returned as is and a
        tunnel that is not ready or drops raises, so the caller can use HTTP
        instead of waiting for a retry.
        """
        if not self._workers:
            self._workers = [
                asyncio.create_task(self._worker(), name=f"runner-event-worker-{i}")
                for i in range(2)
            ]
        result: asyncio.Future[EventAckFrame] = asyncio.get_running_loop().create_future()
        self._outstanding += 1
        lock = self._locks.setdefault(session_id, asyncio.Lock())
        owns_lock = False
        owns_capacity = False
        try:
            # Wait before taking a worker so one stalled session cannot occupy
            # both workers. The queued item owns the lock through delivery cleanup.
            await lock.acquire()
            owns_lock = True
            await self._capacity.acquire()
            owns_capacity = True
            self._queue.put_nowait(
                _QueuedEvents(
                    session_id,
                    events,
                    result,
                    lock,
                    pass_through=pass_through,
                    trace_context=trace_context,
                )
            )
            owns_lock = False
            owns_capacity = False
            return await result
        finally:
            self._outstanding -= 1
            if not result.done():
                result.cancel()
            if owns_lock:
                lock.release()
            if owns_capacity:
                self._capacity.release()

    async def _worker(self) -> None:
        while True:
            batch = await self._queue.get()
            result = batch.result
            requeued = False
            try:
                if result.cancelled():
                    continue
                delivery = asyncio.create_task(
                    self._deliver(
                        batch.session_id,
                        batch.events[batch.applied :],
                        pass_through=batch.pass_through,
                        trace_context=batch.trace_context,
                    )
                )

                def stop_abandoned(
                    future: asyncio.Future[EventAckFrame],
                    delivery_task: asyncio.Task[EventAckFrame] = delivery,
                ) -> None:
                    if future.cancelled():
                        delivery_task.cancel()

                result.add_done_callback(stop_abandoned)
                try:
                    ack = await delivery
                finally:
                    result.remove_done_callback(stop_abandoned)
                if result.done():
                    continue
                batch.applied += ack.applied
                if batch.applied == len(batch.events):
                    result.set_result(EventAckFrame(ack.id, batch.applied))
                elif batch.pass_through or not ack.retryable:
                    result.set_result(
                        EventAckFrame(ack.id, batch.applied, ack.error, retryable=ack.retryable)
                    )
                elif all(event["type"] == "external_output_text_delta" for event in batch.events):
                    raise ConnectionError("preview backpressure")
                else:
                    await asyncio.sleep(0.25)
                    if not result.done():
                        self._queue.put_nowait(batch)
                        requeued = True
            except asyncio.CancelledError:
                worker = asyncio.current_task()
                if not result.cancelled() or (worker is not None and worker.cancelling()):
                    raise
            except Exception as exc:  # noqa: BLE001 - propagate to the waiting producer.
                if not result.done():
                    result.set_exception(exc)
            finally:
                if not requeued:
                    batch.lock.release()
                    self._capacity.release()
                self._queue.task_done()

    async def _deliver(
        self,
        session_id: str,
        events: list[dict[str, Any]],
        *,
        pass_through: bool = False,
        trace_context: dict[str, str] | None = None,
    ) -> EventAckFrame:
        preview = all(event["type"] == "external_output_text_delta" for event in events)
        while True:
            if pass_through and self._state != "ready":
                raise ConnectionError("runner tunnel is not ready")
            if not await self._mode(initial_fallback=False, preview=preview):
                raise TunnelIngestUnsupported
            send = self._send
            if send is None:
                continue
            batch_id = uuid.uuid4().hex
            future: asyncio.Future[EventAckFrame] = asyncio.get_running_loop().create_future()
            self._pending[batch_id] = future
            try:
                await send(
                    encode_frame(EventBatchFrame(batch_id, session_id, events, trace_context))
                )
                ack = await asyncio.wait_for(future, timeout=30.0)
            except (ConnectionError, ConnectionClosed, OSError, TimeoutError):
                # An ACK can disappear after the server committed the item.
                # All durable events admitted here carry a stable source_id.
                if preview or pass_through:
                    raise
                return EventAckFrame(batch_id, 0, retryable=True)
            finally:
                self._pending.pop(batch_id, None)
                # A disconnect may fail the future after its waiter stopped; mark it retrieved.
                if future.done() and not future.cancelled():
                    future.exception()
            # Only an acknowledged batch counts: a send that never reached the
            # server must not look like forwarder progress to the watchdog.
            self._last_dispatch_at = asyncio.get_running_loop().time()
            if ack.applied < 0 or ack.applied > len(events):
                raise ValueError("invalid event acknowledgement")
            return ack


class TunnelEventClient(httpx.AsyncClient):
    """Use the tunnel for supported native events; keep every other HTTP RPC."""

    def __init__(self, *, event_dispatcher: RunnerEventDispatcher, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._event_dispatcher = event_dispatcher
        # Usage reports are absolute snapshots without a source_id. Once the
        # server orders them, every report from this client carries
        # ``[epoch, n]`` on either transport so a late copy cannot regress a
        # newer one.
        self._usage_session_id: str | None = None
        self._usage_epoch = uuid.uuid4().hex
        self._usage_count = 0
        self._usage_seq_enabled = False
        self._usage_degraded_generation: int | None = None
        # Session id -> loop time until which its usage reports go over HTTP.
        self._usage_http_until: dict[str, float] = {}
        self.usage_http_pins = 0

    def set_usage_report_session(self, session_id: str | None) -> None:
        """Allow *session_id*'s own usage reports on the tunnel; ``None`` allows none.

        Only the forwarder of a top-level session names one, so a child
        session's usage always takes the HTTP route and its checks.
        """
        self._usage_session_id = session_id

    async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
        url = args[0] if args else kwargs.get("url")
        if not isinstance(url, (str, httpx.URL)):
            return await super().post(*args, **kwargs)
        match = _EVENTS_PATH.search(urlsplit(str(url)).path)
        if match is None:
            return await super().post(*args, **kwargs)
        value: object = kwargs.get("json")
        if value is None and isinstance(kwargs.get("content"), bytes):
            try:
                value = json.loads(kwargs["content"])
            except ValueError:
                return await super().post(*args, **kwargs)
        if (
            isinstance(value, dict)
            and value.get("type") == _USAGE_TYPE
            and isinstance(value.get("data"), dict)
            and kwargs.get("json") is value
            and unquote(match.group(1)) == self._usage_session_id
        ):
            return await self._post_usage(unquote(match.group(1)), value, args, kwargs)
        if isinstance(value, dict):
            events = [value]
        elif isinstance(value, list) and value and all(isinstance(e, dict) for e in value):
            events = cast("list[dict[str, Any]]", value)
        else:
            return await super().post(*args, **kwargs)
        if not all(
            event.get("type") == "external_output_text_delta"
            or (
                event.get("type") == "external_conversation_item"
                and isinstance(event.get("data"), dict)
                and isinstance(event["data"].get("source_id"), str)
                and bool(event["data"]["source_id"])
            )
            for event in events
        ):
            return await super().post(*args, **kwargs)
        # Child-history callers inspect each item_id in the HTTP batch
        # acknowledgement; even a one-entry array needs a list response.
        session_id = unquote(match.group(1))
        if (
            (
                isinstance(value, list)
                and any(event.get("type") == "external_conversation_item" for event in events)
            )
            or len(events) > _MAX_EVENTS
            # The dispatcher assigns a 32-character UUID; both IDs count toward
            # the server's wire limit, even when the event payload alone fits.
            or len(encode_frame(EventBatchFrame("0" * 32, session_id, events)).encode("utf-8"))
            > _MAX_BATCH_BYTES
        ):
            return await super().post(*args, **kwargs)
        if not await self._event_dispatcher.wait_for_first_ready():
            return await super().post(*args, **kwargs)
        request = self.build_request("POST", url)
        try:
            submit = self._event_dispatcher.submit(session_id, events)
            if all(event["type"] == "external_output_text_delta" for event in events):
                ack = await asyncio.wait_for(submit, timeout=2.0)
            else:
                ack = await submit
        except TunnelIngestUnsupported:
            return await super().post(*args, **kwargs)
        except (ConnectionClosed, OSError):
            # Preview is best-effort. Final transcript items retain their
            # source cursor and will be retried after the tunnel returns.
            _logger.debug("Native event preview could not reach the server")
            return await self._synthetic_response(503, request=request)
        if ack.applied == len(events):
            return await self._synthetic_response(202, request=request, json={"queued": False})
        if ack.retryable:
            status = 503
        elif ack.error == ErrorCode.FORBIDDEN:
            # Wrong-runner refusal (session moved to another host), not a malformed event.
            status = 403
        else:
            status = 422
        return await self._synthetic_response(
            status,
            json={"detail": ack.error or "event batch was not accepted"},
            request=request,
        )

    async def _post_usage(
        self,
        session_id: str,
        event: dict[str, Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> httpx.Response:
        """Deliver one usage report on the ready tunnel, else over HTTP at once.

        Anything short of an applied acknowledgement within
        :data:`_USAGE_TUNNEL_TIMEOUT_S` posts the same report over HTTP, so the
        caller only sees the HTTP outcome and never a tunnel retry or backoff.
        """
        dispatcher = self._event_dispatcher
        if dispatcher.supports(EVENT_USAGE_SEQ_CAPABILITY):
            self._usage_seq_enabled = True
        if not self._usage_seq_enabled:
            return await super().post(*args, **kwargs)
        self._usage_count += 1
        event = {
            **event,
            "data": {**event["data"], "usage_seq": [self._usage_epoch, self._usage_count]},
        }
        kwargs = {**kwargs, "json": event}
        generation = dispatcher.generation
        now = asyncio.get_running_loop().time()
        if self._usage_http_until.get(session_id, now) <= now:
            self._usage_http_until.pop(session_id, None)
        if (
            session_id in self._usage_http_until
            or not dispatcher.supports(EVENT_USAGE_SEQ_CAPABILITY)
            or self._usage_degraded_generation == generation
        ):
            return await super().post(*args, **kwargs)
        url = args[0] if args else kwargs["url"]
        try:
            ack = await asyncio.wait_for(
                dispatcher.submit(
                    session_id, [event], pass_through=True, trace_context=_trace_context()
                ),
                timeout=_USAGE_TUNNEL_TIMEOUT_S,
            )
        except TimeoutError:
            # A stalled tunnel can take far longer to close than a budget
            # check can wait, so later reports skip it until the next ready.
            self._usage_degraded_generation = generation
            _logger.info(
                "Usage report was not acknowledged on the runner tunnel; using HTTP",
                extra={"session_id": session_id},
            )
            return await super().post(*args, **kwargs)
        except (TunnelIngestUnsupported, ConnectionError, ConnectionClosed, OSError, ValueError):
            return await super().post(*args, **kwargs)
        if ack.applied == 1:
            return await self._synthetic_response(
                202, request=self.build_request("POST", url), json={"queued": False}
            )
        if ack.error == USAGE_USE_HTTP_ERROR:
            self._usage_http_until[session_id] = now + _USAGE_HTTP_PIN_S
            self.usage_http_pins += 1
            _logger.info(
                "Server asked for this session's usage over HTTP; pins=%d",
                self.usage_http_pins,
                extra={"session_id": session_id},
            )
        return await super().post(*args, **kwargs)

    async def _synthetic_response(
        self, status: int, *, request: httpx.Request, json: object | None = None
    ) -> httpx.Response:
        """Run HTTP-compatible response hooks for successful tunnel progress."""
        response = httpx.Response(status, request=request, json=json)
        for hook in self.event_hooks.get("response", []):
            await hook(response)
        return response


def _trace_context() -> dict[str, str] | None:
    """Return the active span's W3C context for a tunnel frame, if any."""
    from omnigent.runtime import telemetry

    if not telemetry.telemetry_enabled():
        return None
    return telemetry.inject_trace_context({}) or None

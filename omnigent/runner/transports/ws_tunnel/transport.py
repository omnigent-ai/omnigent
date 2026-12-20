"""Server-side ``WSTunnelTransport`` — httpx transport that tunnels
HTTP through a runner's WebSocket (Phase 4).

Per ``designs/RUNNER.md`` §3 "Sketch of the adapters", this is an
``httpx.AsyncBaseTransport`` subclass. Every existing call site
that uses ``httpx.AsyncClient`` keeps working unchanged — only the
transport object handed to the client differs.

Wire flow per request:
1. Allocate a fresh ``req_id`` (uuid4 hex).
2. Open reassembly state in the registry.
3. Send a :class:`RequestFrame` over the runner's WebSocket.
4. Await the :class:`ResponseHeadFrame` for status + headers.
5. Stream :class:`ResponseBodyFrame` chunks until
   :class:`ResponseEndFrame` or session abort.
6. Close the request in the registry.

If the runner is offline (no session in registry) → raise
``httpx.ConnectError``. If the tunnel closes mid-request → the
abort propagates as a ``ConnectionError`` from the body iterator.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator

import httpx

from omnigent.runner.transports.ws_tunnel.frames import (
    BODY_CHUNK_MAX_BYTES,
    CAP_REQUEST_BODY_CHUNKS,
    CHUNKED_BODY_ENCODING,
    PendingBodyChunk,
    RequestCancelFrame,
    RequestFrame,
    ResponseBodyFrame,
    body_chunk_slices,
    decode_body,
    encode_body,
    encode_frame,
)
from omnigent.runner.transports.ws_tunnel.registry import RequestState, TunnelRegistry

# A session event sent to the runner: a user message, approval, or other input
# that can start work there.
_SESSION_EVENTS_PATH = re.compile(r"^/v1/sessions/[^/]+/events$")


class _TunneledByteStream(httpx.AsyncByteStream):
    """Adapts the registry's body queue into an ``httpx.AsyncByteStream``."""

    def __init__(
        self,
        registry: TunnelRegistry,
        runner_id: str,
        req_id: str,
        state: RequestState,
    ) -> None:
        self._registry = registry
        self._runner_id = runner_id
        self._req_id = req_id
        self._state = state

    async def __aiter__(self) -> AsyncIterator[bytes]:
        state = self._state
        try:
            while True:
                item = await state.body_queue.get()
                if state.aborted_with is not None:
                    raise state.aborted_with
                if item is None:
                    # Sentinel: end-event signalled, no more chunks.
                    break
                # Mypy/runtime: item must be a ResponseBodyFrame here.
                if isinstance(item, ResponseBodyFrame):
                    yield decode_body(item.body, item.encoding)
        finally:
            self._registry.close_request(
                self._runner_id,
                self._req_id,
                session=state.session,
            )

    async def aclose(self) -> None:
        # Close the request from the caller side — typically called
        # when the consumer's ``async with`` exits early (e.g. SSE
        # client disconnect). The transport translates this into a
        # request.cancel frame so the runner aborts.
        state = self._state
        if self._registry.request_is_open(state.session, self._req_id):
            try:  # noqa: SIM105 — contextlib.suppress doesn't work with await
                await self._registry.send_text(
                    state.session,
                    encode_frame(
                        RequestCancelFrame(
                            id=self._req_id,
                            reason="client_disconnected",
                        )
                    ),
                )
            except Exception:  # noqa: BLE001 — best-effort cleanup
                pass
        self._registry.close_request(
            self._runner_id,
            self._req_id,
            session=state.session,
        )


# A request extension: a caller that gives up before the head wants the request dropped
# if still queued, and stopped on the runner otherwise. Others keep being delivered.
CANCEL_ON_ABANDON = "runner_tunnel_cancel_on_abandon"
REQUIRED_CAPABILITY = "runner_tunnel_required_capability"


class MissingRunnerCapability(httpx.TransportError):
    """The connected runner cannot handle this request. Nothing was sent."""


class WSTunnelTransport(httpx.AsyncBaseTransport):
    """httpx transport that tunnels each request through a runner WebSocket.

    Construct one transport per (registry, runner_id) pair (or share
    one via a thin lookup that resolves runner_id per request — that's
    a higher-level routing concern, not this transport's).

    :param registry: The :class:`TunnelRegistry` that owns the runner's
        live WebSocket and reassembly state.
    :param runner_id: Which runner this transport routes to.
    """

    def __init__(self, registry: TunnelRegistry, runner_id: str) -> None:
        self._registry = registry
        self._runner_id = runner_id

    async def wait_for_runner(self, timeout_s: float) -> bool:
        """
        Wait until this transport's runner has a live tunnel or the timeout expires.

        Lets a caller that just saw the runner go offline park until it
        re-registers, instead of retrying requests on a fixed interval.

        :param timeout_s: Maximum seconds to wait, e.g. ``90.0``.
        :returns: ``True`` when the runner is registered when the wait ends.
        """
        return (
            await self._registry.wait_for_runner(self._runner_id, timeout_s=timeout_s) is not None
        )

    def connection_generation(self) -> int | None:
        """The generation of the runner's tunnel connection here; ``None`` when not connected."""
        session = self._registry.get(self._runner_id)
        return session.generation if session is not None else None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        session = self._registry.get(self._runner_id)
        if session is None:
            # The runner is offline. Raising ConnectError matches
            # what httpx would emit for a TCP connect failure, so
            # the call site's exception handling for "runner went
            # away" is identical to "TCP connect refused."
            raise httpx.ConnectError(f"runner {self._runner_id!r} is offline")

        generation = request.extensions.get("runner_tunnel_generation")
        required = request.extensions.get(REQUIRED_CAPABILITY)
        if required is not None:
            if required not in session.hello.capabilities:
                raise MissingRunnerCapability(required, request=request)
            # A reconnect during the body read must not bypass the capability check.
            if generation is None:
                generation = session.generation

        req_id = uuid.uuid4().hex
        cancel_on_abandon = request.extensions.get(CANCEL_ON_ABANDON) is True
        # Read the request body up front. A small one rides inside the request frame;
        # a large one follows it as binary chunks when the runner accepts them.
        body = await request.aread() if request.content else b""

        try:
            state = self._registry.open_request(
                self._runner_id,
                req_id,
                generation=generation,
            )
        except KeyError as exc:
            raise httpx.ConnectError(f"runner {self._runner_id!r} is offline") from exc
        try:
            frame = RequestFrame(
                id=req_id,
                method=request.method,
                path=request.url.path,
                query_string=request.url.query.decode("utf-8"),
                headers=[[k, v] for k, v in request.headers.items()],
                # Best-effort hint for streaming responses;
                # not load-bearing on the runner side.
                stream=True,
            )
            body_chunks: list[PendingBodyChunk] = []
            if (
                len(body) > BODY_CHUNK_MAX_BYTES
                and CAP_REQUEST_BODY_CHUNKS in state.session.hello.capabilities
            ):
                # Raw bytes in bounded messages: no JSON or base64 copy of the body, and
                # compressing each message holds the loop only briefly.
                frame.encoding = CHUNKED_BODY_ENCODING
                frame.body_length = len(body)
                body_chunks = body_chunk_slices(req_id, body)
            elif body:
                content_type = request.headers.get("content-type", "application/json")
                frame.body, frame.encoding = encode_body(body, content_type)
            tracked_id = req_id if cancel_on_abandon else None
            if body_chunks:
                await self._registry.send_request(
                    state.session, encode_frame(frame), body_chunks, request_id=tracked_id
                )
            else:
                await self._registry.send_text(
                    state.session, encode_frame(frame), request_id=tracked_id
                )
            if request.method == "POST" and _SESSION_EVENTS_PATH.match(request.url.path):
                self._registry.note_work_dispatched(self._runner_id)
            # Block until the response head arrives (or the tunnel
            # aborts the request).
            head = await state.head_future
        except BaseException:
            # Failed or given up before its head: free the slot. A caller that asked is
            # also spared delivery: its frame is dropped if queued, else the runner stops.
            if cancel_on_abandon:
                self._registry.cancel_request(self._runner_id, req_id, state.session)
            else:
                self._registry.close_request(self._runner_id, req_id, session=state.session)
            raise

        # Wrap the body queue as an httpx AsyncByteStream. The stream
        # owns close_request() — cleanup happens when the response
        # iterator finishes or the consumer's `async with` exits.
        stream = _TunneledByteStream(self._registry, self._runner_id, req_id, state)
        return httpx.Response(
            status_code=head.status,
            headers=[(k, v) for k, v in head.headers],
            stream=stream,
            request=request,
            extensions={
                "omnigent_runner_connection": {
                    "runner_id": state.session.runner_id,
                    "runner_version": state.session.hello.runner_version,
                    "connection_id": state.session.hello.connection_id,
                    "generation": state.session.generation,
                }
            },
        )

    async def aclose(self) -> None:
        # Nothing to close — the transport doesn't own connections;
        # the registry does. Implementing this lets httpx call it
        # without exploding.
        pass

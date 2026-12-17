"""Stop a session read's handler once its client has gone.

Under uvicorn an HTTP handler keeps running after its client disconnects: only a
streaming response's body loop listens for ``http.disconnect``. A read that is
still waiting on the database when its tab gives up therefore runs to the end,
and every ``asyncio.to_thread`` hop it has left joins the shared executor queue
ahead of live requests. During a slow-database episode, impatient tabs that
retry (and session streams that reconnect) stack up thousands of such jobs, and
the server drains them for clients that are no longer there.

:class:`ClientDisconnectCancellationMiddleware` watches ``receive()`` for the
disconnect and cancels the request's task while no response has started.
Cancelling the task cancels the executor job it awaits, so a queued read never
starts. Scope:

* Only ``GET`` on :data:`CANCELLABLE_READ_ROUTES`: the session list, one
  session, and a session's event stream. These handlers read and probe; the
  managed deployment already cancels them on disconnect. What else they reach
  is safe to stop at any await: the stream's runner relay is a task of its own,
  an OAuth credential refresh stores what the provider issued even if its
  caller is cancelled (``await_joined``), and the pending-count and liveness
  repairs are best-effort and recur on the next read. Every other request,
  including GETs that write (an OAuth callback, a repo list that refreshes a
  credential), keeps finishing after its client leaves, as before. A route
  joins the list only once everything its handler reaches is known to be safe
  to stop at any await.
* Before ``http.response.start`` only: the session reads, and the stream's setup
  reads. Once a response has started, the disconnect is passed to the app, and a
  streaming response ends itself as it always has.
* Work that must outlive the request (``await_joined`` / ``to_thread_joined``,
  ``asyncio.shield``, tasks it spawned) keeps its own semantics.

These routes take no request body. If a GET did send a body the app never reads,
its second frame would wait in the one-slot handoff and the disconnect behind it
would go unseen: that request simply runs on, as without this middleware.

The handler keeps running in the request's own task, so context variables and
the outer error handling behave exactly as without this middleware. A
deployment that already cancels requests in an outer ASGI layer can wrap this
app: the outer layer owns the disconnect and cancels the request task itself,
and this middleware never adds a second cancellation.

The ``cancel_abandoned_reads`` feature gates it. The gate is read when a request
arrives and again when its disconnect does, so turning it off also spares reads
already in flight: their disconnect is handed to the app, as with the gate off.
"""

from __future__ import annotations

import asyncio
import re

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from omnigent.server.feature_flags import DeploymentGate, deployment_gate_enabled

_GATE_NAME = "cancel_abandoned_reads"
# GET routes whose handlers only read, so stopping one at any await loses nothing.
CANCELLABLE_READ_ROUTES: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        r"^/v1/sessions$",
        r"^/v1/sessions/[^/]+$",
        r"^/v1/sessions/[^/]+/stream$",
    )
)
_DISCONNECT: Message = {"type": "http.disconnect"}


def _retrieve(task: asyncio.Task[None]) -> None:
    if not task.cancelled():
        task.exception()


class ClientDisconnectCancellationMiddleware:
    """Cancel a read request's handler when its client disconnects first.

    :param app: Downstream ASGI app.
    :param routes: Paths of the GET routes it may cancel, e.g. ``/v1/sessions/{id}``.
    :param enabled: The gate, read per request and again at the disconnect. While
        it is off, requests pass straight through.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        enabled: DeploymentGate = True,
        routes: tuple[re.Pattern[str], ...] = CANCELLABLE_READ_ROUTES,
    ) -> None:
        self.app = app
        self._enabled = enabled
        self._routes = routes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request_task = asyncio.current_task()
        if (
            scope["type"] != "http"
            or scope.get("method") != "GET"
            or not any(route.match(scope.get("path", "")) for route in self._routes)
            or request_task is None
            or not deployment_gate_enabled(self._enabled, _GATE_NAME)
        ):
            await self.app(scope, receive, send)
            return
        # The watcher is the sole caller of the server's receive, so it sees the
        # disconnect while the handler waits on a thread. A one-slot queue hands
        # request messages on in order without reading ahead of the app.
        messages: asyncio.Queue[Message] = asyncio.Queue(maxsize=1)
        response_started = False
        response_complete = False
        disconnected = False
        finished = False
        cancelled = False

        async def watch_receive() -> None:
            nonlocal disconnected, cancelled
            while True:
                message = await receive()
                if message["type"] != "http.disconnect":
                    await messages.put(message)
                    continue
                disconnected = True
                # Servers also report a disconnect once a response has completed.
                if finished or response_complete:
                    return
                if not response_started and deployment_gate_enabled(self._enabled, _GATE_NAME):
                    cancelled = True
                    request_task.cancel()
                    return
                # A started (streaming) response listens for the disconnect itself, and
                # with the gate turned off the app sees it as it would without us.
                await messages.put(message)
                return

        async def receive_message() -> Message:
            if disconnected and messages.empty():
                return _DISCONNECT
            return await messages.get()

        async def send_message(message: Message) -> None:
            nonlocal response_started, response_complete
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_complete = True

        watcher = asyncio.create_task(watch_receive())
        watcher.add_done_callback(_retrieve)
        try:
            await self.app(scope, receive_message, send_message)
        except asyncio.CancelledError:
            # Swallow only our own cancellation. One requested elsewhere (server
            # shutdown, an outer layer tearing the request down) still propagates.
            if not cancelled or request_task.uncancel() > 0:
                raise
        else:
            if cancelled:
                # The app absorbed the cancellation; clear it so later awaits and
                # timeouts on this task do not see a stale cancel request.
                request_task.uncancel()
        finally:
            finished = True
            watcher.cancel()

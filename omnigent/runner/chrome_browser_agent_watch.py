"""Watch the host-Chrome tabs an agent has used; see docs/chrome-browser.md.

A watch lives as long as its tab and fails closed: a request waits for the
agent navigation policy before it is sent, a frame or worker it can't hold is
never resumed, and a document it didn't see Chrome fetch from a permitted
address (or that opened a WebSocket to one that isn't) is withheld from the
agent. Once a watch ends, everything it approved is withheld, and while an
action is using a watch it is neither evicted nor closed; closing one sends its
tab to ``about:blank``. A network-level egress proxy for host Chrome would make
the request holds, connected-address taint and WebSocket checks unnecessary.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

import websockets.exceptions

from omnigent.runner.agent_navigation_policy import (
    agent_connection_error,
    agent_navigation_error,
    check_agent_navigation,
    loopback_port,
)
from omnigent.runner.chrome_browser import CdpCommandError, CdpConnection, attach_to_tab

_logger = logging.getLogger(__name__)

# Documents remembered per tab; older ones are long gone from its history's front.
_MAX_DOCUMENTS: Final[int] = 64
# Tabs watched at once; each holds one loopback DevTools connection.
_MAX_WATCHES: Final[int] = 64
# How long shutdown keeps a watch an action is using, for the action to stop first.
_RETIRE_WAIT_S: Final[float] = 2.0
_RETIRE_POLL_S: Final[float] = 0.05
# How long a check waits for the watch to hear about a document just loaded.
_RECORD_WAIT_S: Final[float] = 0.5
_RETIRED_REQUEST_ERROR: Final[str] = "navigation blocked: the runner stopped guarding this tab"
# How long each step of closing a watch (refusing a held request, blanking the tab) may take.
_RELEASE_TIMEOUT_S: Final[float] = 2.0
_RELEASE_ERRORS: Final[tuple[type[BaseException], ...]] = (
    CdpCommandError,
    ConnectionError,
    TimeoutError,
    websockets.exceptions.ConnectionClosed,
)
_ENDED_ERROR: Final[str] = (
    "the runner stopped watching this tab (it closed, or its connection dropped); try again"
)
_UNGUARDED_ERROR: Final[str] = (
    "the runner couldn't hold one of this page's frames or workers to the agent's network "
    "policy, so the page isn't shown to the agent"
)
_CHECKING_ERROR: Final[str] = (
    "the page opened a WebSocket the runner is still checking; try again in a moment"
)
_FETCH_PATTERNS: Final[Mapping[str, Any]] = {
    "patterns": [{"urlPattern": "*", "requestStage": "Request"}]
}
# How long a policy verdict for an origin is reused before it is judged again.
_VERDICT_TTL_S: Final[float] = 30.0
_MAX_VERDICTS: Final[int] = 256
_AUTO_ATTACH: Final[Mapping[str, Any]] = {
    "autoAttach": True,
    "waitForDebuggerOnStart": True,
    "flatten": True,
}
_UNSEEN_ERROR: Final[str] = (
    "the agent hasn't seen where this page was loaded from; reload it with "
    "browser_reload, or navigate to it, first"
)
_FOREIGN_BLANK_ERROR: Final[str] = (
    "it's a blank page another page may have written into, which the agent can't check"
)
_BLANK_URLS: Final[frozenset[str]] = frozenset({"", "about:blank"})


@dataclass
class _Document:
    """One main document of the tab, as the watch saw it load."""

    url: str
    # Chrome reported the address it connected to for the document itself.
    connected: bool = False
    # Why the agent may not see it, once anything it loaded failed the policy.
    error: str | None = None
    # The watch blanked the tab itself. Chrome gives a blank page it navigates to
    # (rather than a page's script) an origin of its own, so no other page can write
    # into it: not its markup, nor shadow roots or stylesheets markup doesn't show.
    blanked_by_watch: bool = False


class TabWatch:
    """Records what one tab's documents connected to, while the tab lives."""

    def __init__(
        self,
        cdp: CdpConnection,
        session_id: str,
        target_id: str,
        on_end: Callable[[str], None],
        devtools_port: int | None = None,
    ) -> None:
        self.target_id = target_id
        # Chrome's own DevTools port: loopback, but never the agent's to open.
        self._devtools_port = devtools_port
        # Policy verdicts by origin, each kept briefly: DNS answers change.
        self._verdicts: dict[str, tuple[float, str | None]] = {}
        self._pending_verdicts: dict[str, asyncio.Future[str | None]] = {}
        # Why the policy stopped the tab's main document during the running action.
        self.blocked_document_error: str | None = None
        self._cdp = cdp
        self._session_id = session_id
        self._on_end = on_end
        self._documents: OrderedDict[str, _Document] = OrderedDict()
        self._main_frame_id: str | None = None
        self._current_loader: str | None = None
        self._recorded = asyncio.Event()
        self._pump: asyncio.Task[None] | None = None
        self._checks: set[asyncio.Task[None]] = set()
        self._websocket_checks: set[asyncio.Task[None]] = set()
        # Sessions of the tab's cross-site frames and workers, whose traffic counts too.
        self._children: set[str] = set()
        self.ended = False
        self.closed = False
        self._acting = 0
        # Why the page was cancelled during the running action, if it was.
        self._cancelled: str | None = None
        # Requests Chrome holds for a verdict not yet given, with their sessions.
        self._paused: dict[str, str] = {}

    async def start(self) -> None:
        """Start listening to the tab's network and keeping its file pickers closed."""
        self._pump = asyncio.create_task(self._pump_events())
        await self._command("Page.enable")
        frame = (await self._command("Page.getFrameTree")).get("frameTree", {}).get("frame", {})
        self._main_frame_id = frame.get("id")
        self._current_loader = frame.get("loaderId")
        await self._command("Page.setInterceptFileChooserDialog", {"enabled": True})
        await self._command("Network.enable")
        # Fetched afresh, so each response says where Chrome connected for it.
        await self._command("Network.setCacheDisabled", {"cacheDisabled": True})
        await self._command("Network.setBypassServiceWorker", {"bypass": True})
        # Every request the tab makes waits for the policy, for as long as it's watched.
        await self._command("Fetch.enable", _FETCH_PATTERNS)
        await self._command("Target.setAutoAttach", _AUTO_ATTACH)

    async def _attach_child(self, child_session_id: str) -> None:
        """Hold a frame's or worker's requests to the policy too, then let it run.

        It runs only once that is in place: if the guard can't be installed, it stays
        paused (Chrome attached it so) and the page showing it is refused to the agent.
        """
        self._children.add(child_session_id)
        loader_id = self._current_loader
        try:
            for method, params in (
                ("Fetch.enable", _FETCH_PATTERNS),
                ("Network.enable", None),
                ("Target.setAutoAttach", _AUTO_ATTACH),
            ):
                await self._cdp.command(method, params, session_id=child_session_id)
        except (CdpCommandError, TimeoutError) as exc:
            _logger.warning("Host Chrome couldn't guard a frame or worker: %s", exc)
            self._taint(loader_id, "", _UNGUARDED_ERROR, acting=self._acting > 0)
            return
        except ConnectionError:
            return
        with contextlib.suppress(CdpCommandError, ConnectionError, TimeoutError):
            await self._cdp.command("Runtime.runIfWaitingForDebugger", session_id=child_session_id)

    async def close(self, *, blank: bool = True) -> None:
        """
        Stop watching and let the tab go, ending first what the guard still holds.

        :param blank: Send the tab to ``about:blank`` first, so the page an agent used
            doesn't keep running without the guard; ``False`` only for a watch that
            never started guarding.
        """
        self._end()
        for task in (*self._checks, *self._websocket_checks):
            if task is not asyncio.current_task():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        # Chrome lets held requests go once nothing intercepts them, so each is refused
        # first, on its own, then the page is ended; neither can stall the other.
        for request_id, session_id in list(self._paused.items()):
            with contextlib.suppress(*_RELEASE_ERRORS):
                async with asyncio.timeout(_RELEASE_TIMEOUT_S):
                    await self._cdp.command(
                        "Fetch.failRequest",
                        {"requestId": request_id, "errorReason": "BlockedByClient"},
                        session_id=session_id,
                    )
        if blank:
            # Not blank_page(): the watch is ending, so no one is shown the page again.
            # A page's beforeunload can hold this; it is bounded and the guard still goes.
            with contextlib.suppress(*_RELEASE_ERRORS):
                async with asyncio.timeout(_RELEASE_TIMEOUT_S):
                    await self._command("Page.navigate", {"url": "about:blank"})
        if self._pump is not None and self._pump is not asyncio.current_task():
            self._pump.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._pump
        await self._cdp.close()
        self.closed = True

    async def navigation_error(self, url: str) -> str | None:
        """Why the agent may not open *url*: the policy, and Chrome's own DevTools port."""
        if self._devtools_port is not None and loopback_port(url) == self._devtools_port:
            return "navigation blocked: that's the address of the host Chrome's DevTools"
        return await check_agent_navigation(url, allow_localhost=True)

    async def _verdict(self, url: str) -> str | None:
        parts = urlsplit(url)
        key = f"{parts.scheme}://{parts.hostname or ''}:{parts.port or ''}"
        now = time.monotonic()
        cached = self._verdicts.get(key)
        if cached is not None and now - cached[0] < _VERDICT_TTL_S:
            return cached[1]
        # Requests to an origin checked right now share that one check.
        pending = self._pending_verdicts.get(key)
        if pending is None:
            pending = self._pending_verdicts[key] = asyncio.ensure_future(
                self.navigation_error(url)
            )
            pending.add_done_callback(lambda _done: self._pending_verdicts.pop(key, None))
        verdict = await asyncio.shield(pending)
        self._verdicts[key] = (now, verdict)
        if len(self._verdicts) > _MAX_VERDICTS:
            self._verdicts.pop(next(iter(self._verdicts)))
        return verdict

    async def _vet_request(self, params: Mapping[str, Any], session_id: str) -> None:
        """Let a request go on only once the policy allows its address, as the desktop does."""
        request_id = str(params.get("requestId"))
        url = str(params.get("request", {}).get("url", ""))
        self._paused[request_id] = session_id
        main_document = params.get("resourceType") == "Document" and params.get("frameId") in {
            None,
            self._main_frame_id,
        }
        try:
            error = await self._verdict(url) if url.startswith(("http://", "https://")) else None
        except Exception:
            _logger.warning("Host Chrome couldn't check a request; blocking it", exc_info=True)
            error = "navigation blocked: the address couldn't be checked"
        if self.ended:
            # Retired while the verdict was pending: the guard is going away.
            error = _RETIRED_REQUEST_ERROR
        try:
            if error is None:
                await self._cdp.command(
                    "Fetch.continueRequest", {"requestId": request_id}, session_id=session_id
                )
                self._paused.pop(request_id, None)
                return
            _logger.info("Host Chrome blocked a request in an agent's tab: %s", error)
            if main_document and self._acting > 0:
                self.blocked_document_error = error
            await self._cdp.command(
                "Fetch.failRequest",
                {"requestId": request_id, "errorReason": "BlockedByClient"},
                session_id=session_id,
            )
            self._paused.pop(request_id, None)
        except (
            CdpCommandError,
            ConnectionError,
            TimeoutError,
            websockets.exceptions.ConnectionClosed,
        ) as exc:
            _logger.debug("Host Chrome request %s was not answered: %s", request_id, exc)

    @contextlib.contextmanager
    def agent_acting(self) -> Iterator[None]:
        """Mark an agent action as running in the tab: violations cancel the page."""
        self._acting += 1
        self._cancelled = None
        self.blocked_document_error = None
        try:
            yield
        finally:
            self._acting -= 1

    def retire(self) -> None:
        """Stop approving anything, while the connection still guards the tab."""
        self._end()

    @property
    def in_use(self) -> bool:
        """Whether an agent action is running in the tab."""
        return self._acting > 0

    def cancellation(self) -> str | None:
        """Why the page was cancelled during the running action, or ``None``."""
        return self._cancelled

    async def document_error(self, loader_id: str | None, url: str) -> str | None:
        """
        Why the agent may not see the tab's document, or ``None`` when it may.

        :param loader_id: The document's loader, from ``Page.getFrameTree``.
        :param url: The document's URL.
        """
        if self.ended:
            # Nothing is watching any more: earlier approvals no longer hold.
            return _ENDED_ERROR
        if self.is_foreign_blank(loader_id, url):
            return _FOREIGN_BLANK_ERROR
        if url in _BLANK_URLS:
            # Its own origin, so nothing else wrote into it.
            return None
        if self._websocket_checks:
            # A verdict pending on a WebSocket the page opened: wait briefly, else refuse.
            await asyncio.wait(set(self._websocket_checks), timeout=_RECORD_WAIT_S)
            if self._websocket_checks:
                return _CHECKING_ERROR
        document = await self._wait_for(loader_id)
        if self.ended:
            return _ENDED_ERROR
        if document is not None and document.error is not None:
            return document.error
        if document is not None and document.connected:
            return None
        # Judging its URL now would trust today's DNS for bytes fetched earlier.
        return _UNSEEN_ERROR

    async def _wait_for(self, loader_id: str | None) -> _Document | None:
        if loader_id is None:
            return None
        await self._wait_until(lambda: loader_id in self._documents)
        return self._documents.get(loader_id)

    async def _wait_until(self, heard: Callable[[], bool]) -> bool:
        """Wait briefly for the watch to hear what *heard* looks for; whether it did."""
        deadline = asyncio.get_running_loop().time() + _RECORD_WAIT_S
        while not heard():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0 or self.ended:
                return False
            self._recorded.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._recorded.wait(), timeout=remaining)
        return True

    async def _command(
        self, method: str, params: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        return await self._cdp.command(method, params, session_id=self._session_id)

    def _end(self) -> None:
        if not self.ended:
            self.ended = True
            self._on_end(self.target_id)

    def _document(self, loader_id: str, url: str) -> _Document:
        document = self._documents.get(loader_id)
        if document is None:
            document = self._documents[loader_id] = _Document(url)
            while len(self._documents) > _MAX_DOCUMENTS:
                self._documents.popitem(last=False)
        self._recorded.set()
        return document

    def _taint(self, loader_id: str | None, url: str, error: str, *, acting: bool) -> None:
        """Keep the agent from seeing a document that loaded something it may not."""
        if loader_id is None:
            return
        _logger.info("A host Chrome tab loaded from a non-public address: %s", error)
        document = self._document(loader_id, url)
        if document.error is None:
            document.error = error
        if acting and self._cancelled is None:
            self._cancelled = error
            self._spawn(self._cancel_page())

    async def _cancel_page(self) -> None:
        """End the page's connections by sending it to ``about:blank``."""
        with contextlib.suppress(CdpCommandError, ConnectionError, TimeoutError):
            await self.blank_page()

    def is_foreign_blank(self, loader_id: str | None, url: str) -> bool:
        """Whether the document is a blank page the watch didn't make, which pages can fill."""
        document = self._documents.get(loader_id) if loader_id is not None else None
        return url in _BLANK_URLS and (document is None or not document.blanked_by_watch)

    async def blank_page(self) -> None:
        """Send the tab to a blank page of the watch's own, waiting until the watch hears it."""
        started = await self._command("Page.navigate", {"url": "about:blank"})
        loader_id = started.get("loaderId")
        if not loader_id:
            # Not committed (a page's beforeunload, say): the tab keeps what it showed.
            return
        loader_id = str(loader_id)
        self._document(loader_id, "about:blank").blanked_by_watch = True
        # Until Chrome commits it, the tab still shows the old page, which stays refused.
        if not await self._wait_until(lambda: self._current_loader == loader_id):
            _logger.debug("Host Chrome hasn't shown the watch's blank page yet")

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._checks.add(task)
        task.add_done_callback(self._checks.discard)

    async def _pump_events(self) -> None:
        try:
            while True:
                event = await self._cdp.events.get()
                if event is None:
                    return
                method = event.get("method")
                event_session = event.get("sessionId")
                params = event.get("params", {})
                if method == "Target.detachedFromTarget":
                    detached = params.get("sessionId")
                    if detached == self._session_id:
                        return
                    # One of the tab's frames or workers went away; the tab is still here.
                    self._children.discard(str(detached))
                    continue
                if method == "Inspector.detached" and event_session == self._session_id:
                    return
                ours = event_session == self._session_id or event_session in self._children
                if method == "Target.attachedToTarget" and params.get("sessionId"):
                    if ours:
                        self._spawn(self._attach_child(str(params["sessionId"])))
                elif method == "Fetch.requestPaused" and ours:
                    self._spawn(self._vet_request(params, str(event_session)))
                elif event_session == self._session_id:
                    self._handle(str(method), params)
                elif event_session in self._children:
                    self._handle_child(str(method), params)
        finally:
            self._end()
            # The tab or Chrome went away: release the connection and pending checks too.
            for task in [*self._checks, *self._websocket_checks]:
                task.cancel()
            await self._cdp.close()
            self.closed = True

    def _handle(self, method: str, params: Mapping[str, Any]) -> None:
        if method == "Page.frameNavigated":
            frame = params.get("frame", {})
            if frame.get("id") == self._main_frame_id and frame.get("loaderId"):
                self._current_loader = frame["loaderId"]
                self._document(frame["loaderId"], str(frame.get("url", "")))
        elif method == "Network.responseReceived":
            self._judge_response(params)
        elif method == "Network.requestWillBeSent" and isinstance(
            params.get("redirectResponse"), Mapping
        ):
            # A redirect hop's connection counts too, though a public final one follows.
            self._judge_response({**params, "response": params["redirectResponse"]})
        elif method == "Network.webSocketCreated":
            url = str(params.get("url", ""))
            acting = self._acting > 0
            task = asyncio.create_task(
                self._judge_websocket(self._current_loader, url, acting=acting)
            )
            self._websocket_checks.add(task)
            task.add_done_callback(self._websocket_checks.discard)

    def _handle_child(self, method: str, params: Mapping[str, Any]) -> None:
        """A frame's or worker's traffic counts against the page showing it."""
        if method == "Network.responseReceived":
            self._judge_response({**params, "type": "Other", "frameId": None})
        elif method == "Network.requestWillBeSent" and isinstance(
            params.get("redirectResponse"), Mapping
        ):
            hop = params["redirectResponse"]
            self._judge_response({**params, "response": hop, "type": "Other", "frameId": None})
        elif method == "Network.webSocketCreated":
            self._handle(method, params)

    def _judge_response(self, params: Mapping[str, Any]) -> None:
        response = params.get("response", {})
        url = str(response.get("url", ""))
        if not url.startswith(("http://", "https://")):
            return
        ip = response.get("remoteIPAddress") or None
        main_document = (
            params.get("type") == "Document" and params.get("frameId") == self._main_frame_id
        )
        loader_id = params.get("loaderId") if main_document else self._current_loader
        if main_document and loader_id:
            document = self._document(str(loader_id), url)
            document.url = url
            document.connected = document.connected or ip is not None
        error = response_error(response)
        if error is not None:
            loader = str(loader_id) if loader_id else None
            self._taint(loader, url, error, acting=self._acting > 0)

    async def websocket_error(self, url: str) -> str | None:
        """Why the agent may not see a page that opened a WebSocket to *url*, or ``None``."""
        http_url = "http" + url[2:] if url.startswith("ws") else url
        error = await self.navigation_error(http_url)
        return None if error is None else f"the page opened a WebSocket the agent may not: {error}"

    async def _judge_websocket(self, loader_id: str | None, url: str, *, acting: bool) -> None:
        """WebSockets aren't interceptable, so one to a non-public host hides its page."""
        error = await self.websocket_error(url)
        if error is not None:
            self._taint(loader_id, url, error, acting=acting)


def response_error(response: Mapping[str, Any]) -> str | None:
    """
    Why the agent may not see what came in *response*, judged by where Chrome
    connected for it; without a connection (a cache, a service worker) by its URL.
    ``None`` for a response that isn't HTTP(S).
    """
    url = str(response.get("url", ""))
    if not url.startswith(("http://", "https://")):
        return None
    ip = response.get("remoteIPAddress") or None
    if ip is None:
        return agent_navigation_error(url, allow_localhost=True)
    return agent_connection_error(url, str(ip), allow_localhost=True)


_watches: dict[str, TabWatch] = {}
# One per event loop: starting and stopping watches never interleave, so a watch
# created while they're all being closed can't slip in unclosed.
_lifecycle_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


# Bumped by each shutdown: an action admitted before it starts no watch after it.
_generation = 0


class WatchesStopped(Exception):
    """The watches were stopped after the action was admitted (host Chrome turned off)."""


def watch_generation() -> int:
    """The current watch generation, taken when an action is admitted."""
    return _generation


def _lifecycle_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _lifecycle_locks.get(loop)
    if lock is None:
        lock = _lifecycle_locks[loop] = asyncio.Lock()
    return lock


async def ensure_tab_watch(
    target_id: str,
    websocket_url: str,
    *,
    connect: Callable[[str], Awaitable[CdpConnection]],
    on_end: Callable[[str], None],
    admitted: int,
    devtools_port: int | None = None,
) -> TabWatch:
    """
    The watch on *target_id*, started if it isn't running.

    :param target_id: The tab.
    :param websocket_url: Chrome's browser-level DevTools WebSocket.
    :param connect: Opens a DevTools connection.
    :param on_end: Called with the tab's id once its watch ends (the tab closed).
    :param admitted: :func:`watch_generation` when the action was admitted.
    :raises WatchesStopped: When the watches were stopped since then.
    """
    async with _lifecycle_lock():
        if admitted != _generation:
            raise WatchesStopped
        watch = _watches.get(target_id)
        if watch is not None and not watch.ended:
            # Most recently used last, so the cap lets the least recently used go.
            _watches[target_id] = _watches.pop(target_id)
            return watch
        await _evict_idle(keep=_MAX_WATCHES - 1)

        def ended(ended_target: str) -> None:
            if _watches.get(ended_target) is created:
                del _watches[ended_target]
            on_end(ended_target)

        created: TabWatch | None = None
        cdp = await connect(websocket_url)
        try:
            session_id = await attach_to_tab(cdp, target_id)
            if session_id is None:
                raise CdpCommandError("Chrome refused to let the agent watch this tab")
            created = TabWatch(cdp, session_id, target_id, ended, devtools_port)
            await created.start()
        except BaseException:
            if created is not None:
                await created.close(blank=False)
            else:
                await cdp.close()
            raise
        _watches[target_id] = created
        return created


async def _evict_idle(*, keep: int) -> None:
    """Past *keep* watches, let the least recently used idle ones go; busy ones stay."""
    idle = [watch for watch in _watches.values() if not watch.in_use]
    while len(_watches) > keep and idle:
        oldest = idle.pop(0)
        _watches.pop(oldest.target_id, None)
        await oldest.close()


async def trim_tab_watches() -> None:
    """After an action: busy watches may have held the registry past its cap."""
    if len(_watches) <= _MAX_WATCHES:
        return
    async with _lifecycle_lock():
        await _evict_idle(keep=_MAX_WATCHES)


def has_tab_watches() -> bool:
    """Whether any tab is watched, without doing any I/O."""
    return bool(_watches)


async def close_tab_watches() -> None:
    """Stop every watch, e.g. when the runner stops or host Chrome turns off."""
    global _generation
    async with _lifecycle_lock():
        _generation += 1
        closing = list(_watches.values())
        _watches.clear()
        # Retire first: an action in one stops sending anything but releases, and the
        # guard stays until it has stopped (or the wait runs out), then goes.
        for watch in closing:
            watch.retire()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _RETIRE_WAIT_S
        while any(watch.in_use for watch in closing) and loop.time() < deadline:
            await asyncio.sleep(_RETIRE_POLL_S)
        for watch in closing:
            await watch.close()

"""UI journey: an approval whose replies are all lost shows as approved, not as "Retry".

When a connection drops after the server took a POST but before its reply reaches the
browser, Chromium re-sends the request on its own, and the app sees a network error
once it gives up. For an approval that means the server applied the verdict and the
agent went ahead, yet the card offered "Not sent" and Retry. Here a TCP proxy in front
of the server forwards every resolve request and drops the connection when its reply
starts, so the verdict lands and no reply ever reaches the page.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Page, expect

_TIMEOUT_MS = 30_000
_RESOLVE_REQUEST = re.compile(rb"POST /v1/sessions/[^/ ]+/elicitations/[^/ ]+/resolve HTTP/")
# How long the card is watched after the page gave up on the approval.
_SETTLE_S = 10.0


class _LosesResolveReplies:
    """A TCP proxy to the server that loses the reply to every elicitation resolve.

    Bytes pass through untouched otherwise, so the page's stream and reads keep their
    kept-alive connections as they would with the server. Each
    ``POST /v1/sessions/{id}/elicitations/{eid}/resolve`` still reaches the server; its
    connection is closed when the reply starts, before any of it reaches the browser.
    """

    def __init__(self, upstream: str) -> None:
        port = httpx.URL(upstream).port
        assert port is not None
        self._upstream_port = port
        self.resolve_requests = 0
        self.lost_replies = 0
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._server = asyncio.run_coroutine_threadsafe(
            asyncio.start_server(self._relay, "127.0.0.1", 0), self._loop
        ).result(timeout=10)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    def close(self) -> None:
        asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop).result(timeout=10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)
        self._loop.close()

    async def _shutdown(self) -> None:
        """Stop listening and end the connections the browser still holds open."""
        self._server.close()
        relays = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        for task in relays:
            task.cancel()
        await asyncio.gather(*relays, return_exceptions=True)

    async def _relay(
        self, client_in: asyncio.StreamReader, client_out: asyncio.StreamWriter
    ) -> None:
        server_in, server_out = await asyncio.open_connection("127.0.0.1", self._upstream_port)
        losing = False

        async def to_server() -> None:
            nonlocal losing
            try:
                while data := await client_in.read(65536):
                    if _RESOLVE_REQUEST.match(data):
                        self.resolve_requests += 1
                        losing = True
                    server_out.write(data)
                    await server_out.drain()
            except OSError:
                pass
            finally:
                server_out.close()

        async def to_client() -> None:
            try:
                while data := await server_in.read(65536):
                    if losing:
                        self.lost_replies += 1
                        client_out.transport.abort()
                        return
                    client_out.write(data)
                    await client_out.drain()
            except OSError:
                pass
            finally:
                client_out.close()

        await asyncio.gather(to_server(), to_client())


@pytest.fixture
def lossy_proxy(seeded_session: tuple[str, str]) -> Iterator[_LosesResolveReplies]:
    proxy = _LosesResolveReplies(seeded_session[0])
    try:
        yield proxy
    finally:
        proxy.close()


def _pending_elicitations(base_url: str, session_id: str) -> list[dict]:
    """The prompts the session's agent is blocked on, from the server's snapshot."""
    resp = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    resp.raise_for_status()
    return resp.json().get("pending_elicitations") or []


def test_approval_whose_replies_are_lost_shows_as_approved(
    page: Page, seeded_session: tuple[str, str], lossy_proxy: _LosesResolveReplies
) -> None:
    """The server took the approval but no reply came back: the card reads Approved."""
    base_url, session_id = seeded_session
    # The page loads through the proxy, so the approval goes out on a kept-alive connection.
    page.goto(f"{lossy_proxy.url}/c/{session_id}")
    expect(page.get_by_label("Message the agent")).to_be_visible(timeout=_TIMEOUT_MS)

    # The agent asks to run a gated command; the hook call stays open until answered.
    hook: dict = {}

    def ask() -> None:
        try:
            hook["response"] = httpx.post(
                f"{base_url}/v1/sessions/{session_id}/hooks/permission-request",
                json={"tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/old-build"}},
                timeout=120.0,
            )
        except Exception as exc:  # reported below
            hook["error"] = exc

    asking = threading.Thread(target=ask, daemon=True)
    asking.start()
    card = page.get_by_test_id("approval-card").first
    expect(card).to_have_attribute("data-state", "pending", timeout=_TIMEOUT_MS)

    failures: list[str] = []
    try:
        with page.expect_event(
            "requestfailed",
            lambda r: r.method == "POST" and r.url.endswith("/resolve"),
            timeout=_TIMEOUT_MS,
        ):
            card.get_by_role("button", name="Approve", exact=True).click()

        # The page gave up on the approval; watch what the card offers from here.
        retry_offered = False
        deadline = time.monotonic() + _SETTLE_S
        while time.monotonic() < deadline:
            if page.get_by_test_id("approval-send-failure").count():
                retry_offered = True
                break
            page.wait_for_timeout(250)
        if retry_offered:
            failures.append("the card didn't offer Retry for an approval the server took")
        state, text = card.get_attribute("data-state"), card.inner_text()
        if state != "responded" or "Approved" not in text.splitlines():
            failures.append(f"the card reads Approved: state {state!r}, text {text!r}")

        # The approval reached the agent though every reply to it was lost.
        asking.join(timeout=30)
        if asking.is_alive():
            failures.append("the agent got the approval: it is still blocked")
        elif "error" in hook:
            failures.append(f"the agent's permission request failed: {hook['error']!r}")
        else:
            decision = hook["response"].json()["hookSpecificOutput"]["decision"]
            if decision.get("behavior") != "allow":
                failures.append(f"the agent was told to go ahead: got {decision!r}")
        if lossy_proxy.resolve_requests < 1 or lossy_proxy.lost_replies != (
            lossy_proxy.resolve_requests
        ):
            failures.append(
                "every approval reached the server and lost its reply: "
                f"{lossy_proxy.resolve_requests} sent, {lossy_proxy.lost_replies} lost"
            )
    finally:
        # Unblock the agent if the approval never landed, so the hook call returns.
        for event in _pending_elicitations(base_url, session_id):
            httpx.post(
                f"{base_url}/v1/sessions/{session_id}/elicitations/"
                f"{event['elicitation_id']}/resolve",
                json={"action": "decline"},
                timeout=10.0,
            )
        asking.join(timeout=30)
    assert not failures, "approval with lost replies:\n" + "\n".join(failures)

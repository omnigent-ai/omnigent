"""Tests for re-delivering sub-agent wakes lost to a server outage.

A sub-agent completion is delivered to the parent's inbox locally, then a
``[System: ... waiting in inbox]`` wake notice is POSTed to the parent's event
stream — the sole signal that makes an idle parent surface the result. When
the server is unreachable at completion time (redeploy, tunnel blip) the wake
POST exhausts its bounded retries and, before this fix, nothing ever
re-attempted it: the result sat stranded until the user manually bumped the
parent. These tests pin the recovery paths: the tunnel-reconnect catch-up scan
re-attempts stranded wakes, and a drained inbox clears the stranded record.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from omnigent.runner import create_runner_app, subagent_work
from omnigent.runner.app import _STRANDED_WAKE_RETRY_DELAYS_S
from tests.runner.conftest import _FakeProcessManager, _runner_client, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient


class _OutageServerClient(NullServerClient):
    """Fails wake POSTs to a parent's ``/events`` while ``down``; 200 after.

    Every other runner→server call gets :class:`NullServerClient`'s benign
    stub 200. POSTs to the watched parent's ``/events`` path return a real
    ``httpx.Response`` so ``raise_for_status`` behaves like production: 503
    while the outage lasts, 200 once ``down`` is cleared.
    """

    def __init__(self, parent_id: str) -> None:
        """
        :param parent_id: Parent session whose ``/events`` POSTs to intercept,
            e.g. ``"22b91e208e5501fb8d2b502837391f04"``.
        """
        self._parent_events_path = f"/v1/sessions/{parent_id}/events"
        self.down = True
        self.failed_posts: list[dict[str, Any]] = []
        self.delivered_posts: list[dict[str, Any]] = []
        self.delivered_seen = asyncio.Event()
        self.failure_seen = asyncio.Event()

    async def post(self, url: str, **kwargs: Any) -> Any:
        """Return 503 (down) or 200 (up) for the parent wake path.

        :param url: Request URL, e.g. ``"/v1/sessions/<parent>/events"``.
        :param kwargs: Request kwargs; the wake notice body is in ``json``.
        :returns: Real ``httpx.Response`` for the wake path, stub otherwise.
        """
        if url != self._parent_events_path:
            return await super().post(url, **kwargs)
        body = kwargs.get("json")
        request = httpx.Request("POST", f"http://runner.test{url}")
        if self.down:
            if isinstance(body, dict):
                self.failed_posts.append(body)
            self.failure_seen.set()
            return httpx.Response(503, request=request, json={"error": "RUNNER_UNAVAILABLE"})
        if isinstance(body, dict):
            self.delivered_posts.append(body)
        self.delivered_seen.set()
        return httpx.Response(200, request=request, json={})


async def _strand_a_completion(
    client: Any,
    server_client: _OutageServerClient,
    parent_id: str,
    child_id: str,
) -> None:
    """Complete *child_id* into a dead server so its wake POST is stranded.

    :param client: HTTP test client bound to the runner app.
    :param server_client: The outage-simulating server client (must be down).
    :param parent_id: Parent session id being watched.
    :param child_id: Child session id to report terminal.
    """
    resp = await client.post(
        f"/v1/sessions/{child_id}/events",
        json={
            "type": "external_session_status",
            "data": {"status": "idle", "output": "CHILD_DONE"},
        },
    )
    assert resp.status_code == 204, resp.text
    await asyncio.wait_for(server_client.failure_seen.wait(), timeout=5.0)
    # Let the wake task burn through its bounded retries and give up.
    deadline = asyncio.get_running_loop().time() + 5.0
    while len(server_client.failed_posts) < 3:
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(
                f"wake POST made only {len(server_client.failed_posts)} attempt(s) "
                f"within 5s; expected all 3 bounded retries against the dead server"
            )
        await asyncio.sleep(0.01)
    for _ in range(10):
        await asyncio.sleep(0)
    assert not server_client.delivered_posts, "no wake should be delivered while down"


@pytest.mark.asyncio
async def test_reconnect_redelivers_wake_stranded_by_server_outage(
    _no_wake_backoff: list[float],
) -> None:
    """The catch-up scan must re-POST a wake that failed during an outage.

    A child completes while the server is unreachable: the result lands in the
    parent's inbox but the wake POST exhausts its bounded retries. When the
    tunnel reconnects (server back up), the catch-up scan must re-attempt the
    wake so the idle parent learns its child finished — without this, the
    completion is stranded until the next user message.
    """

    parent_id = "5f0d5a5f7f2a4be7b6a13f6a9f1c2d3e"
    child_id = "9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _OutageServerClient(parent_id)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="researcher",
        title="wake-loss",
    )
    try:
        async with _runner_client(app) as client:
            await _strand_a_completion(client, server_client, parent_id, child_id)
            assert session_inbox.qsize() == 1, "completion must be in the parent inbox"

            # Recovery: the server is back and the tunnel reconnected.
            server_client.down = False
            await app.state.catch_up_scan()
            try:
                await asyncio.wait_for(server_client.delivered_seen.wait(), timeout=5.0)
            except TimeoutError:
                raise AssertionError(
                    "The catch-up scan never re-attempted the stranded wake: the "
                    "sub-agent completion sits in the parent inbox with no wake "
                    "notice delivered after the reconnect, so an idle parent "
                    "never learns its child finished."
                ) from None
            assert len(server_client.delivered_posts) == 1, (
                f"Expected exactly one re-delivered wake, got "
                f"{len(server_client.delivered_posts)}."
            )
            # Reconnect must reuse the failed trigger's identity, not mint a second message.
            retried = server_client.failed_posts + server_client.delivered_posts
            assert len({post["data"]["stable_id"] for post in retried}) == 1
            notice_text = str(server_client.delivered_posts[0])
            assert "waiting in inbox" in notice_text, (
                f"Re-delivered POST is not a wake notice: {notice_text!r}"
            )
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)


@pytest.mark.asyncio
async def test_reconnect_skips_stranded_wake_for_drained_inbox(
    _no_wake_backoff: list[float],
) -> None:
    """A stranded wake whose inbox has since drained must NOT be re-posted.

    If the parent drained its inbox between the failed wake and the reconnect
    (e.g. the user bumped it manually), a re-delivered wake would announce
    work that no longer exists; the catch-up scan must stay silent.
    """

    parent_id = "1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f"
    child_id = "6f5e4d3c2b1a0f9e8d7c6b5a4f3e2d1c"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _OutageServerClient(parent_id)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="researcher",
        title="wake-loss",
    )
    try:
        async with _runner_client(app) as client:
            await _strand_a_completion(client, server_client, parent_id, child_id)

            # The user bumped the parent; the inbox drained before reconnect.
            session_inbox.get_nowait()

            server_client.down = False
            await app.state.catch_up_scan()
            # Generous yields so a (wrongly) scheduled wake would land.
            for _ in range(20):
                await asyncio.sleep(0)
            assert not server_client.delivered_posts, (
                f"A wake was re-delivered for an already-drained inbox: "
                f"{server_client.delivered_posts}."
            )
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)


class _LimitRefusalServerClient(_OutageServerClient):
    """Refuses wake POSTs to a parent with the owner-limit 409 while ``down``; 200 after.

    The refusal is the one the server answers when the parent's owner is at their
    sandbox limit: a 409 whose body names ``sandbox_limit_reached``.
    """

    async def post(self, url: str, **kwargs: Any) -> Any:
        """Return the owner-limit 409 (down) or 200 (up) for the parent wake path.

        :param url: Request URL, e.g. ``"/v1/sessions/<parent>/events"``.
        :param kwargs: Request kwargs; the wake notice body is in ``json``.
        :returns: Real ``httpx.Response`` for the wake path, stub otherwise.
        """
        if url != self._parent_events_path or not self.down:
            return await super().post(url, **kwargs)
        body = kwargs.get("json")
        if isinstance(body, dict):
            self.failed_posts.append(body)
        self.failure_seen.set()
        request = httpx.Request("POST", f"http://runner.test{url}")
        return httpx.Response(
            409,
            request=request,
            json={
                "error": {
                    "code": "sandbox_limit_reached",
                    "message": "Stop or delete another sandbox first.",
                }
            },
        )


@pytest.fixture
def paced_rounds(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record every retry sleep; a paced round lets its re-drive run before the next checks.

    Per-POST backoffs record without yielding. A paced round yields a few turns, so the
    re-drive it scheduled has run its POST chain before the following round looks.

    :param monkeypatch: pytest monkeypatch fixture.
    :returns: The sleeps requested, in order.
    """
    sleeps: list[float] = []

    async def _record(seconds: float) -> None:
        sleeps.append(seconds)
        if seconds in _STRANDED_WAKE_RETRY_DELAYS_S:
            for _ in range(20):
                await asyncio.sleep(0)

    monkeypatch.setattr("omnigent.runner.subagent_work._wake_retry_sleep", _record)
    return sleeps


async def _settle(turns: int = 200) -> None:
    """Yield to the event loop enough for background wake tasks to run to a wait point.

    :param turns: Number of event-loop turns to give.
    """
    for _ in range(turns):
        await asyncio.sleep(0)


async def _wait_for_posts(server_client: _OutageServerClient, count: int) -> None:
    """Wait until *count* wake POSTs have been refused, failing the test on a timeout.

    :param server_client: The outage-simulating server client.
    :param count: Refused wake POSTs to wait for.
    :raises AssertionError: If *count* refusals do not arrive within 5 s.
    """
    deadline = asyncio.get_running_loop().time() + 5.0
    while len(server_client.failed_posts) < count:
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(
                f"expected {count} refused wake POST(s), got {len(server_client.failed_posts)}"
            )
        await asyncio.sleep(0.01)


async def _strand_a_limit_refused_completion(
    client: Any,
    server_client: _OutageServerClient,
    parent_id: str,
    child_id: str,
) -> None:
    """Complete *child_id* while the parent's owner is at their sandbox limit.

    The refusal is categorical, so the wake is attempted once and not retried.

    :param client: HTTP test client bound to the runner app.
    :param server_client: The limit-refusing server client (must be down).
    :param parent_id: Parent session id being watched.
    :param child_id: Child session id to report terminal.
    """
    resp = await client.post(
        f"/v1/sessions/{child_id}/events",
        json={
            "type": "external_session_status",
            "data": {"status": "idle", "output": "CHILD_DONE"},
        },
    )
    assert resp.status_code == 204, resp.text
    await _wait_for_posts(server_client, 1)
    await _settle()
    assert len(server_client.failed_posts) == 1, "a limit refusal must not be retried"
    assert not server_client.delivered_posts


def _new_limit_test_app(parent_id: str) -> tuple[Any, _LimitRefusalServerClient, asyncio.Queue]:
    """Build the runner app wired to a limit-refusing server and the parent's inbox.

    :param parent_id: Parent session id, e.g. ``"22b91e208e5501fb8d2b502837391f04"``.
    :returns: The app, its server client, and the parent's inbox queue.
    """
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _LimitRefusalServerClient(parent_id)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )
    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    return app, server_client, session_inbox


@pytest.mark.asyncio
async def test_reconnect_makes_one_attempt_for_a_limit_refused_parent(
    paced_rounds: list[float],
) -> None:
    """A parent refused for its owner's sandbox limit gets one re-attempt per reconnect.

    No paced round re-POSTs it: the owner has to free a sandbox before any timed
    retry can succeed, so the reconnect attempt is the only wake sent.
    """

    parent_id = "7e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b"
    child_id = "0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e"
    app, server_client, _inbox = _new_limit_test_app(parent_id)
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="researcher",
        title="limit-refusal",
    )
    try:
        async with _runner_client(app) as client:
            await _strand_a_limit_refused_completion(client, server_client, parent_id, child_id)

            await app.state.catch_up_scan()
            await _wait_for_posts(server_client, 2)
            await _settle()

            assert len(server_client.failed_posts) == 2, (
                f"Expected exactly the reconnect attempt after the first refusal, got "
                f"{len(server_client.failed_posts)} refused wake POSTs."
            )
            assert not server_client.delivered_posts
            # The paced rounds did run, and each skipped the limit-refused parent.
            assert [d for d in paced_rounds if d in _STRANDED_WAKE_RETRY_DELAYS_S] == list(
                _STRANDED_WAKE_RETRY_DELAYS_S
            ), paced_rounds
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)


@pytest.mark.asyncio
async def test_reconnect_keeps_the_paced_schedule_for_a_503_stranded_wake(
    paced_rounds: list[float],
) -> None:
    """A stranded wake refused with a 503 keeps the 2/5/10/30 s re-drive rounds."""

    sleeps = paced_rounds
    parent_id = "3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f80"
    child_id = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _OutageServerClient(parent_id)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )
    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="researcher",
        title="outage-schedule",
    )
    try:
        async with _runner_client(app) as client:
            await _strand_a_completion(client, server_client, parent_id, child_id)
            # Each paced round re-drives the parent: three POSTs, as at completion.
            await app.state.catch_up_scan()
            await _wait_for_posts(server_client, 3 + 3 * len(_STRANDED_WAKE_RETRY_DELAYS_S))
            await _settle()

            paced = [d for d in sleeps if d in _STRANDED_WAKE_RETRY_DELAYS_S]
            assert paced == list(_STRANDED_WAKE_RETRY_DELAYS_S), paced
            assert len(server_client.failed_posts) == 3 + 3 * len(_STRANDED_WAKE_RETRY_DELAYS_S)
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)


@pytest.mark.asyncio
async def test_limit_refused_parent_gets_its_result_once_after_the_limit_frees(
    paced_rounds: list[float],
) -> None:
    """Once the owner frees a sandbox, the next reconnect re-drive delivers the result once."""

    parent_id = "9c8b7a6f5e4d3c2b1a0f9e8d7c6b5a40"
    child_id = "1f2e3d4c5b6a79880f1e2d3c4b5a6978"
    app, server_client, _inbox = _new_limit_test_app(parent_id)
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="researcher",
        title="limit-freed",
    )
    try:
        async with _runner_client(app) as client:
            await _strand_a_limit_refused_completion(client, server_client, parent_id, child_id)

            server_client.down = False  # the owner stopped or deleted a sandbox
            await app.state.catch_up_scan()
            try:
                await asyncio.wait_for(server_client.delivered_seen.wait(), timeout=5.0)
            except TimeoutError:
                raise AssertionError(
                    "The limit-refused wake was not re-delivered after the limit freed."
                ) from None
            await _settle()

            assert len(server_client.delivered_posts) == 1, (
                f"Expected the result delivered once, got {len(server_client.delivered_posts)}."
            )
            retried = server_client.failed_posts + server_client.delivered_posts
            assert len({post["data"]["stable_id"] for post in retried}) == 1
            assert "waiting in inbox" in str(server_client.delivered_posts[0])
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

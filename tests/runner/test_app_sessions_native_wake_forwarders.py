"""Tests for wake-post retries and native transcript forwarder lifecycle."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.codex_native import bridge as codex_native_bridge
from omnigent.runner import app as runner_app_mod
from omnigent.runner import subagent_work
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.util import http_retry
from tests.runner.helpers import NullServerClient


@dataclass
class _WakePost:
    """
    A single recorded POST made by ``_QueuedResponseServerClient``.

    :param url: The path the wake notice was POSTed to, e.g.
        ``"/v1/sessions/0349c7f62dcaa06b868e9c088c39f062/events"``.
    :param notice: The injected notice text pulled out of the request body.
    :param created_by: Optional attribution actor sent with the wake notice.
    :param stable_id: The trigger identity sent with the wake notice.
    """

    url: str
    notice: str
    created_by: str | None = None
    stable_id: str | None = None


class _QueuedResponseServerClient:
    """
    Omnigent HTTP client stub that returns a fixed queue of real responses.

    A real stub (NOT ``MagicMock``) so that an unexpected attribute access or
    an extra POST beyond the queue fails the test loudly instead of silently
    returning a truthy mock. Each ``post`` pops the next pre-built
    :class:`httpx.Response` (so ``raise_for_status`` runs its real logic —
    a 503 raises, a 200 does not) and records the call for assertions.

    :param responses: Responses to return in order, one per ``post`` call,
        e.g. ``[httpx.Response(503, ...), httpx.Response(200, ...)]``.
    """

    def __init__(self, responses: list[httpx.Response]) -> None:
        """
        Store the response queue and an empty call log.

        :param responses: Responses to return in order, one per POST.
        :returns: None.
        """
        self._responses = list(responses)
        self.calls: list[_WakePost] = []

    async def post(self, url: str, *, json: dict[str, Any], timeout: float) -> httpx.Response:
        """
        Record the POST and return the next queued response.

        :param url: Target path, e.g. ``"/v1/sessions/b460374fc8e697b296708f52dc9d8179/events"``.
        :param json: Wake-notice request body in the ingest message shape.
        :param timeout: Per-request timeout (recorded only, not enforced).
        :returns: The next pre-built response from the queue.
        :raises AssertionError: If more POSTs are made than responses queued.
        """
        notice = json["data"]["content"][0]["text"]
        created_by = json.get("created_by")
        self.calls.append(
            _WakePost(
                url=url,
                notice=notice,
                created_by=created_by if isinstance(created_by, str) else None,
                stable_id=json["data"].get("stable_id"),
            )
        )
        assert self._responses, (
            f"Wake POST made {len(self.calls)} call(s) but only "
            f"{len(self.calls) - 1} response(s) were queued — the retry "
            f"loop exceeded its bound."
        )
        return self._responses.pop(0)


def _wake_response(status_code: int, parent_id: str) -> httpx.Response:
    """
    Build a real ``httpx.Response`` for a wake POST to ``parent_id``.

    A request is attached so ``raise_for_status`` can construct a proper
    ``HTTPStatusError`` on non-2xx, matching what httpx does in production.

    :param status_code: HTTP status to simulate, e.g. ``503``.
    :param parent_id: Parent session id used to build the request URL.
    :returns: A response carrying a representative JSON body.
    """
    request = httpx.Request("POST", f"http://test/v1/sessions/{parent_id}/events")
    body = (
        {"error": {"code": "RUNNER_UNAVAILABLE", "message": "runner reconnecting"}}
        if status_code >= 400
        else {"id": "evt_1", "object": "session.event"}
    )
    return httpx.Response(status_code, request=request, json=body)


async def test_wake_post_retries_transient_503_then_succeeds(
    _no_wake_backoff: list[float],
) -> None:
    """
    A transient 503 wake response is retried and the next 200 succeeds.

    Guards the core bug: Omnigent returns a genuine 503 ``RUNNER_UNAVAILABLE``
    *response* (not a transport exception) while the parent's runner tunnel
    reconnects. The wake POST must treat that as a failure and retry, not
    accept it as delivered.
    """
    parent_id = "dd17997e050fc080efac96bc9ec22b55"
    client = _QueuedResponseServerClient(
        [_wake_response(503, parent_id), _wake_response(200, parent_id)]
    )

    delivered = await subagent_work._deliver_subagent_wake_post(
        client,  # type: ignore[arg-type]
        parent_id,
        "[System: worker completed]",
    )

    # Returns True only because the retry re-POSTed after the 503 and got a
    # 200. If the status check were missing, the first 503 would be treated
    # as success and there would be exactly one call with delivered already
    # True — so both the count and the value below pin the fix.
    assert delivered is True
    # Exactly two POSTs: the 503 attempt + the 200 retry. One call would mean
    # the 503 was silently accepted; three would mean it retried past success.
    assert len(client.calls) == 2, (
        f"Expected 2 wake POSTs (503 then 200 retry), got {len(client.calls)}."
    )
    # Both POSTs targeted the parent's events endpoint with the same notice.
    assert client.calls[0].url == f"/v1/sessions/{parent_id}/events"
    assert client.calls[1].notice == "[System: worker completed]"
    # Exactly one backoff slept (between the two attempts) — proves the retry
    # path ran rather than the call being retried zero or two+ times.
    assert len(_no_wake_backoff) == 1, (
        f"Expected one backoff before the single retry, got {_no_wake_backoff}."
    )


def _rate_limited_wake(parent_id: str) -> httpx.Response:
    """A wake POST's 429 with ``Retry-After: 2``, as a rate limiter sends it."""
    request = httpx.Request("POST", f"http://test/v1/sessions/{parent_id}/events")
    return httpx.Response(
        429,
        request=request,
        headers={"Retry-After": "2"},
        json={"error": {"code": "rate_limited"}},
    )


@pytest.fixture
def _rate_limit_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Run the shared rate-limit wait on a fake clock with the lowest jitter; return its sleeps."""
    now = [0.0]
    sleeps: list[float] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    monkeypatch.setattr(http_retry.random, "random", lambda: 0.0)
    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    monkeypatch.setattr(http_retry, "_sleep", _sleep)
    return sleeps


async def test_wake_post_waits_out_a_rate_limit_with_the_same_stable_id(
    _no_wake_backoff: list[float],
    _rate_limit_clock: list[float],
) -> None:
    """A 429 on the wake is sent again after Retry-After, as the same trigger, until it lands."""
    parent_id = "9b1f2c64d0e84a5cb7c1e3f5a6d8b2c4"
    client = _QueuedResponseServerClient(
        [
            _rate_limited_wake(parent_id),
            _rate_limited_wake(parent_id),
            _wake_response(200, parent_id),
        ]
    )

    delivered = await subagent_work._deliver_subagent_wake_post(
        client,  # type: ignore[arg-type]
        parent_id,
        "[System: worker completed]",
        stable_id="trigger-1",
    )

    assert delivered is True
    assert [call.stable_id for call in client.calls] == ["trigger-1"] * 3
    # Each re-send waited the 2 s hint; the 3-attempt 5xx retry wasn't spent on it.
    assert _rate_limit_clock == [2.0, 2.0]
    assert _no_wake_backoff == []


async def test_wake_post_rate_limited_past_its_budget_fails_without_more_retries(
    _no_wake_backoff: list[float],
    _rate_limit_clock: list[float],
) -> None:
    """A limit that outlasts the wake's budget fails once, rather than starting the wait over."""
    parent_id = "4e7d9a0b1c2f43e5a6b7c8d9e0f1a2b3"
    client = _QueuedResponseServerClient([_rate_limited_wake(parent_id) for _ in range(12)])

    delivered = await subagent_work._deliver_subagent_wake_post(
        client,  # type: ignore[arg-type]
        parent_id,
        "[System: worker completed]",
    )

    assert delivered is False
    assert sum(_rate_limit_clock) == pytest.approx(subagent_work._WAKE_POST_RATE_LIMIT_BUDGET_S)
    assert len(client.calls) == len(_rate_limit_clock) + 1
    assert len({call.stable_id for call in client.calls}) == 1
    assert _no_wake_backoff == []


async def test_wake_post_carries_dispatch_actor() -> None:
    """A wake notice preserves the collaborator that dispatched the child."""
    parent_id = "5a81ef19fce549929c8f9925c2ee034f"
    client = _QueuedResponseServerClient([_wake_response(200, parent_id)])

    delivered = await subagent_work._deliver_subagent_wake_post(
        client,  # type: ignore[arg-type]
        parent_id,
        "[System: worker completed]",
        created_by="bob@example.com",
    )

    assert delivered is True
    assert len(client.calls) == 1
    assert client.calls[0].created_by == "bob@example.com"


async def test_wake_post_retries_without_actor_when_attribution_is_rejected() -> None:
    """A stale collaborator grant cannot permanently drop a parent wake."""
    parent_id = "32561551610d43b39dc4e394b78ea89d"
    client = _QueuedResponseServerClient(
        [_wake_response(403, parent_id), _wake_response(200, parent_id)]
    )

    delivered = await subagent_work._deliver_subagent_wake_post(
        client,  # type: ignore[arg-type]
        parent_id,
        "[System: worker completed]",
        created_by="bob@example.com",
    )

    assert delivered is True
    assert len(client.calls) == 2
    assert client.calls[0].created_by == "bob@example.com"
    assert client.calls[1].created_by is None


async def test_wake_post_persistent_503_returns_failure(
    _no_wake_backoff: list[float],
) -> None:
    """
    A 503 on every attempt exhausts the retry budget and reports failure.

    This is the regression guard for the silent-strand bug: a 503 must be
    surfaced as a delivery failure (so the caller releases the debounce flag
    and logs), never swallowed as a success.
    """
    parent_id = "a25887ef53cb74bba721c20edf204d10"
    client = _QueuedResponseServerClient(
        [_wake_response(503, parent_id) for _ in range(subagent_work._WAKE_POST_MAX_ATTEMPTS)]
    )

    delivered = await subagent_work._deliver_subagent_wake_post(
        client,  # type: ignore[arg-type]
        parent_id,
        "[System: worker completed]",
    )

    # False = the non-2xx response was treated as a failure. Before the fix
    # this returned (implicitly) success and the wake was considered delivered.
    assert delivered is False
    # Attempted exactly the bounded budget — not once (no retry) and not
    # unbounded. The stub would have asserted on a call past the queue.
    assert len(client.calls) == subagent_work._WAKE_POST_MAX_ATTEMPTS, (
        f"Expected {subagent_work._WAKE_POST_MAX_ATTEMPTS} attempts on persistent 503, "
        f"got {len(client.calls)}."
    )
    # One backoff fewer than attempts: we don't sleep after the final attempt.
    assert len(_no_wake_backoff) == subagent_work._WAKE_POST_MAX_ATTEMPTS - 1, (
        f"Expected {subagent_work._WAKE_POST_MAX_ATTEMPTS - 1} backoffs between "
        f"{subagent_work._WAKE_POST_MAX_ATTEMPTS} attempts, got {_no_wake_backoff}."
    )


async def test_wake_post_permanent_4xx_not_retried(
    _no_wake_backoff: list[float],
) -> None:
    """
    A permanent 4xx wake rejection fails immediately without retrying.

    A 400 is a client-side rejection that retrying cannot fix, so the loop
    must give up after one attempt rather than burn the whole budget.
    """
    parent_id = "43cc3eccd350fed1b91854b2adf5ec3e"
    client = _QueuedResponseServerClient([_wake_response(400, parent_id)])

    delivered = await subagent_work._deliver_subagent_wake_post(
        client,  # type: ignore[arg-type]
        parent_id,
        "[System: worker completed]",
    )

    # Permanent rejection => failure, no delivery.
    assert delivered is False
    # Exactly one attempt: a permanent 4xx is not retried. Two+ would mean the
    # classifier wrongly treated 400 as transient.
    assert len(client.calls) == 1, (
        f"Expected a single attempt on permanent 400, got {len(client.calls)}."
    )
    # No backoff at all — the loop exited before any sleep.
    assert _no_wake_backoff == []


@pytest.mark.parametrize(
    "status_code,error_code,expected_retryable",
    [
        (503, "runner_unavailable", True),
        (500, "server_error", True),
        (429, "rate_limited", True),
        (409, "conflict", True),
        (409, None, True),
        (409, "managed_launch_failed", False),
        (400, "invalid_input", False),
        (404, "not_found", False),
    ],
)
def test_wake_post_is_retryable_status_classification(
    status_code: int, error_code: str | None, expected_retryable: bool
) -> None:
    """
    The status classifier retries 5xx + transient 4xx, not permanent 4xx.

    :param status_code: Simulated HTTP status on the wake response.
    :param error_code: Server error code accompanying the status.
    :param expected_retryable: Whether that status should be retried.
    """
    request = httpx.Request("POST", "http://test/v1/sessions/p/events")
    exc = httpx.HTTPStatusError(
        "wake rejected",
        request=request,
        response=httpx.Response(
            status_code,
            request=request,
            **({"json": {"error": {"code": error_code}}} if error_code is not None else {}),
        ),
    )
    # Pins which statuses cost a retry vs. fail fast; a wrong verdict here
    # would either waste the budget on permanent errors or give up on a 503.
    assert subagent_work._wake_post_is_retryable(exc) is expected_retryable


def test_wake_post_transport_error_is_retryable() -> None:
    """
    A transport-level error (no response) is always retryable.

    A ``ConnectError`` carries no HTTP response — the POST may never have
    reached Omnigent — so the wake should be retried.
    """
    request = httpx.Request("POST", "http://test/v1/sessions/p/events")
    exc = httpx.ConnectError("connection refused", request=request)
    # True because a transport failure is not a definitive server rejection.
    assert subagent_work._wake_post_is_retryable(exc) is True


@dataclass
class _ForwarderRun:
    """
    One spawned transcript-forwarder stub run.

    :param task: The asyncio task executing this run, captured via
        ``asyncio.current_task()`` when the stub body starts. Used for
        registry-independent cleanup.
    :param cancelled: ``True`` once the parked run observed
        :class:`asyncio.CancelledError`.
    """

    task: asyncio.Task[Any] | None = None
    cancelled: bool = False


async def _drain_forwarder_runs(runs: list[_ForwarderRun]) -> None:
    """
    Cancel and await any still-parked forwarder stub runs.

    Test cleanup helper so a failed assertion never leaks a parked task
    (or a registry entry) into the next test.

    :param runs: Stub runs recorded by a parking forwarder fake.
    :returns: None.
    """
    leftovers = [run.task for run in runs if run.task is not None and not run.task.done()]
    for task in leftovers:
        task.cancel()
    if leftovers:
        await asyncio.wait(leftovers)


@pytest.mark.asyncio
async def test_cancel_auto_forwarder_task_cancels_and_awaits_registered_task() -> None:
    """
    Cancelling a session's registered forwarder awaits its completion.

    This is the ordering guarantee the claude re-create path relies on:
    ``_cancel_auto_forwarder_task`` must not return while the old task can
    still post items (it runs right before the bridge's forward-cursor
    state is wiped).
    """
    session_id = "f98115a89870f7e364064c9d06c52ee7"
    run = _ForwarderRun()

    async def _parked() -> None:
        """Park forever like the restart-forever supervisor."""
        run.task = asyncio.current_task()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            run.cancelled = True
            raise

    try:
        task = asyncio.create_task(_parked())
        runner_app_mod._register_auto_forwarder_task(session_id, task)
        # Yield so the coroutine body starts (a never-started task would be
        # dropped without ever entering the except branch).
        await asyncio.sleep(0)
        assert not task.done()

        await runner_app_mod._cancel_auto_forwarder_task(session_id)

        # cancelled() is only True for a FINISHED cancelled task, proving
        # the helper awaited completion rather than fire-and-forgetting.
        assert task.cancelled(), (
            "Registered forwarder task must be finished-cancelled after "
            "_cancel_auto_forwarder_task returns; a live task here means the "
            "helper did not await the cancellation."
        )
        # The coroutine body observed the cancel — the parked await was
        # actually interrupted, not skipped.
        assert run.cancelled is True
        # The slot is freed for the successor registration.
        assert session_id not in runner_app_mod._AUTO_FORWARDER_TASKS
        # Idempotent: a second cancel with no registered task is a no-op.
        await runner_app_mod._cancel_auto_forwarder_task(session_id)
    finally:
        runner_app_mod._AUTO_FORWARDER_TASKS.pop(session_id, None)
        await _drain_forwarder_runs([run])


@pytest.mark.parametrize(
    ("scenario", "same_path"),
    [
        ("registered-owner", False),
        ("self-evicted-owner", False),
        ("live-replacement", False),
        ("live-replacement", True),
        ("ended-replacement", False),
        ("ended-replacement", True),
    ],
)
@pytest.mark.asyncio
async def test_teardown_codex_native_app_server_cancels_forwarder_and_closes_server(
    scenario: str,
    same_path: bool,
    tmp_path: Path,
) -> None:
    """
    Codex pane teardown cancels the forwarder and closes the app-server.

    The idle pane reaper closes only the tmux pane; without this helper the
    per-session ``codex app-server`` (and its forwarder) survives with no TUI,
    orphaning a ``codex`` process for the runner's lifetime. Teardown must both
    cancel the registered forwarder and close the registered app-server.
    """
    session_id = "c0d3f00d0000000000000000deadbeef"
    from omnigent.runner.native import orchestration

    original_dir = tmp_path / "original"
    replacement_dir = Path(str(original_dir)) if same_path else tmp_path / "replacement"
    assert replacement_dir is not original_dir
    replaced = scenario in {"live-replacement", "ended-replacement"}
    run = _ForwarderRun()
    replacement_run = _ForwarderRun()

    async def _parked(state: _ForwarderRun) -> None:
        state.task = asyncio.current_task()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            state.cancelled = True
            if state is run and scenario != "registered-owner":
                if runner_app_mod._AUTO_CODEX_APP_SERVERS.get(session_id) is original_server:
                    runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id)
            if state is run and replaced:
                successor = asyncio.create_task(_parked(replacement_run))
                runner_app_mod._register_auto_forwarder_task(session_id, successor)
                runner_app_mod._AUTO_CODEX_APP_SERVERS[session_id] = replacement_server
                orchestration._AUTO_CODEX_BRIDGE_DIRS[session_id] = replacement_dir
                if scenario == "ended-replacement":
                    runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id)
            raise

    class _FakeAppServer:
        closed = False

        async def close(self) -> None:
            self.closed = True

    original_server = _FakeAppServer()
    replacement_server = _FakeAppServer()

    try:
        task = asyncio.create_task(_parked(run))
        runner_app_mod._register_auto_forwarder_task(session_id, task)
        runner_app_mod._AUTO_CODEX_APP_SERVERS[session_id] = original_server
        orchestration._AUTO_CODEX_BRIDGE_DIRS[session_id] = original_dir
        await asyncio.sleep(0)

        await runner_app_mod.teardown_codex_native_app_server(session_id)

        assert task.cancelled(), "forwarder must be finished-cancelled after teardown"
        assert run.cancelled is True
        assert replacement_server.closed is False
        assert original_server.closed is True, "registered codex app-server must be closed"
        if replaced:
            if scenario == "live-replacement":
                assert runner_app_mod._AUTO_CODEX_APP_SERVERS[session_id] is replacement_server
            else:
                assert session_id not in runner_app_mod._AUTO_CODEX_APP_SERVERS
            assert orchestration._AUTO_CODEX_BRIDGE_DIRS[session_id] is replacement_dir
            assert runner_app_mod._AUTO_FORWARDER_TASKS[session_id] is replacement_run.task
            assert replacement_run.task is not None and not replacement_run.task.done()
        else:
            assert session_id not in runner_app_mod._AUTO_CODEX_APP_SERVERS
            assert session_id not in orchestration._AUTO_CODEX_BRIDGE_DIRS
            assert session_id not in runner_app_mod._AUTO_FORWARDER_TASKS
    finally:
        runner_app_mod._AUTO_FORWARDER_TASKS.pop(session_id, None)
        runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id, None)
        orchestration._AUTO_CODEX_BRIDGE_DIRS.pop(session_id, None)
        await _drain_forwarder_runs([run, replacement_run])


@pytest.mark.asyncio
async def test_teardown_codex_native_app_server_noop_without_registered_server() -> None:
    """
    Teardown is a no-op for a session with no registered codex app-server.

    Shared required-session and idle-reaper cleanup can fire for every native
    harness, so calling this for a non-codex session — or a codex session whose
    server is already gone — must not touch that session's forwarder or raise.
    """
    session_id = "1111111122222222aaaaaaaabbbbbbbb"
    run = _ForwarderRun()

    async def _parked() -> None:
        run.task = asyncio.current_task()
        await asyncio.Event().wait()

    try:
        task = asyncio.create_task(_parked())
        runner_app_mod._register_auto_forwarder_task(session_id, task)
        await asyncio.sleep(0)

        await runner_app_mod.teardown_codex_native_app_server(session_id)

        # No registered codex app-server -> the forwarder is left untouched.
        assert not task.done()
        assert session_id in runner_app_mod._AUTO_FORWARDER_TASKS
    finally:
        runner_app_mod._AUTO_FORWARDER_TASKS.pop(session_id, None)
        await _drain_forwarder_runs([run])


@pytest.mark.parametrize("rotations", [1, 2, 3])
async def test_rotated_codex_backend_teardown_uses_the_current_session(
    tmp_path: Path, rotations: int
) -> None:
    """Deleting the replacement closes the original backend after repeated rotations."""
    from omnigent.runner.native import orchestration

    session_ids = [f"rotation_session_{index}" for index in range(rotations + 1)]
    bridge_dir = tmp_path / "original-bridge"
    run = _ForwarderRun()

    class Backend:
        closed = 0

        async def close(self) -> None:
            self.closed += 1

    backend = Backend()

    async def wait() -> None:
        run.task = asyncio.current_task()
        await asyncio.Event().wait()

    try:
        task = asyncio.create_task(wait())
        runner_app_mod._register_auto_forwarder_task(session_ids[0], task)
        runner_app_mod._AUTO_CODEX_APP_SERVERS[session_ids[0]] = backend
        orchestration._AUTO_CODEX_BRIDGE_DIRS[session_ids[0]] = bridge_dir
        await asyncio.sleep(0)
        for previous, current in pairwise(session_ids):
            orchestration._rekey_codex_native_session(previous, current)
            assert orchestration.codex_native_bridge_dir(current) is bridge_dir

        await runner_app_mod.teardown_codex_native_app_server(session_ids[-1])

        assert backend.closed == 1
        assert task.cancelled()
        assert all(key not in runner_app_mod._AUTO_CODEX_APP_SERVERS for key in session_ids)
        assert all(key not in runner_app_mod._AUTO_FORWARDER_TASKS for key in session_ids)
        assert all(key not in orchestration._AUTO_CODEX_BRIDGE_DIRS for key in session_ids)
    finally:
        for key in session_ids:
            runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(key, None)
            runner_app_mod._AUTO_FORWARDER_TASKS.pop(key, None)
            orchestration._AUTO_CODEX_BRIDGE_DIRS.pop(key, None)
        await _drain_forwarder_runs([run])


async def test_codex_forwarder_completion_releases_its_rotated_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The forwarder's finally and done callback find the transferred owner."""
    from omnigent.harnesses.codex_native import forwarder
    from omnigent.runner import _entry
    from omnigent.runner.native import orchestration

    old_session, new_session = "rotation_original", "rotation_replacement"

    class Backend:
        closed = False

        async def close(self) -> None:
            self.closed = True

    backend = Backend()

    async def rotate(**kwargs: Any) -> None:
        kwargs["on_session_rotated"](old_session, new_session)
        assert runner_app_mod._AUTO_CODEX_APP_SERVERS[new_session] is backend

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://server.example.test")
    monkeypatch.setattr(_entry, "_make_auth_token_factory", lambda: None)
    monkeypatch.setattr(forwarder, "supervise_forwarder", rotate)
    try:
        task = asyncio.create_task(
            orchestration._codex_forward_known_thread(
                session_id=old_session,
                bridge_dir=tmp_path,
                codex_ws_url="ws://127.0.0.1:9876",
                thread_id="thread_original",
                app_server=backend,
            )
        )
        runner_app_mod._register_auto_forwarder_task(old_session, task)
        runner_app_mod._AUTO_CODEX_APP_SERVERS[old_session] = backend
        orchestration._AUTO_CODEX_BRIDGE_DIRS[old_session] = tmp_path
        await task
        await asyncio.sleep(0)

        assert backend.closed
        assert all(
            key not in runner_app_mod._AUTO_FORWARDER_TASKS
            and key not in runner_app_mod._AUTO_CODEX_APP_SERVERS
            for key in (old_session, new_session)
        )
        assert orchestration.codex_native_bridge_dir(new_session) is tmp_path
    finally:
        for key in (old_session, new_session):
            runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(key, None)
            runner_app_mod._AUTO_FORWARDER_TASKS.pop(key, None)
            orchestration._AUTO_CODEX_BRIDGE_DIRS.pop(key, None)


async def test_codex_rotation_conflict_stops_the_old_forwarder_without_posting_to_incumbent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A refused ownership transfer cannot mirror or fail another backend's session."""
    from omnigent.harnesses.codex_native import forwarder
    from omnigent.runner import _entry
    from omnigent.runner.native import orchestration
    from tests.harnesses.codex_native.session._support import (
        _FakeCodexAppServerClient,
        _started_event,
        _write_forwarder_bridge,
    )

    old_session, new_session = "rotation_old_owner", "rotation_existing_owner"
    _write_forwarder_bridge(
        tmp_path, session_id=old_session, thread_id="thread_old", active_turn_id=None
    )
    codex_native_bridge.update_mcp_server_startup(tmp_path, "pending", "starting")
    client = _FakeCodexAppServerClient(
        events=[
            {"method": "thread/started", "params": {"thread": {"id": "thread_new"}}},
            _started_event("turn_new"),
        ]
    )
    new_session_events: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"id": old_session, "agent_id": "fixture_agent"})
        if request.url.path == "/v1/sessions":
            return httpx.Response(200, json={"id": new_session})
        if request.url.path == f"/v1/sessions/{new_session}/events":
            new_session_events.append(json.loads(request.content))
        return httpx.Response(200, json={})

    supervise = forwarder.supervise_forwarder

    async def use_local_transport(**kwargs: Any) -> None:
        await supervise(ap_transport=httpx.MockTransport(handler), **kwargs)

    class Backend:
        closed = False

        async def close(self) -> None:
            self.closed = True

    backend, incumbent = Backend(), Backend()
    incumbent_task = asyncio.create_task(asyncio.Event().wait())
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://server.example.test")
    monkeypatch.setattr(_entry, "_make_auth_token_factory", lambda: None)
    monkeypatch.setattr(forwarder, "supervise_forwarder", use_local_transport)
    try:
        task = asyncio.create_task(
            orchestration._codex_forward_known_thread(
                session_id=old_session,
                bridge_dir=tmp_path,
                codex_ws_url="ws://127.0.0.1:9876",
                thread_id="thread_old",
                client=client,
                app_server=backend,
            )
        )
        runner_app_mod._register_auto_forwarder_task(old_session, task)
        runner_app_mod._AUTO_CODEX_APP_SERVERS.update(
            {old_session: backend, new_session: incumbent}
        )
        orchestration._AUTO_CODEX_BRIDGE_DIRS.update(
            {old_session: tmp_path, new_session: tmp_path / "incumbent"}
        )
        runner_app_mod._AUTO_FORWARDER_TASKS[new_session] = incumbent_task
        with pytest.raises(RuntimeError, match="backend ownership"):
            await task

        assert client.closed
        assert backend.closed
        assert not incumbent.closed
        assert not incumbent_task.done()
        assert runner_app_mod._AUTO_CODEX_APP_SERVERS[new_session] is incumbent
        assert runner_app_mod._AUTO_FORWARDER_TASKS[new_session] is incumbent_task
        assert old_session not in runner_app_mod._AUTO_CODEX_APP_SERVERS
        assert new_session_events == []
        assert codex_native_bridge.read_mcp_startup(tmp_path)["pending"]["status"] == "starting"
    finally:
        for key in (old_session, new_session):
            runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(key, None)
            runner_app_mod._AUTO_FORWARDER_TASKS.pop(key, None)
            orchestration._AUTO_CODEX_BRIDGE_DIRS.pop(key, None)
        incumbent_task.cancel()
        await asyncio.gather(incumbent_task, return_exceptions=True)


@pytest.mark.parametrize("occupied", ["backend", "forwarder", "bridge"])
async def test_codex_rotation_preserves_an_existing_replacement_owner(
    tmp_path: Path, occupied: str
) -> None:
    """A rotation cannot discard another launch's resources or partly move its own."""
    from omnigent.runner.native import orchestration

    old_session, new_session = "rotation_conflict_original", "rotation_conflict_replacement"
    backend, incumbent = object(), object()
    forwarder = asyncio.create_task(asyncio.Event().wait())
    incumbent_forwarder = asyncio.create_task(asyncio.Event().wait())
    old_bridge, new_bridge = tmp_path / "old", tmp_path / "new"
    try:
        orchestration._AUTO_CODEX_APP_SERVERS[old_session] = backend
        orchestration._AUTO_FORWARDER_TASKS[old_session] = forwarder
        orchestration._AUTO_CODEX_BRIDGE_DIRS[old_session] = old_bridge
        if occupied == "backend":
            orchestration._AUTO_CODEX_APP_SERVERS[new_session] = incumbent
        elif occupied == "forwarder":
            orchestration._AUTO_FORWARDER_TASKS[new_session] = incumbent_forwarder
        else:
            orchestration._AUTO_CODEX_BRIDGE_DIRS[new_session] = new_bridge

        with pytest.raises(RuntimeError, match="already owns a different Codex backend"):
            orchestration._rekey_codex_native_session(old_session, new_session)

        assert orchestration._AUTO_CODEX_APP_SERVERS[old_session] is backend
        assert orchestration._AUTO_FORWARDER_TASKS[old_session] is forwarder
        assert orchestration._AUTO_CODEX_BRIDGE_DIRS[old_session] is old_bridge
        assert not forwarder.cancelled()
        assert not incumbent_forwarder.cancelled()
        if occupied == "backend":
            assert orchestration._AUTO_CODEX_APP_SERVERS[new_session] is incumbent
        elif occupied == "forwarder":
            assert orchestration._AUTO_FORWARDER_TASKS[new_session] is incumbent_forwarder
        else:
            assert orchestration._AUTO_CODEX_BRIDGE_DIRS[new_session] is new_bridge
    finally:
        for key in (old_session, new_session):
            orchestration._AUTO_CODEX_APP_SERVERS.pop(key, None)
            orchestration._AUTO_FORWARDER_TASKS.pop(key, None)
            orchestration._AUTO_CODEX_BRIDGE_DIRS.pop(key, None)
        for task in (forwarder, incumbent_forwarder):
            task.cancel()
        await asyncio.gather(forwarder, incumbent_forwarder, return_exceptions=True)


@pytest.mark.asyncio
async def test_teardown_all_codex_native_app_servers_closes_every_session() -> None:
    """
    Runner shutdown closes every registered codex app-server.

    A host-initiated stop SIGTERMs the runner without a per-session
    ``DELETE /v1/sessions``, so the shutdown sweep is the only thing that
    closes the host-spawned codex app-servers (each spawned in its own
    session, so it outlives the runner otherwise). Every registered session
    must be torn down, and the registry left empty.
    """
    session_ids = [
        "aaaa0000aaaa0000aaaa0000aaaa0000",
        "bbbb1111bbbb1111bbbb1111bbbb1111",
        "cccc2222cccc2222cccc2222cccc2222",
    ]
    runs = [_ForwarderRun() for _ in session_ids]
    closed: list[str] = []

    def _make_parked(run: _ForwarderRun) -> Any:
        async def _parked() -> None:
            run.task = asyncio.current_task()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                run.cancelled = True
                raise

        return _parked

    class _FakeAppServer:
        def __init__(self, sid: str) -> None:
            self._sid = sid

        async def close(self) -> None:
            closed.append(self._sid)

    try:
        for sid, run in zip(session_ids, runs, strict=True):
            task = asyncio.create_task(_make_parked(run)())
            runner_app_mod._register_auto_forwarder_task(sid, task)
            runner_app_mod._AUTO_CODEX_APP_SERVERS[sid] = _FakeAppServer(sid)
        await asyncio.sleep(0)

        await runner_app_mod.teardown_all_codex_native_app_servers()

        assert sorted(closed) == sorted(session_ids), "every app-server must be closed"
        assert all(sid not in runner_app_mod._AUTO_CODEX_APP_SERVERS for sid in session_ids)
        assert all(sid not in runner_app_mod._AUTO_FORWARDER_TASKS for sid in session_ids)
        assert all(run.cancelled for run in runs), "every forwarder must be cancelled"
        # Idempotent: a second sweep with an empty registry is a no-op.
        await runner_app_mod.teardown_all_codex_native_app_servers()
    finally:
        for sid in session_ids:
            runner_app_mod._AUTO_FORWARDER_TASKS.pop(sid, None)
            runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(sid, None)
        await _drain_forwarder_runs(runs)


@pytest.mark.asyncio
async def test_teardown_all_opencode_native_servers_closes_every_session() -> None:
    """Shutdown cancels all forwarders, closes their servers, and clears the registries."""
    session_ids = [
        "dddd3333dddd3333dddd3333dddd3333",
        "eeee4444eeee4444eeee4444eeee4444",
    ]
    runs = [_ForwarderRun() for _ in session_ids]
    closed: list[str] = []

    def _make_parked(run: _ForwarderRun) -> Any:
        async def _parked() -> None:
            run.task = asyncio.current_task()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                run.cancelled = True
                raise

        return _parked

    class _FakeServer:
        def __init__(self, sid: str) -> None:
            self._sid = sid

        async def close(self) -> None:
            closed.append(self._sid)

    try:
        for sid, run in zip(session_ids, runs, strict=True):
            task = asyncio.create_task(_make_parked(run)())
            runner_app_mod._register_auto_forwarder_task(sid, task)
            runner_app_mod._AUTO_OPENCODE_SERVERS[sid] = _FakeServer(sid)
        await asyncio.sleep(0)

        await runner_app_mod.teardown_all_opencode_native_servers()

        assert sorted(closed) == sorted(session_ids), "every opencode server must be closed"
        assert all(sid not in runner_app_mod._AUTO_OPENCODE_SERVERS for sid in session_ids)
        assert all(sid not in runner_app_mod._AUTO_FORWARDER_TASKS for sid in session_ids)
        assert all(run.cancelled for run in runs), "every forwarder must be cancelled"
        # Idempotent: a second sweep with an empty registry is a no-op.
        await runner_app_mod.teardown_all_opencode_native_servers()
    finally:
        for sid in session_ids:
            runner_app_mod._AUTO_FORWARDER_TASKS.pop(sid, None)
            runner_app_mod._AUTO_OPENCODE_SERVERS.pop(sid, None)
        await _drain_forwarder_runs(runs)


@pytest.mark.asyncio
async def test_teardown_all_opencode_native_servers_survives_a_failing_close() -> None:
    """A failed close must not abort the sweep or leave stale registry entries."""
    failing_id = "ffff5555ffff5555ffff5555ffff5555"
    healthy_id = "aaaa6666aaaa6666aaaa6666aaaa6666"
    session_ids = [failing_id, healthy_id]
    runs = [_ForwarderRun() for _ in session_ids]
    attempted: list[str] = []

    def _make_parked(run: _ForwarderRun) -> Any:
        async def _parked() -> None:
            run.task = asyncio.current_task()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                run.cancelled = True
                raise

        return _parked

    class _FakeServer:
        def __init__(self, sid: str, *, fail: bool) -> None:
            self._sid = sid
            self._fail = fail

        async def close(self) -> None:
            attempted.append(self._sid)
            if self._fail:
                raise RuntimeError(f"close failed for {self._sid}")

    try:
        for sid, run in zip(session_ids, runs, strict=True):
            task = asyncio.create_task(_make_parked(run)())
            runner_app_mod._register_auto_forwarder_task(sid, task)
            runner_app_mod._AUTO_OPENCODE_SERVERS[sid] = _FakeServer(sid, fail=sid == failing_id)
        await asyncio.sleep(0)

        await runner_app_mod.teardown_all_opencode_native_servers()

        assert sorted(attempted) == sorted(session_ids), (
            "a failing close aborted the sweep; the remaining opencode servers were never reaped"
        )
        assert all(sid not in runner_app_mod._AUTO_OPENCODE_SERVERS for sid in session_ids), (
            "a failing close left a stale registry entry behind"
        )
        assert all(sid not in runner_app_mod._AUTO_FORWARDER_TASKS for sid in session_ids)
        assert all(run.cancelled for run in runs), "every forwarder must be cancelled"
    finally:
        for sid in session_ids:
            runner_app_mod._AUTO_FORWARDER_TASKS.pop(sid, None)
            runner_app_mod._AUTO_OPENCODE_SERVERS.pop(sid, None)
        await _drain_forwarder_runs(runs)


@pytest.mark.asyncio
async def test_register_auto_forwarder_task_replaces_incumbent_and_survives_stale_evict() -> None:
    """
    Re-registration cancels the incumbent; its done-callback can't evict the successor.

    Two claims:

    1. Registering task B for a session that already holds live task A
       cancels A (no session ever runs two forwarders).
    2. A's done-callback fires AFTER B occupies the slot; the eviction is
       identity-checked, so the stale callback must leave B registered.
       Without the identity check, B would lose its strong reference and
       the registry would report no forwarder for a session that has one.
    """
    session_id = "f14ef86c47cc555be7e4c5eb00e88a9a"
    run_a = _ForwarderRun()
    run_b = _ForwarderRun()

    async def _parked(run: _ForwarderRun) -> None:
        """Park forever; record cancellation on the given run."""
        run.task = asyncio.current_task()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            run.cancelled = True
            raise

    try:
        task_a = asyncio.create_task(_parked(run_a))
        runner_app_mod._register_auto_forwarder_task(session_id, task_a)
        await asyncio.sleep(0)

        task_b = asyncio.create_task(_parked(run_b))
        runner_app_mod._register_auto_forwarder_task(session_id, task_b)

        # Claim 1: the incumbent was cancelled by the replacement.
        await asyncio.wait({task_a})
        assert run_a.cancelled is True, (
            "Registering a successor must cancel the live incumbent; a "
            "surviving incumbent is exactly the double-mirror bug."
        )
        # Let task_a's done-callback (the stale evict) run.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        # Claim 2: the stale callback did not evict the successor.
        assert runner_app_mod._AUTO_FORWARDER_TASKS.get(session_id) is task_b, (
            "Task A's done-callback evicted task B — eviction must be "
            "identity-checked so a predecessor's completion cannot drop the "
            "live successor's registration."
        )
        # The successor must still be running — done here means A's cancel hit B.
        assert not task_b.done()
    finally:
        runner_app_mod._AUTO_FORWARDER_TASKS.pop(session_id, None)
        await _drain_forwarder_runs([run_a, run_b])


@pytest.mark.asyncio
async def test_auto_forwarder_registry_isolates_sessions_and_evicts_completed() -> None:
    """
    Per-session keying: cancelling one session leaves another's forwarder running.

    Also pins the natural-completion eviction: a registered task that
    finishes on its own removes its entry (the dict must not leak entries
    the way the old set relied on ``discard`` for).
    """
    run_a = _ForwarderRun()
    run_b = _ForwarderRun()

    async def _parked(run: _ForwarderRun) -> None:
        """Park forever; record cancellation on the given run."""
        run.task = asyncio.current_task()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            run.cancelled = True
            raise

    try:
        task_a = asyncio.create_task(_parked(run_a))
        task_b = asyncio.create_task(_parked(run_b))
        runner_app_mod._register_auto_forwarder_task("4263b99f5e92593cafda836bdb6b7690", task_a)
        runner_app_mod._register_auto_forwarder_task("414de30f273a0a21428e869a1d7a2a3d", task_b)
        await asyncio.sleep(0)

        await runner_app_mod._cancel_auto_forwarder_task("4263b99f5e92593cafda836bdb6b7690")

        assert run_a.cancelled is True
        # Session B's forwarder is untouched by session A's cancel — keying
        # by session id must not regress to whole-registry cancellation.
        assert run_b.cancelled is False
        assert not task_b.done()
        assert (
            runner_app_mod._AUTO_FORWARDER_TASKS.get("414de30f273a0a21428e869a1d7a2a3d") is task_b
        )

        # Natural completion evicts the entry (no leak for finished tasks).
        task_b.cancel()
        await asyncio.wait({task_b})
        await asyncio.sleep(0)
        assert "414de30f273a0a21428e869a1d7a2a3d" not in runner_app_mod._AUTO_FORWARDER_TASKS
    finally:
        runner_app_mod._AUTO_FORWARDER_TASKS.pop("4263b99f5e92593cafda836bdb6b7690", None)
        runner_app_mod._AUTO_FORWARDER_TASKS.pop("414de30f273a0a21428e869a1d7a2a3d", None)
        await _drain_forwarder_runs([run_a, run_b])


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_recreate_cancels_prior_forwarder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Re-running claude terminal auto-create leaves exactly one live forwarder.

    Regression for the recovery path: ``create_session_terminal``'s
    ensure branch re-runs ``_auto_create_claude_terminal`` after a bridge
    closure, but the prior ``supervise_forwarder`` task is restart-forever
    and survives pane death (it re-resolves the transcript path each loop).
    Before the per-session registry, the second create wiped the shared
    forward cursor and spawned a second forwarder, so both tasks mirrored
    every post-recovery transcript record into the session — each item
    persisted twice (the server has no external-item dedup).

    :param tmp_path: Pytest-provided temporary directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    session_id = "f3e241b72bac7d5e33d7a9819e0fa865"
    runs: list[_ForwarderRun] = []

    async def _parking_forwarder(**kwargs: Any) -> None:
        """Park forever like the real restart-forever supervisor."""
        del kwargs
        run = _ForwarderRun(task=asyncio.current_task())
        runs.append(run)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            run.cancelled = True
            raise

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _parking_forwarder,
    )

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Captures terminal launches; no live terminal registry."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
            prepare_terminal: Any = None,
        ) -> SessionResourceView:
            """Return a terminal resource view without launching tmux."""
            del terminal_name, session_key, spec, resource_role
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name="claude:main",
                metadata={"terminal_name": "claude", "session_key": "main", "running": True},
            )

    try:
        await runner_app_mod._auto_create_claude_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=NullServerClient(),  # type: ignore[arg-type]
        )
        # Let forwarder A start and park — in production the recovery
        # re-create fires long after the original create's task is running.
        await asyncio.sleep(0)

        # The recovery path: terminal resource gone, ensure re-creates.
        await runner_app_mod._auto_create_claude_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=NullServerClient(),  # type: ignore[arg-type]
        )
        await asyncio.sleep(0)

        # Both creates spawned a forwarder; the recovery one is the survivor.
        assert len(runs) == 2, (
            f"Expected 2 forwarder spawns (one per auto-create), got {len(runs)}."
        )
        # The first forwarder was cancelled by the re-create — a False here
        # is the production bug: two live tasks double-posting every record.
        assert runs[0].cancelled is True, (
            "Re-creating the claude terminal must cancel the prior session "
            "forwarder; it survived, so every post-recovery transcript "
            "record would be mirrored twice."
        )
        # The recovery's own forwarder survives — cancelled here means the
        # re-create killed its replacement and the session mirrors nothing.
        assert runs[1].cancelled is False
        live_runs = [run for run in runs if not run.cancelled]
        # Exactly one live forwarder mirrors the transcript for the session.
        assert len(live_runs) == 1
        # The registry holds exactly the live task for this session, keyed
        # by session id — this is the strong reference that keeps it alive.
        registered = runner_app_mod._AUTO_FORWARDER_TASKS.get(session_id)
        assert registered is live_runs[0].task
        # Still running: a done survivor would leave the session unmirrored.
        assert not registered.done()
    finally:
        runner_app_mod._AUTO_FORWARDER_TASKS.pop(session_id, None)
        await _drain_forwarder_runs(runs)


@pytest.mark.parametrize(
    "recovery_state",
    [
        "live",
        "exited",
        "forwarder_done",
        "missing_bridge",
        "different_thread",
        "launch_error",
        "launch_cancelled",
        "rotated",
        "rotated_exited",
    ],
)
@pytest.mark.asyncio
async def test_auto_create_codex_terminal_recovers_without_restarting_healthy_session(
    recovery_state: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost TUI preserves a healthy backend; stale backends get one replacement."""
    import omnigent.harnesses.codex_native.app_server as codex_app_mod

    session_id = "a3f4361a350851cfb9eb3db2bf2b0380"
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    # A forwarder rotation onto a fresh thread's session keeps the backend keyed by session_id.
    rotated_session_id = "5c0e2f8b9d7a4e61b3f2a1c0d9e8f7a6"
    rotated_thread_id = "019e96aa-0be2-7343-8d3b-6f914d6093a1"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

    class _SnapshotServerClient:
        """Server client returning a persisted resume thread + one item."""

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            """
            Return the session snapshot / items consumed by the helper.

            :param url: Request path, e.g. ``"/v1/sessions/conv_..."``.
            :param kwargs: Request keyword arguments (ignored).
            :returns: HTTP 200 response carrying launch config or items.
            """
            del kwargs
            if url in {
                f"/v1/sessions/{session_id}/items",
                f"/v1/sessions/{rotated_session_id}/items",
            }:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "b1649a5cbfec3f92bec12275c14f4b5f",
                                "response_id": "codex_turn_1",
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": "remember this"}],
                            }
                        ],
                        "has_more": False,
                    },
                    request=httpx.Request("GET", url),
                )
            if url == f"/v1/sessions/{rotated_session_id}":
                return httpx.Response(
                    200,
                    json={
                        "external_session_id": rotated_thread_id,
                        "labels": {
                            codex_native_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: session_id
                        },
                    },
                    request=httpx.Request("GET", url),
                )
            return httpx.Response(
                200,
                json={"external_session_id": thread_id},
                request=httpx.Request("GET", url),
            )

    class _FakeCodexAppServer:
        """Minimal app-server object used by ``codex_terminal_env``."""

        codex_path = "/opt/codex/bin/codex"
        codex_cli_version: tuple[int, int, int] | None = None

        async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str]:
            return []

        def __init__(self) -> None:
            """:returns: None."""
            self.env = {"OPENAI_API_KEY": "sk-test"}
            self.codex_home = tmp_path / "unconfigured-codex-home"
            self.listen_url: str | None = None
            self.config_overrides: list[str] = []
            self.proc = SimpleNamespace(returncode=None)
            self.closed = False

        async def start(self) -> None:
            """:returns: None."""

        async def close(self) -> None:
            self.closed = True

    app_servers: list[_FakeCodexAppServer] = []

    def _fake_build_codex_native_server(**kwargs: Any) -> _FakeCodexAppServer:
        """
        Build a fresh fake app-server per create call.

        :param kwargs: Keyword arguments passed by the runner helper.
        :returns: Fake app-server bound to the requested CODEX_HOME.
        """
        app_server = _FakeCodexAppServer()
        app_server.codex_home = kwargs["codex_home"]
        app_servers.append(app_server)
        return app_server

    class _UnexpectedDiscoveryClient:
        """App-server client that must not connect on a known-thread resume."""

        def __init__(self, *, ws_url: str, client_name: str) -> None:
            """
            :param ws_url: App-server WebSocket URL.
            :param client_name: JSON-RPC client name.
            """
            self.ws_url = ws_url
            self.client_name = client_name

        async def connect(self) -> None:
            """Fail if the resume path tries to discover a fresh thread."""
            raise AssertionError("resume path must not connect discovery client")

        async def close(self) -> None:
            """:returns: None."""

    async def _fake_preload_thread(
        transport: str,
        loaded_thread_id: str,
        *,
        terminal_launch_args: list[str] | None = None,
        retain_client: bool = False,
        cwd: Path | None = None,
        model_provider: str | None = None,
        rollout_path: Path | None = None,
    ) -> None:
        """
        No-op thread preload.

        :param transport: App-server transport URL.
        :param loaded_thread_id: Thread id passed to ``thread/resume``.
        :returns: None.
        """
        del transport, loaded_thread_id, terminal_launch_args

    runs: list[_ForwarderRun] = []

    async def _parking_forward_known_thread(**kwargs: Any) -> None:
        """Park forever in place of the known-thread forwarder."""
        del kwargs
        run = _ForwarderRun(task=asyncio.current_task())
        runs.append(run)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            run.cancelled = True
            raise

    launched_specs: list[Any] = []

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Returns a terminal resource view without launching tmux."""

        async def launch_auxiliary_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Return a terminal resource view for the codex TUI."""
            del terminal_name, session_key, resource_role
            launched_specs.append(spec)
            if len(launched_specs) > 1:
                if recovery_state == "launch_error":
                    raise RuntimeError("terminal launch failed")
                if recovery_state == "launch_cancelled":
                    raise asyncio.CancelledError
            return SessionResourceView(
                id="terminal_codex_main",
                type="terminal",
                session_id=session_id,
                name="Codex",
            )

    monkeypatch.setattr(
        codex_app_mod,
        "build_codex_native_server",
        _fake_build_codex_native_server,
    )
    monkeypatch.setattr(codex_app_mod, "CodexAppServerClient", _UnexpectedDiscoveryClient)
    monkeypatch.setattr(codex_app_mod, "preload_codex_thread_for_resume", _fake_preload_thread)
    monkeypatch.setattr(
        runner_app_mod,
        "_codex_forward_known_thread",
        _parking_forward_known_thread,
    )

    agent_spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "codex-native", "model": "gpt-5-default"},
        ),
    )

    try:
        await runner_app_mod._auto_create_codex_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            agent_spec=agent_spec,
            server_client=_SnapshotServerClient(),  # type: ignore[arg-type]
        )
        await asyncio.sleep(0)

        original_server = app_servers[0]
        original_forwarder = runner_app_mod._AUTO_FORWARDER_TASKS[session_id]
        bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(session_id)
        bridge_state = codex_native_bridge.read_bridge_state(bridge_dir)
        assert bridge_state is not None
        rotated = recovery_state in {"rotated", "rotated_exited"}
        recovered_session_id = rotated_session_id if rotated else session_id
        if recovery_state in {"exited", "rotated_exited"}:
            original_server.proc.returncode = 1
        elif recovery_state == "forwarder_done":
            original_forwarder.cancel()
            await asyncio.gather(original_forwarder, return_exceptions=True)
        elif recovery_state == "missing_bridge":
            codex_native_bridge.clear_bridge_state(bridge_dir)
        if recovery_state == "different_thread" or rotated:
            codex_native_bridge.write_bridge_state(
                bridge_dir,
                codex_native_bridge.CodexNativeBridgeState(
                    session_id=rotated_session_id if rotated else session_id,
                    socket_path=bridge_state.socket_path,
                    thread_id=rotated_thread_id if rotated else "another-thread",
                    codex_home=bridge_state.codex_home,
                    cwd=bridge_state.cwd,
                ),
            )
        recovered_bridge_state = codex_native_bridge.read_bridge_state(bridge_dir)

        recovery = runner_app_mod._auto_create_codex_terminal(
            recovered_session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            agent_spec=agent_spec,
            server_client=_SnapshotServerClient(),  # type: ignore[arg-type]
        )
        if recovery_state == "launch_error":
            with pytest.raises(RuntimeError, match="terminal launch failed"):
                await recovery
        elif recovery_state == "launch_cancelled":
            with pytest.raises(asyncio.CancelledError):
                await recovery
        else:
            await recovery
        await asyncio.sleep(0)

        reused = recovery_state in {"live", "launch_error", "launch_cancelled", "rotated"}
        assert len(app_servers) == (1 if reused else 2)
        assert len(runs) == (1 if reused else 2)
        assert runs[0].cancelled is not reused
        if reused:
            assert runner_app_mod._AUTO_CODEX_APP_SERVERS[session_id] is original_server
            assert runner_app_mod._AUTO_FORWARDER_TASKS[session_id] is original_forwarder
            assert not original_server.closed
            assert codex_native_bridge.read_bridge_state(bridge_dir) == recovered_bridge_state
        else:
            assert runner_app_mod._AUTO_CODEX_APP_SERVERS[recovered_session_id] is app_servers[1]
            assert runs[1].cancelled is False
        recovered_thread_id = rotated_thread_id if rotated else thread_id
        assert len(launched_specs) == 2
        for spec, launched_thread_id in zip(
            launched_specs, [thread_id, recovered_thread_id], strict=True
        ):
            assert spec.keep_alive_after_exit is True
            assert launched_thread_id in spec.args
            assert "check_for_update_on_startup=false" in spec.args
            assert spec.env["CODEX_HOME"] == str(original_server.codex_home)
        live_runs = [run for run in runs if not run.cancelled]
        # Exactly one live forwarder mirrors the thread for the session.
        assert len(live_runs) == 1
        registered = runner_app_mod._AUTO_FORWARDER_TASKS.get(
            session_id if reused else recovered_session_id
        )
        assert registered is live_runs[0].task
        # Still running: a done survivor would leave the session unmirrored.
        assert not registered.done()
    finally:
        for registered_session_id in (session_id, rotated_session_id):
            runner_app_mod._AUTO_FORWARDER_TASKS.pop(registered_session_id, None)
            runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(registered_session_id, None)
        await _drain_forwarder_runs(runs)


async def test_forwarder_task_exit_paths_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Every forwarder-task exit path leaves an obituary log line.

    A forwarder that stops takes mirroring, status events and the pane
    busy signal with it, and a silent exit once presented as an hour-long
    session blackout with nothing to grep for. Cancellation is routine
    (INFO), an escaped exception is fatal to mirroring (ERROR, carrying
    the traceback), and an unexpected clean return still warns.
    """
    cancelled_id = "0b17aa000000000000000000000000c1"
    died_id = "0b17aa000000000000000000000000d2"
    returned_id = "0b17aa000000000000000000000000e3"

    async def _parked() -> None:
        await asyncio.Event().wait()

    async def _raises() -> None:
        raise RuntimeError("client construction failed")

    async def _returns() -> None:
        return None

    try:
        with caplog.at_level(logging.INFO, logger="omnigent.runner.app"):
            parked_task = asyncio.create_task(_parked(), name="claude-forwarder-cancelled")
            runner_app_mod._register_auto_forwarder_task(cancelled_id, parked_task)
            await asyncio.sleep(0)
            parked_task.cancel()
            await asyncio.wait([parked_task])

            raising_task = asyncio.create_task(_raises(), name="claude-forwarder-died")
            runner_app_mod._register_auto_forwarder_task(died_id, raising_task)
            await asyncio.wait([raising_task])

            returning_task = asyncio.create_task(_returns(), name="claude-forwarder-returned")
            runner_app_mod._register_auto_forwarder_task(returned_id, returning_task)
            await asyncio.wait([returning_task])
            # Done callbacks run via call_soon after task completion.
            await asyncio.sleep(0)

        def _obits(level: int, needle: str) -> list[logging.LogRecord]:
            return [
                record
                for record in caplog.records
                if record.name == "omnigent.runner.app"
                and record.levelno == level
                and needle in record.getMessage()
            ]

        assert _obits(logging.INFO, "cancelled; session=" + cancelled_id)
        died = _obits(logging.ERROR, "died; session mirroring is down")
        assert died and died[0].exc_info is not None, (
            "a forwarder killed by an escaped exception must log an ERROR "
            "obituary carrying the traceback"
        )
        assert _obits(logging.WARNING, "returned; session mirroring has stopped")
    finally:
        for sid in (cancelled_id, died_id, returned_id):
            runner_app_mod._AUTO_FORWARDER_TASKS.pop(sid, None)


async def test_auto_create_codex_terminal_refused_resume_closes_app_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A refused ``thread/resume`` must not leak the app-server it started.

    The stale-writer incident shape: a leftover process holds the codex
    thread's writer lock, ``thread/resume`` fails, and each retry stacked
    another live app-server — only the newest stayed tracked for teardown.
    The failure path must close the app-server and drop the session's
    tracking entry so a retry starts clean.

    :param tmp_path: Temporary directory for isolated bridge state.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    import omnigent.harnesses.codex_native.app_server as codex_app_mod

    session_id = "b7d2c1e0aa114b52b7c2f1d3e4a5b6c7"
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936c"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

    class _SnapshotServerClient:
        """Server client whose snapshot carries a persisted resume thread."""

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            """
            Return the session snapshot / items consumed by the helper.

            :param url: Request path, e.g. ``"/v1/sessions/conv_..."``.
            :param kwargs: Request keyword arguments (ignored).
            :returns: HTTP 200 response carrying launch config or items.
            """
            del kwargs
            if url == f"/v1/sessions/{session_id}/items":
                return httpx.Response(
                    200,
                    json={"data": [], "has_more": False},
                    request=httpx.Request("GET", url),
                )
            return httpx.Response(
                200,
                json={"external_session_id": thread_id},
                request=httpx.Request("GET", url),
            )

    closed: list[str] = []

    class _FakeCodexAppServer:
        """Minimal app-server recording whether it was closed."""

        codex_path = "/opt/codex/bin/codex"
        codex_cli_version: tuple[int, int, int] | None = None

        async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str]:
            return []

        def __init__(self) -> None:
            """:returns: None."""
            self.env = {"OPENAI_API_KEY": "sk-test"}
            self.codex_home = tmp_path / "unconfigured-codex-home"
            self.listen_url: str | None = None
            self.config_overrides: list[str] = []

        async def start(self) -> None:
            """:returns: None."""

        async def close(self) -> None:
            """Record the teardown the failure path owes."""
            closed.append("closed")

    def _fake_build_codex_native_server(**kwargs: Any) -> _FakeCodexAppServer:
        """
        Build a fake app-server bound to the requested CODEX_HOME.

        :param kwargs: Keyword arguments passed by the runner helper.
        :returns: Fresh fake app-server.
        """
        app_server = _FakeCodexAppServer()
        app_server.codex_home = kwargs["codex_home"]
        return app_server

    class _IdleClient:
        """Event client that must never connect before the resume succeeds."""

        def __init__(self, *, ws_url: str, client_name: str) -> None:
            """
            :param ws_url: App-server WebSocket URL.
            :param client_name: JSON-RPC client name.
            """
            self.ws_url = ws_url
            self.client_name = client_name

        async def connect(self) -> None:
            """Fail if the refused resume still wires the listener."""
            raise AssertionError("refused resume must not connect the event client")

        async def close(self) -> None:
            """:returns: None."""

    async def _refusing_preload(
        transport: str,
        loaded_thread_id: str,
        *,
        terminal_launch_args: list[str] | None = None,
        retain_client: bool = False,
        cwd: Path | None = None,
        model_provider: str | None = None,
        rollout_path: Path | None = None,
    ) -> None:
        """
        Refuse the resume the way a stale writer-lock holder does.

        :param transport: App-server transport URL (ignored).
        :param loaded_thread_id: Thread id passed to ``thread/resume``.
        :raises RuntimeError: Always, mirroring the app-server error.
        """
        del transport, terminal_launch_args
        raise RuntimeError(f"thread {loaded_thread_id} already has an active writer")

    class _UnreachableResourceRegistry(SessionResourceRegistry):
        """Terminal launcher the failing path must never reach."""

        async def launch_auxiliary_terminal(self, **kwargs: Any) -> SessionResourceView:
            """Fail if a terminal is launched despite the refused resume."""
            del kwargs
            raise AssertionError("refused resume must not launch the TUI")

    monkeypatch.setattr(
        codex_app_mod,
        "build_codex_native_server",
        _fake_build_codex_native_server,
    )
    monkeypatch.setattr(codex_app_mod, "CodexAppServerClient", _IdleClient)
    monkeypatch.setattr(codex_app_mod, "preload_codex_thread_for_resume", _refusing_preload)

    agent_spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "codex-native", "model": "gpt-5-default"},
        ),
    )

    try:
        with pytest.raises(RuntimeError, match="active writer"):
            await runner_app_mod._auto_create_codex_terminal(
                session_id,
                _UnreachableResourceRegistry(),  # type: ignore[arg-type]
                lambda _sid, _evt: None,
                agent_spec=agent_spec,
                server_client=_SnapshotServerClient(),  # type: ignore[arg-type]
            )
        assert closed == ["closed"], "refused resume left the app-server running"
        assert session_id not in runner_app_mod._AUTO_CODEX_APP_SERVERS, (
            "failed create left its app-server tracked; the next attempt would "
            "overwrite (and leak) it"
        )
    finally:
        runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id, None)


@pytest.mark.parametrize(
    "refusal",
    [
        {"code": -32600, "message": "no rollout found for thread id {thread_id}"},
        {
            "code": -32600,
            "message": "This chat uses openai, but your current provider is Databricks.",
            "data": {
                "type": "modelProviderMismatch",
                "modelProvider": "openai",
                "currentModelProvider": "Databricks",
            },
        },
    ],
    ids=["missing_rollout", "managed_provider_mismatch"],
)
async def test_auto_create_codex_terminal_retries_refused_resume_on_same_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusal: dict[str, Any],
) -> None:
    """
    A resume Codex refuses once retries and keeps the thread.

    Codex can answer ``no rollout found`` for a rollout the runner just wrote
    until it indexes the file. Codex 0.166+ also refuses a thread recorded under
    a provider other than its effective one, which a managed config can force.
    Either way the same thread must resume, with no reset notice and no
    fresh-thread discovery.

    :param tmp_path: Temporary directory for isolated bridge state.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param refusal: JSON-RPC error Codex returns for the first resume.
    """
    import omnigent.harnesses.codex_native.app_server as codex_app_mod
    import omnigent.runner.native.orchestration as orchestration_mod

    monkeypatch.setattr(orchestration_mod, "_CODEX_MISSING_ROLLOUT_RETRY_DELAYS_S", (0.0, 0.0))
    session_id = "d7a1c2e3f4b5a6c7d8e9f0a1b2c3d4e5"
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936e"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

    posted: list[str] = []

    class _SnapshotServerClient:
        """Server client whose snapshot carries a persisted resume thread."""

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            """
            Return the session snapshot / items consumed by the helper.

            :param url: Request path, e.g. ``"/v1/sessions/conv_..."``.
            :param kwargs: Request keyword arguments (ignored).
            :returns: HTTP 200 response carrying launch config or items.
            """
            del kwargs
            if url == f"/v1/sessions/{session_id}/items":
                return httpx.Response(
                    200,
                    json={"data": [], "has_more": False},
                    request=httpx.Request("GET", url),
                )
            return httpx.Response(
                200,
                json={"external_session_id": thread_id},
                request=httpx.Request("GET", url),
            )

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            """
            Record any notice the launch posts.

            :param url: Request path.
            :param kwargs: Request keyword arguments (ignored).
            :returns: HTTP 202 acknowledgement.
            """
            del kwargs
            posted.append(url)
            return httpx.Response(202, json={}, request=httpx.Request("POST", url))

    class _FakeCodexAppServer:
        """Minimal app-server object used by ``codex_terminal_env``."""

        codex_path = "/opt/codex/bin/codex"
        codex_cli_version: tuple[int, int, int] | None = None

        async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str]:
            return []

        def __init__(self) -> None:
            """:returns: None."""
            self.env = {"OPENAI_API_KEY": "sk-test"}
            self.codex_home = tmp_path / "unconfigured-codex-home"
            self.listen_url: str | None = None
            self.config_overrides: list[str] = []
            self.proc = SimpleNamespace(returncode=None)

        async def start(self) -> None:
            """:returns: None."""

        async def close(self) -> None:
            """Fail if the retried resume tears the app-server down."""
            raise AssertionError("a resume that succeeds on retry must keep the app-server")

    def _fake_build_codex_native_server(**kwargs: Any) -> _FakeCodexAppServer:
        """
        Build a fake app-server bound to the requested CODEX_HOME.

        :param kwargs: Keyword arguments passed by the runner helper.
        :returns: Fake app-server.
        """
        app_server = _FakeCodexAppServer()
        app_server.codex_home = kwargs["codex_home"]
        return app_server

    class _UnexpectedDiscoveryClient:
        """App-server client that must not connect on a known-thread resume."""

        def __init__(self, *, ws_url: str, client_name: str) -> None:
            """
            :param ws_url: App-server WebSocket URL.
            :param client_name: JSON-RPC client name.
            """
            self.ws_url = ws_url
            self.client_name = client_name

        async def connect(self) -> None:
            """Fail if the resume path falls back to a fresh thread."""
            raise AssertionError("resume path must not connect discovery client")

        async def close(self) -> None:
            """:returns: None."""

    resumes: list[dict[str, Any]] = []

    class _RefuseFirstResumeClient:
        """Preload client whose first ``thread/resume`` Codex refuses."""

        async def connect(self) -> None:
            """:returns: None."""

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            """
            Refuse the first resume with the parametrized error.

            :param method: JSON-RPC method, always ``"thread/resume"``.
            :param params: Resume params.
            :returns: Empty resume result after the first call.
            :raises CodexAppServerResponseError: On the first call.
            """
            assert method == "thread/resume"
            resumes.append(params)
            if len(resumes) == 1:
                raise codex_app_mod.CodexAppServerResponseError(
                    {**refusal, "message": refusal["message"].format(thread_id=thread_id)}
                )
            return {"result": {}}

        async def close(self) -> None:
            """:returns: None."""

    runs: list[_ForwarderRun] = []

    async def _parking_forward_known_thread(**kwargs: Any) -> None:
        """Park forever in place of the known-thread forwarder."""
        del kwargs
        run = _ForwarderRun(task=asyncio.current_task())
        runs.append(run)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            run.cancelled = True
            raise

    launched_args: list[list[str]] = []

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Captures the TUI argv instead of launching tmux."""

        async def launch_auxiliary_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Record the launch argv and return a terminal resource view."""
            del terminal_name, session_key, resource_role, parent_os_env
            launched_args.append(list(spec.args))
            return SessionResourceView(
                id="terminal_codex_main",
                type="terminal",
                session_id=session_id,
                name="Codex",
            )

    monkeypatch.setattr(
        codex_app_mod,
        "build_codex_native_server",
        _fake_build_codex_native_server,
    )
    monkeypatch.setattr(codex_app_mod, "CodexAppServerClient", _UnexpectedDiscoveryClient)
    monkeypatch.setattr(
        codex_app_mod, "client_for_transport", lambda *_args, **_kwargs: _RefuseFirstResumeClient()
    )
    monkeypatch.setattr(
        runner_app_mod, "_codex_forward_known_thread", _parking_forward_known_thread
    )

    agent_spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "codex-native", "model": "gpt-5-default"},
        ),
    )

    try:
        await runner_app_mod._auto_create_codex_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            agent_spec=agent_spec,
            server_client=_SnapshotServerClient(),  # type: ignore[arg-type]
        )
        await asyncio.sleep(0)

        assert [resume["threadId"] for resume in resumes] == [thread_id, thread_id]
        current_provider = refusal.get("data", {}).get("currentModelProvider")
        if current_provider is None:
            assert resumes[1] == resumes[0]
        else:
            assert resumes[1] == {**resumes[0], "modelProvider": current_provider}
            (rollout,) = codex_native_bridge.codex_home_for_bridge_dir(
                codex_native_bridge.bridge_dir_for_bridge_id(session_id)
            ).glob(f"sessions/**/rollout-*-{thread_id}.jsonl")
            session_meta = json.loads(rollout.read_text().splitlines()[0])["payload"]
            assert session_meta["model_provider"] == current_provider
        assert posted == [], "a resume that succeeds on retry must not post a reset notice"
        assert launched_args and thread_id in launched_args[0]
        assert len(runs) == 1 and runs[0].cancelled is False
    finally:
        runner_app_mod._AUTO_FORWARDER_TASKS.pop(session_id, None)
        runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id, None)
        await _drain_forwarder_runs(runs)


@pytest.mark.parametrize(
    ("resume_error_payload", "expected_error_substring"),
    [
        (
            {
                "code": -32603,
                "message": (
                    "failed to read thread: thread-store internal error: failed to "
                    "load thread history /codex-home/sessions/rollout.jsonl: "
                    "stream did not contain valid UTF-8"
                ),
            },
            "stream did not contain valid UTF-8",
        ),
        (
            {
                "code": -32600,
                "message": (
                    "invalid paginated history lineage for "
                    "019e96aa-0be2-7343-8d3b-6f914d60936d: "
                    "source rollout is not paginated"
                ),
            },
            "source rollout is not paginated",
        ),
        (
            {
                "code": -32600,
                "message": "no rollout found for thread id 019e96aa-0be2-7343-8d3b-6f914d60936d",
            },
            "no rollout found",
        ),
    ],
    ids=["thread_store_error", "unpaginated_lineage", "missing_rollout"],
)
async def test_auto_create_codex_terminal_unreadable_thread_starts_fresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    resume_error_payload: dict[str, Any],
    expected_error_substring: str,
) -> None:
    """
    A thread codex cannot read falls back to a fresh thread on the same app-server.

    Covers the permanent-mismatch shapes: the large-rollout incident
    (``-32603 failed to read thread … invalid UTF-8``), the paginated-lineage
    mismatch (``-32600 … source rollout is not paginated``), and a rollout the
    runner just wrote that codex still reports missing after retries. In each case
    re-raising fails every turn for good; the fallback must keep the app-server,
    take the fresh-thread path (discovery listener connected, TUI launched without
    the thread id, discovery forwarder) and log the Codex-side context it drops.

    :param tmp_path: Temporary directory for isolated bridge state.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param caplog: Log capture for the fallback warning.
    :param resume_error_payload: JSON-RPC error dict codex returns for the resume.
    :param expected_error_substring: Substring from the error that must appear in
        the reset notice surfaced into the session.
    """
    import omnigent.harnesses.codex_native.app_server as codex_app_mod
    import omnigent.runner.native.orchestration as orchestration_mod

    monkeypatch.setattr(orchestration_mod, "_CODEX_MISSING_ROLLOUT_RETRY_DELAYS_S", (0.0, 0.0))
    session_id = "c8e3d2f1bb225c63c8d3a2e4f5b6c7d8"
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936d"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

    posted: list[dict[str, Any]] = []

    class _SnapshotServerClient:
        """Server client whose snapshot carries a persisted resume thread."""

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            """
            Return the session snapshot / items consumed by the helper.

            :param url: Request path, e.g. ``"/v1/sessions/conv_..."``.
            :param kwargs: Request keyword arguments (ignored).
            :returns: HTTP 200 response carrying launch config or items.
            """
            del kwargs
            if url == f"/v1/sessions/{session_id}/items":
                return httpx.Response(
                    200,
                    json={"data": [], "has_more": False},
                    request=httpx.Request("GET", url),
                )
            return httpx.Response(
                200,
                json={"external_session_id": thread_id},
                request=httpx.Request("GET", url),
            )

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            """
            Record the notice the fallback posts and accept it.

            :param url: Request path, e.g. ``"/v1/sessions/conv_.../events"``.
            :param kwargs: Request keyword arguments (``json`` is the event body).
            :returns: HTTP 202 acknowledgement.
            """
            posted.append({"url": url, "json": kwargs.get("json")})
            return httpx.Response(
                202,
                json={"queued": False, "item_id": "notice_1"},
                request=httpx.Request("POST", url),
            )

    closed: list[str] = []

    class _FakeCodexAppServer:
        """Minimal app-server recording whether it was closed."""

        codex_path = "/opt/codex/bin/codex"
        codex_cli_version: tuple[int, int, int] | None = None

        async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str]:
            return []

        def __init__(self) -> None:
            """:returns: None."""
            self.env = {"OPENAI_API_KEY": "sk-test"}
            self.codex_home = tmp_path / "unconfigured-codex-home"
            self.listen_url: str | None = None
            self.config_overrides: list[str] = []

        async def start(self) -> None:
            """:returns: None."""

        async def close(self) -> None:
            """Record a teardown the fallback must not perform."""
            closed.append("closed")

    def _fake_build_codex_native_server(**kwargs: Any) -> _FakeCodexAppServer:
        """
        Build a fake app-server bound to the requested CODEX_HOME.

        :param kwargs: Keyword arguments passed by the runner helper.
        :returns: Fresh fake app-server.
        """
        app_server = _FakeCodexAppServer()
        app_server.codex_home = kwargs["codex_home"]
        return app_server

    connected: list[str] = []

    class _RecordingClient:
        """Event client recording the fresh-thread discovery connect."""

        def __init__(self, *, ws_url: str, client_name: str) -> None:
            """
            :param ws_url: App-server WebSocket URL.
            :param client_name: JSON-RPC client name.
            """
            self.ws_url = ws_url
            self.client_name = client_name

        async def connect(self) -> None:
            """Record the connect the fresh-thread path owes."""
            connected.append(self.client_name)

        async def close(self) -> None:
            """:returns: None."""

    async def _unreadable_preload(
        transport: str,
        loaded_thread_id: str,
        *,
        terminal_launch_args: list[str] | None = None,
        retain_client: bool = False,
        cwd: Path | None = None,
        model_provider: str | None = None,
        rollout_path: Path | None = None,
    ) -> None:
        """
        Refuse the resume with the parametrized error payload.

        :param transport: App-server transport URL (ignored).
        :param loaded_thread_id: Thread id passed to ``thread/resume`` (ignored).
        :raises CodexAppServerResponseError: Always, mirroring the app-server.
        """
        del transport, loaded_thread_id, terminal_launch_args
        raise codex_app_mod.CodexAppServerResponseError(resume_error_payload)

    launched_args: list[list[str]] = []

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Captures the TUI argv instead of launching tmux."""

        async def launch_auxiliary_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Record the launch argv and return a terminal resource view."""
            del terminal_name, session_key, resource_role, parent_os_env
            launched_args.append(list(spec.args))
            return SessionResourceView(
                id="terminal_codex_main",
                type="terminal",
                session_id=session_id,
                name="Codex",
            )

    runs: list[_ForwarderRun] = []

    async def _parking_discover_thread(**kwargs: Any) -> None:
        """Park forever in place of the fresh-thread discovery forwarder."""
        del kwargs
        run = _ForwarderRun(task=asyncio.current_task())
        runs.append(run)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            run.cancelled = True
            raise

    async def _unexpected_known_thread(**kwargs: Any) -> None:
        """Fail if the unreadable thread is still forwarded as known."""
        del kwargs
        raise AssertionError("an unreadable thread must not be forwarded as a known thread")

    monkeypatch.setattr(
        codex_app_mod,
        "build_codex_native_server",
        _fake_build_codex_native_server,
    )
    monkeypatch.setattr(codex_app_mod, "CodexAppServerClient", _RecordingClient)
    monkeypatch.setattr(codex_app_mod, "preload_codex_thread_for_resume", _unreadable_preload)
    monkeypatch.setattr(
        runner_app_mod, "_codex_discover_thread_and_forward", _parking_discover_thread
    )
    monkeypatch.setattr(runner_app_mod, "_codex_forward_known_thread", _unexpected_known_thread)

    agent_spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "codex-native", "model": "gpt-5-default"},
        ),
    )

    try:
        with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
            await runner_app_mod._auto_create_codex_terminal(
                session_id,
                _FakeResourceRegistry(),  # type: ignore[arg-type]
                lambda _sid, _evt: None,
                agent_spec=agent_spec,
                server_client=_SnapshotServerClient(),  # type: ignore[arg-type]
            )
        await asyncio.sleep(0)

        assert closed == [], "the fallback must keep the app-server for the fresh thread"
        assert [p["url"] for p in posted] == [f"/v1/sessions/{session_id}/events"], (
            "the fallback must surface exactly one notice into the session"
        )
        notice = posted[0]["json"]
        assert notice["type"] == "external_conversation_item"
        assert notice["data"]["item_type"] == "error"
        assert notice["data"]["item_data"]["code"] == "codex_thread_reset"
        assert notice["data"]["item_data"]["level"] == "info"
        # The body names codex as the source and quotes its own error text.
        assert "Codex could not load" in notice["data"]["item_data"]["message"]
        assert expected_error_substring in notice["data"]["item_data"]["message"]
        assert connected == ["omnigent-codex-native-auto"], (
            "the fresh-thread path must connect the discovery listener"
        )
        assert launched_args and thread_id not in launched_args[0], (
            f"the TUI must not resume the unreadable thread: argv={launched_args}"
        )
        assert len(runs) == 1 and runs[0].cancelled is False, (
            "exactly one live discovery forwarder must mirror the fresh thread"
        )
        assert any(
            thread_id in record.getMessage() and "starting a fresh thread" in record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
        ), "dropping the Codex-side context must leave a warning naming the thread"
    finally:
        runner_app_mod._AUTO_FORWARDER_TASKS.pop(session_id, None)
        runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id, None)
        await _drain_forwarder_runs(runs)

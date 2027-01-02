"""
Tests for ``omnigent.server.routes._host_worktree``.

Drives the create/remove worktree proxies with a fake host that
auto-replies to the outbound frames — verifies the request_id/future
plumbing, success unpacking, failure surfacing, and offline handling
without a live host process. Mirrors ``test_workspace_validation.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from omnigent.host.frames import (
    CAP_WORKTREE_CREATE_BUDGET,
    CAP_WORKTREE_REMOVE_IF_UNUSED,
    HostCreateWorktreeFrame,
    HostHelloFrame,
    HostListWorktreesFrame,
    HostRemoveWorktreeFrame,
    decode_host_frame,
)
from omnigent.host.git_worktree import WORKTREE_CREATE_BUDGET_S
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._host_worktree import (
    WorktreeHostUnavailableError,
    WorktreeProxyError,
    create_worktree_on_host,
    list_worktrees_on_host,
    remove_worktree_on_host,
)

pytestmark = pytest.mark.asyncio

_HOST_ID = "host_wt_test"


class _FakeWebSocket:
    """Minimal WebSocket stand-in capturing outbound frames."""

    def __init__(self) -> None:
        """Initialize with an empty outbound capture."""
        self.sent: list[str] = []

    async def send_text(self, data: str) -> None:
        """Capture an outbound frame.

        :param data: JSON-encoded frame text.
        """
        self.sent.append(data)


def _hello_frame(capabilities: list[str] | None = None) -> HostHelloFrame:
    """Construct a hello frame for registry registration.

    :param capabilities: Capability tokens the host advertises; ``None``
        for an older host that advertises none.
    :returns: Hello frame with default version + empty runners.
    """
    return HostHelloFrame(
        version="0.1.0-test",
        frame_protocol_version=1,
        name="wt-host",
        capabilities=capabilities or [],
    )


@pytest.fixture()
async def host_setup() -> AsyncIterator[HostRegistry]:
    """Register a host plus a background auto-replier for worktree frames.

    Tests set ``registry._create_reply_for_test`` /
    ``registry._remove_reply_for_test`` before calling the proxy; the
    drain task resolves the matching pending future with that reply,
    mimicking ``host_tunnel.py``'s receive loop.

    :returns: Async iterator yielding the registry.
    """
    registry = HostRegistry()
    ws = _FakeWebSocket()
    conn = registry.register(
        host_id=_HOST_ID,
        ws=ws,  # type: ignore[arg-type] — duck-typed
        hello=_hello_frame(),
        owner=None,
    )

    create_reply: dict[str, Any] = {}
    remove_reply: dict[str, Any] = {}
    # Frames the proxy sent, captured here (registry.send_text enqueues
    # to outbound_queue rather than ws.send_text, so we record from the
    # drain task instead of from the fake ws).
    sent_frames: list[Any] = []

    async def _drain() -> None:
        """Read outbound frames, record them, and resolve the future."""
        while True:
            frame_text = await conn.outbound_queue.get()
            if frame_text is None:
                return
            frame = decode_host_frame(frame_text.data)
            sent_frames.append(frame)
            if isinstance(frame, HostCreateWorktreeFrame):
                fut = conn.pending_create_worktrees.pop(frame.request_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(create_reply)
            elif isinstance(frame, HostRemoveWorktreeFrame):
                fut = conn.pending_remove_worktrees.pop(frame.request_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(remove_reply)

    drain_task = asyncio.create_task(_drain())
    registry._create_reply_for_test = create_reply  # type: ignore[attr-defined]
    registry._remove_reply_for_test = remove_reply  # type: ignore[attr-defined]
    registry._sent_frames_for_test = sent_frames  # type: ignore[attr-defined]

    try:
        yield registry
    finally:
        conn.outbound_queue.put_nowait(None)
        try:
            await asyncio.wait_for(drain_task, timeout=1.0)
        except TimeoutError:
            drain_task.cancel()


@pytest.mark.parametrize("workspace", [None, "/Users/alice/myrepo-worktrees/feature-login/web"])
async def test_create_worktree_success_returns_path_and_branch(
    host_setup: HostRegistry,
    workspace: str | None,
) -> None:
    """A successful host reply is unpacked into the worktree path + branch."""
    registry = host_setup
    registry._create_reply_for_test.update(  # type: ignore[attr-defined]
        {
            "status": "ok",
            "worktree_path": "/Users/alice/myrepo-worktrees/feature-login",
            "branch": "feature/login",
            "error": None,
        }
    )
    if workspace is not None:
        registry._create_reply_for_test["workspace"] = workspace  # type: ignore[attr-defined]
    conn = registry.get(_HOST_ID)
    assert conn is not None
    result = await create_worktree_on_host(
        host_registry=registry,
        host_conn=conn,
        repo_path="/Users/alice/myrepo",
        branch_name="feature/login",
        base_branch="main",
    )
    # Both fields must thread through; a regression in the result
    # routing or unpacking would drop one and break session create.
    assert result.worktree_path == "/Users/alice/myrepo-worktrees/feature-login"
    assert result.branch == "feature/login"
    assert result.workspace == workspace
    # The frame the proxy actually sent carries the request params.
    sent = registry._sent_frames_for_test[-1]  # type: ignore[attr-defined]
    assert isinstance(sent, HostCreateWorktreeFrame)
    assert sent.repo_path == "/Users/alice/myrepo"
    assert sent.branch_name == "feature/login"
    assert sent.base_branch == "main"
    assert sent.timeout_s == WORKTREE_CREATE_BUDGET_S


async def test_create_worktree_failure_surfaced(host_setup: HostRegistry) -> None:
    """A host ``status: failed`` reply raises with the host's error message."""
    registry = host_setup
    registry._create_reply_for_test.update(  # type: ignore[attr-defined]
        {
            "status": "failed",
            "worktree_path": None,
            "branch": None,
            "error": "not a git repository",
        }
    )
    conn = registry.get(_HOST_ID)
    assert conn is not None
    with pytest.raises(WorktreeProxyError) as exc:
        await create_worktree_on_host(
            host_registry=registry,
            host_conn=conn,
            repo_path="/tmp/plain",
            branch_name="x",
            base_branch=None,
        )
    # Silent treat-failure-as-success would persist a session with a
    # bogus workspace; the error must propagate.
    assert "not a git repository" in exc.value.message


async def test_create_worktree_incomplete_result_rejected(host_setup: HostRegistry) -> None:
    """An ``ok`` reply missing the worktree_path is rejected, not silently accepted."""
    registry = host_setup
    registry._create_reply_for_test.update(  # type: ignore[attr-defined]
        {"status": "ok", "worktree_path": None, "branch": None, "error": None}
    )
    conn = registry.get(_HOST_ID)
    assert conn is not None
    with pytest.raises(WorktreeProxyError) as exc:
        await create_worktree_on_host(
            host_registry=registry,
            host_conn=conn,
            repo_path="/repo",
            branch_name="x",
            base_branch=None,
        )
    assert "incomplete worktree result" in exc.value.message


async def test_remove_worktree_success(host_setup: HostRegistry) -> None:
    """A successful remove reply completes without raising and sends the flag."""
    registry = host_setup
    registry._remove_reply_for_test.update({"status": "ok", "error": None})  # type: ignore[attr-defined]
    conn = registry.get(_HOST_ID)
    assert conn is not None
    await remove_worktree_on_host(
        host_registry=registry,
        host_conn=conn,
        worktree_path="/Users/alice/myrepo-worktrees/feature-login",
        branch="feature/login",
        delete_branch=True,
    )
    sent = registry._sent_frames_for_test[-1]  # type: ignore[attr-defined]
    assert isinstance(sent, HostRemoveWorktreeFrame)
    # delete_branch must thread through unchanged — it controls whether
    # the branch is destroyed.
    assert sent.delete_branch is True
    assert sent.worktree_path == "/Users/alice/myrepo-worktrees/feature-login"
    assert sent.branch == "feature/login"


async def test_remove_worktree_failure_surfaced(host_setup: HostRegistry) -> None:
    """A host ``status: failed`` remove reply raises with the error."""
    registry = host_setup
    registry._remove_reply_for_test.update(  # type: ignore[attr-defined]
        {"status": "failed", "error": "worktree path does not exist"}
    )
    conn = registry.get(_HOST_ID)
    assert conn is not None
    with pytest.raises(WorktreeProxyError) as exc:
        await remove_worktree_on_host(
            host_registry=registry,
            host_conn=conn,
            worktree_path="/ghost",
            branch=None,
            delete_branch=False,
        )
    assert "worktree path does not exist" in exc.value.message


@pytest.mark.parametrize("advertised", [True, False])
async def test_remove_worktree_if_unused_requires_host_capability(
    host_setup: HostRegistry, advertised: bool
) -> None:
    """``if_unused`` is sent only to a host that honours it; an older host would force-remove."""
    registry = host_setup
    registry._remove_reply_for_test.update({"status": "ok", "error": None})  # type: ignore[attr-defined]
    conn = registry.get(_HOST_ID)
    assert conn is not None
    if advertised:
        conn.hello.capabilities.append(CAP_WORKTREE_REMOVE_IF_UNUSED)
    removal = remove_worktree_on_host(
        host_registry=registry,
        host_conn=conn,
        worktree_path="/Users/alice/myrepo-worktrees/feature-login",
        branch="feature/login",
        delete_branch=True,
        if_unused=True,
    )
    if advertised:
        await removal
        sent = registry._sent_frames_for_test[-1]  # type: ignore[attr-defined]
        assert isinstance(sent, HostRemoveWorktreeFrame)
        assert sent.if_unused is True
    else:
        with pytest.raises(WorktreeProxyError) as exc:
            await removal
        assert "only if it is unused" in exc.value.message
        assert registry._sent_frames_for_test == []  # type: ignore[attr-defined]


async def test_create_worktree_connection_lost_raises_unavailable(
    host_setup: HostRegistry,
) -> None:
    """A dropped host connection raises WorktreeHostUnavailableError.

    Distinct from a host-reported failure: send_text raises
    ConnectionError when the conn was replaced/deregistered, and the
    proxy must classify that as host-unavailable (mapped to 409 by the
    route), not a user-input WorktreeProxyError (400).
    """
    registry = host_setup
    conn = registry.get(_HOST_ID)
    assert conn is not None
    # Deregister so the registry no longer recognizes this conn ->
    # send_text raises ConnectionError on the next send.
    registry.deregister(_HOST_ID)

    with pytest.raises(WorktreeHostUnavailableError) as exc:
        await create_worktree_on_host(
            host_registry=registry,
            host_conn=conn,
            repo_path="/repo",
            branch_name="x",
            base_branch=None,
        )
    assert "connection lost" in exc.value.message
    # It IS a WorktreeProxyError subclass (so best-effort callers still
    # catch it) but the specific type drives the 409 mapping.
    assert isinstance(exc.value, WorktreeProxyError)


@pytest.mark.parametrize(
    ("capabilities", "expects_older_host_hint"),
    [(None, True), ([CAP_WORKTREE_CREATE_BUDGET], False)],
    ids=["legacy-host", "budgeted-host"],
)
async def test_create_worktree_timeout_raises_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    capabilities: list[str] | None,
    expects_older_host_hint: bool,
) -> None:
    """No host reply within the timeout raises WorktreeHostUnavailableError.

    Uses a host with no auto-replier so the pending future never
    resolves. Only the wait that host should get is tiny; the other is
    long enough that choosing it trips the outer guard. Only a host that
    does not advertise the create budget is told it may be outdated.
    """
    import omnigent.server.routes._host_worktree as hw_mod

    legacy = capabilities is None
    monkeypatch.setattr(hw_mod, "_WORKTREE_TIMEOUT_S", 0.05 if legacy else 30.0)
    monkeypatch.setattr(hw_mod, "_WORKTREE_CREATE_TIMEOUT_S", 30.0 if legacy else 0.05)
    registry = HostRegistry()
    registry.register(
        host_id="host_silent",
        ws=_FakeWebSocket(),  # type: ignore[arg-type] — duck-typed
        hello=_hello_frame(capabilities),
        owner=None,
    )
    conn = registry.get("host_silent")
    assert conn is not None

    with pytest.raises(WorktreeHostUnavailableError) as exc:
        await asyncio.wait_for(
            create_worktree_on_host(
                host_registry=registry,
                host_conn=conn,
                repo_path="/repo",
                branch_name="x",
                base_branch=None,
            ),
            timeout=5.0,
        )
    assert "did not respond" in exc.value.message
    assert ("older version" in exc.value.message) is expects_older_host_hint


async def test_create_worktree_outwaits_a_checkout_longer_than_the_short_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Creation outwaits the host's whole budget; listing keeps the short bound.

    The fake host answers every frame only after the short bound has
    elapsed: the create still succeeds while the list times out.
    """
    import omnigent.server.routes._host_worktree as hw_mod

    # The server outwaits the host's whole budget by exactly its normal 150 s margin.
    assert hw_mod._WORKTREE_TIMEOUT_S == 150.0
    assert hw_mod._WORKTREE_CREATE_TIMEOUT_S == WORKTREE_CREATE_BUDGET_S + 150.0
    monkeypatch.setattr(hw_mod, "_WORKTREE_TIMEOUT_S", 0.05)

    registry = HostRegistry()
    registry.register(
        host_id="host_slow_checkout",
        ws=_FakeWebSocket(),  # type: ignore[arg-type] — duck-typed
        hello=_hello_frame([CAP_WORKTREE_CREATE_BUDGET]),
        owner=None,
    )
    conn = registry.get("host_slow_checkout")
    assert conn is not None

    async def _reply_late() -> None:
        """Answer each outbound frame only after the short bound elapses."""
        while True:
            frame_text = await conn.outbound_queue.get()
            if frame_text is None:
                return
            frame = decode_host_frame(frame_text.data)
            await asyncio.sleep(0.5)
            if isinstance(frame, HostCreateWorktreeFrame):
                fut = conn.pending_create_worktrees.pop(frame.request_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(
                        {
                            "status": "ok",
                            "worktree_path": "/repo-worktrees/slow",
                            "branch": "slow",
                            "error": None,
                        }
                    )
            elif isinstance(frame, HostListWorktreesFrame):
                fut = conn.pending_list_worktrees.pop(frame.request_id, None)
                if fut is not None and not fut.done():
                    fut.set_result({"status": "ok", "worktrees": [], "error": None})

    drain_task = asyncio.create_task(_reply_late())
    try:
        created = await asyncio.wait_for(
            create_worktree_on_host(
                host_registry=registry,
                host_conn=conn,
                repo_path="/repo",
                branch_name="slow",
                base_branch=None,
            ),
            timeout=10.0,
        )
        assert created.worktree_path == "/repo-worktrees/slow"

        with pytest.raises(WorktreeHostUnavailableError) as exc:
            await list_worktrees_on_host(
                host_registry=registry,
                host_conn=conn,
                repo_path="/repo",
            )
        assert "did not respond" in exc.value.message
    finally:
        conn.outbound_queue.put_nowait(None)
        try:
            await asyncio.wait_for(drain_task, timeout=1.0)
        except TimeoutError:
            drain_task.cancel()


async def test_create_worktree_fails_fast_when_host_disconnects_mid_request() -> None:
    """A dropped host fails an in-flight creation at once, not after the full bound."""
    registry = HostRegistry()
    registry.register(
        host_id="host_dropped",
        ws=_FakeWebSocket(),  # type: ignore[arg-type] — duck-typed
        hello=_hello_frame(),
        owner=None,
    )
    conn = registry.get("host_dropped")
    assert conn is not None

    create = asyncio.create_task(
        create_worktree_on_host(
            host_registry=registry,
            host_conn=conn,
            repo_path="/repo",
            branch_name="x",
            base_branch=None,
        )
    )
    # Wait until the proxy has registered its pending future, then drop
    # the host as if the tunnel died mid-request. Bail out if the create
    # task fails first so a setup error surfaces instead of hanging.
    while not conn.pending_create_worktrees and not create.done():
        await asyncio.sleep(0)
    registry.deregister("host_dropped")

    with pytest.raises(WorktreeHostUnavailableError) as exc:
        await asyncio.wait_for(create, timeout=5.0)
    assert "connection lost" in exc.value.message

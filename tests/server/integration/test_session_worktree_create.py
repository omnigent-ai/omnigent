"""
Integration tests for git worktree creation on ``POST /v1/sessions``.

Drives the JSON create path with a `git` block through the full app and
a fake host that auto-replies to the worktree control frames. Verifies
that the request's branch_name + base_branch reach the host's
``host.create_worktree`` frame, and that the created worktree path and
branch are persisted on the session. See designs/SESSION_GIT_WORKTREE.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.host.frames import (
    HOST_CAPABILITIES,
    HostCreateWorktreeFrame,
    HostHelloFrame,
    HostLaunchRunnerFrame,
    HostRemoveWorktreeFrame,
    HostStatFrame,
    decode_host_frame,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.host_registry import HostConnection
from omnigent.server.request_activity import SESSION_CREATED
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from tests.server._request_activity_capture import CapturedRecords
from tests.server._request_activity_capture import (
    request_activity_records as request_activity_records,
)
from tests.server.helpers import build_agent_bundle, create_test_agent

pytestmark = pytest.mark.asyncio

_HOST_ID = "2b8753b34a61b09af35a01136d40fadf"
_SOURCE_REPO = "/Users/alice/myrepo"


class _FakeWebSocket:
    """Minimal WebSocket stand-in (the registry only enqueues)."""

    async def send_text(self, data: str) -> None:
        """No-op send — frames flow through the outbound queue.

        :param data: JSON-encoded frame text (ignored).
        """


@dataclass
class _HostCapture:
    """
    Frames a fake host received during one ``POST /v1/sessions`` create.

    :param create: ``host.create_worktree`` frames received.
    :param remove: ``host.remove_worktree`` frames received (a non-empty
        list proves the create-rollback path fired).
    """

    create: list[HostCreateWorktreeFrame] = field(default_factory=list)
    remove: list[HostRemoveWorktreeFrame] = field(default_factory=list)
    launches: list[HostLaunchRunnerFrame] = field(default_factory=list)


# Factory yielded by the ``register_worktree_host`` fixture:
# register(*, create_status=, create_error=) -> _HostCapture.
RegisterHost = Callable[..., _HostCapture]


@pytest_asyncio.fixture()
async def register_worktree_host(
    app: FastAPI,
    db_uri: str,
) -> AsyncIterator[RegisterHost]:
    """Yield a factory that registers a fake host with a replying drain.

    The drain answers ``host.stat`` (so workspace validation passes) and
    ``host.create_worktree`` (capturing each frame). Every drain started
    during the test is poisoned and awaited at teardown, so no background
    task leaks into the next test's event loop (mirrors the cleanup in
    ``test_host_worktree.py``).

    :param app: App whose ``host_registry`` to register into.
    :param db_uri: DB URI so the ``host_id`` FK target row exists.
    :returns: Async iterator yielding a ``register`` factory. Its
        kwargs: ``create_status`` (``"ok"`` returns a worktree path,
        ``"failed"`` simulates a host git failure such as a bad base
        ref) and ``create_error`` (the failure message). Returns a
        ``_HostCapture`` whose ``.create`` / ``.remove`` lists accumulate
        the create- and remove-worktree frames the host received.
    """
    conns: list[HostConnection] = []

    def _register(
        *,
        create_status: str = "ok",
        create_error: str | None = None,
        workspace: str | None = None,
        capabilities: list[str] | None = None,
    ) -> _HostCapture:
        HostStore(db_uri).upsert_on_connect(_HOST_ID, "wt-host", RESERVED_USER_LOCAL)
        conn = app.state.host_registry.register(
            host_id=_HOST_ID,
            ws=_FakeWebSocket(),  # type: ignore[arg-type] — duck-typed
            hello=HostHelloFrame(
                version="0.1.0-test",
                frame_protocol_version=1,
                name="wt-host",
                capabilities=HOST_CAPABILITIES if capabilities is None else capabilities,
            ),
            owner=RESERVED_USER_LOCAL,
        )
        cap = _HostCapture()

        async def _drain() -> None:
            """Answer stat + create/remove-worktree frames; capture them."""
            while True:
                frame_text = await conn.outbound_queue.get()
                if frame_text is None:
                    return
                frame = decode_host_frame(frame_text.data)
                if isinstance(frame, HostStatFrame):
                    fut = conn.pending_stats.pop(frame.request_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(
                            {
                                "status": "ok",
                                "exists": True,
                                "type": "directory",
                                "canonical_path": frame.path,
                                "error": None,
                            }
                        )
                elif isinstance(frame, HostCreateWorktreeFrame):
                    cap.create.append(frame)
                    fut = conn.pending_create_worktrees.pop(frame.request_id, None)
                    if fut is not None and not fut.done():
                        if create_status == "ok":
                            dirname = frame.branch_name.replace("/", "-")
                            fut.set_result(
                                {
                                    "status": "ok",
                                    "worktree_path": f"{_SOURCE_REPO}-worktrees/{dirname}",
                                    "workspace": workspace,
                                    "branch": frame.branch_name,
                                    "error": None,
                                }
                            )
                        else:
                            fut.set_result(
                                {
                                    "status": "failed",
                                    "worktree_path": None,
                                    "branch": None,
                                    "error": create_error,
                                }
                            )
                elif isinstance(frame, HostRemoveWorktreeFrame):
                    cap.remove.append(frame)
                    fut = conn.pending_remove_worktrees.pop(frame.request_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result({"status": "ok", "error": None})
                elif isinstance(frame, HostLaunchRunnerFrame):
                    cap.launches.append(frame)
                    fut = conn.pending_launches.pop(frame.request_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result({"status": "launched", "error": None})

        conn._drain_task_for_test = asyncio.create_task(_drain())  # type: ignore[attr-defined]
        conns.append(conn)
        return cap

    yield _register

    # Poison each queue so the drain returns, then await/cancel it.
    for conn in conns:
        conn.outbound_queue.put_nowait(None)
        task = conn._drain_task_for_test  # type: ignore[attr-defined]
        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
            await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
        if not task.done():
            task.cancel()


async def _create_git_session(
    client: httpx.AsyncClient,
    agent_id: str,
    git: dict[str, Any],
    *,
    bundled: bool = False,
) -> httpx.Response:
    """POST a JSON or bundled session-create with a ``git`` block.

    :param client: The test HTTP client.
    :param agent_id: Agent to bind.
    :param git: The ``git`` block, e.g.
        ``{"branch_name": "feature/x", "base_branch": "main"}``.
    :returns: The raw create response.
    """
    metadata = {"host_id": _HOST_ID, "workspace": _SOURCE_REPO, "git": git}
    if bundled:
        response = await client.post(
            "/v1/sessions",
            data={"metadata": json.dumps(metadata)},
            files={
                "bundle": (
                    "agent.tar.gz",
                    build_agent_bundle("worktree-worker"),
                    "application/gzip",
                )
            },
        )
        assert response.status_code == 201, response.text
        return response
    return await client.post("/v1/sessions", json={"agent_id": agent_id, **metadata})


async def test_create_passes_branch_and_base_branch_to_host(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
) -> None:
    """The request's branch_name + base_branch reach host.create_worktree,
    and the resulting worktree path + branch are persisted on the session.

    Proves the server route threads ``git.base_branch`` through
    ``_create_session_worktree`` → ``create_worktree_on_host`` → the
    frame. If base_branch were dropped on the route, the captured
    frame's base_branch would be ``None`` and this fails.
    """
    cap = register_worktree_host()
    agent = await create_test_agent(client, name="wt-create-agent")

    resp = await _create_git_session(
        client, agent["id"], {"branch_name": "feature/login", "base_branch": "main"}
    )
    assert resp.status_code == 201, resp.text

    # The host received exactly one create-worktree frame carrying both
    # the new branch and the requested base ref.
    assert len(cap.create) == 1, f"expected one create_worktree frame, got {len(cap.create)}"
    frame = cap.create[0]
    assert frame.repo_path == _SOURCE_REPO
    assert frame.branch_name == "feature/login"
    assert frame.base_branch == "main"

    # The returned worktree path becomes the session workspace, and the
    # branch is persisted (drives sidebar display + delete cleanup).
    body = resp.json()
    assert body["git_branch"] == "feature/login"
    assert body["workspace"] == f"{_SOURCE_REPO}-worktrees/feature-login"


async def test_bundled_create_persists_server_created_worktree(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
    request_activity_records: CapturedRecords,
) -> None:
    cap = register_worktree_host()
    response = await client.post(
        "/v1/sessions",
        data={
            "metadata": json.dumps(
                {
                    "host_id": _HOST_ID,
                    "workspace": _SOURCE_REPO,
                    "git": {"branch_name": "feature/bundled", "base_branch": "main"},
                }
            )
        },
        files={
            "bundle": (
                "agent.tar.gz",
                build_agent_bundle("bundled-worktree-agent"),
                "application/gzip",
            )
        },
    )

    assert response.status_code == 201, response.text
    assert len(cap.create) == 1
    assert cap.create[0].branch_name == "feature/bundled"
    session = SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["session_id"])
    assert session is not None
    assert session.workspace == f"{_SOURCE_REPO}-worktrees/feature-bundled"
    assert session.git_branch == "feature/bundled"
    (record,) = request_activity_records.named(SESSION_CREATED)
    assert (
        record["session.id"],
        record["omnigent.session.agent_source"],
        record["omnigent.host.type"],
        record["omnigent.session.has_host"],
        record["omnigent.session.has_git_workspace"],
    ) == (session.id, "bundled", "external", True, True)


async def test_create_without_base_branch_sends_none(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
) -> None:
    """Omitting base_branch sends ``None`` to the host (branch from HEAD).

    Pairs with the test above to pin both directions: a provided base
    threads through, an omitted one stays ``None`` so the host branches
    from the source repo's current HEAD.
    """
    cap = register_worktree_host()
    agent = await create_test_agent(client, name="wt-create-agent-2")

    resp = await _create_git_session(client, agent["id"], {"branch_name": "wip"})
    assert resp.status_code == 201, resp.text

    assert len(cap.create) == 1
    assert cap.create[0].branch_name == "wip"
    assert cap.create[0].base_branch is None


async def test_create_with_invalid_base_branch_fails_400(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
) -> None:
    """An invalid base branch fails the create with 400 INVALID_INPUT.

    The host rejects the bad base ref (``host.create_worktree`` →
    ``status: failed``); the server maps that to INVALID_INPUT (400),
    NOT 500 — it's user-correctable input — and surfaces the host's
    reason. Worktree creation fails before ``create_conversation``, so
    no session row is created (the response carries no session id).
    """
    register_worktree_host(
        create_status="failed",
        create_error="base branch does not exist: nope-not-a-branch",
    )
    agent = await create_test_agent(client, name="wt-bad-base-agent")

    resp = await _create_git_session(
        client,
        agent["id"],
        {"branch_name": "feature/x", "base_branch": "nope-not-a-branch"},
    )

    # 400 (not 500): a bad base ref is user input, not a server fault.
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"]["code"] == "invalid_input"
    # The host's reason is surfaced verbatim so the UI can show it.
    assert "base branch does not exist" in body["error"]["message"]


@pytest.mark.parametrize("select_registry", [False, True])
async def test_create_with_existing_worktree_persists_without_creating(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
    app: FastAPI,
    select_registry: bool,
) -> None:
    """Starting in an existing worktree persists its branch, creates nothing.

    ``git.existing_worktree`` binds the session straight to a
    pre-existing worktree directory: no create-worktree frame is sent
    to the host, and ``branch_name`` is persisted as ``git_branch`` so
    the sidebar shows it and the opt-in delete flow can offer to remove it.
    """
    cap = register_worktree_host()
    agent = await create_test_agent(client, name="wt-existing-agent")
    if select_registry:
        from omnigent.server.mcp_registry import McpRegistry, McpRegistryConfig, McpService

        app.state.mcp_registry = McpRegistry(
            McpRegistryConfig(
                services=[
                    McpService(
                        id="tracker",
                        title="Tracker",
                        url="https://example.test/mcp",
                        auth="none",
                        tools=["read_ticket"],
                    )
                ]
            ),
            None,
        )

    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "host_id": _HOST_ID,
            "workspace": _SOURCE_REPO,
            "git": {"branch_name": "feature/existing", "existing_worktree": True},
            **({"mcp_registry_services": ["tracker"]} if select_registry else {}),
        },
    )
    assert resp.status_code == 201, resp.text

    # No worktree was created — the host received no create frame.
    assert len(cap.create) == 0, f"expected no create_worktree frame, got {len(cap.create)}"

    # The existing worktree's branch is persisted; the workspace is the
    # supplied directory verbatim (no worktree-path rewrite).
    body = resp.json()
    assert body["agent_id"] == agent["id"]
    assert body["git_branch"] == "feature/existing"
    assert body["workspace"] == _SOURCE_REPO
    if select_registry:
        assert body["labels"]["omnigent.mcp_service.tracker"] == "1"
        selected = await client.get(f"/v1/sessions/{body['id']}/agent")
        assert selected.status_code == 200, selected.text
        assert selected.json()["mcp_servers"][0]["name"] == "tracker"
        assert selected.json()["mcp_servers"][0]["url"] is None


async def test_create_with_invalid_existing_worktree_branch_fails_400(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
) -> None:
    """An invalid bind-mode ``branch_name`` fails the create with 400.

    The host never runs git for this path, so the server is the only
    gate on the name; a malformed branch is user-correctable input and
    maps to INVALID_INPUT (400), not 500.
    """
    register_worktree_host()
    agent = await create_test_agent(client, name="wt-existing-bad-agent")

    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "host_id": _HOST_ID,
            "workspace": _SOURCE_REPO,
            "git": {"branch_name": "bad..branch", "existing_worktree": True},
        },
    )

    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"]["code"] == "invalid_input"
    # The failed create returned an error, not a session.
    assert "id" not in body


@pytest.mark.parametrize("bundled", [False, True])
async def test_create_failure_never_removes_existing_worktree(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    bundled: bool,
) -> None:
    """A create_conversation failure must NOT destroy the user's worktree.

    Regression: the ``existing_worktree`` bind path sets ``git_branch``
    for a *pre-existing* worktree without Omnigent creating one. The
    create-rollback (``git worktree remove --force`` + ``git branch -D``)
    is gated on Omnigent having created a worktree, NOT on ``git_branch``
    being set — otherwise a persistence failure would force-remove the
    user's own worktree and delete their branch. Assert no remove frame
    is sent when ``create_conversation`` raises on this path.
    """
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    cap = register_worktree_host()
    agent = await create_test_agent(client, name="wt-no-destroy-agent")

    # Force the persistence step to fail after the bind path has already
    # set git_branch — the exact window the rollback guards. Patch the class
    # method (the store is a thin, stateless db_uri wrapper, and the route
    # uses its own instance) so the failure hits regardless of which
    # instance the router closed over.
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated create_conversation failure")

    monkeypatch.setattr(
        SqlAlchemyConversationStore,
        "create_conversation",
        _boom,
    )

    # The in-process ASGI transport re-raises unhandled server errors, so
    # the simulated failure surfaces here rather than as a 500 response.
    # Either way the create failed; what matters is the side effect below.
    with pytest.raises(RuntimeError, match="simulated create_conversation failure"):
        await _create_git_session(
            client,
            agent["id"],
            {"branch_name": "feature/existing", "existing_worktree": True},
            bundled=bundled,
        )

    # Critically, the user's worktree is left untouched: the create-rollback
    # did NOT fire, so no remove_worktree frame reached the host.
    assert cap.remove == [], (
        f"create-rollback force-removed the user's existing worktree: {cap.remove}"
    )


@pytest.mark.parametrize(
    "bundled,failure_stage",
    [
        (False, "persistence"),
        (True, "persistence"),
        (False, "profile"),
        (True, "profile"),
        (False, "snapshot"),
    ],
)
async def test_create_failure_rolls_back_omnigent_created_worktree(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    bundled: bool,
    failure_stage: str,
) -> None:
    """A create that fails DOES clean up an Omnigent-made worktree.

    The counterpart to the data-loss guard: when Omnigent creates the
    worktree (the ``git`` path) and persistence then fails, the orphan
    worktree it just made must be force-removed. Proves the narrowed
    rollback guard (gated on Omnigent having created a worktree) still
    fires for the case it is meant to clean up. A failure after the
    session was stored (its profile record, or the response snapshot)
    removes the session too, so no half-made session stays listed.
    """
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.sessions import routes_core
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    cap = register_worktree_host()
    agent = await create_test_agent(client, name="wt-rollback-agent")
    stored: list[str] = []

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated create_conversation failure")

    async def _boom_after_storing(_first: Any, session_id: str, *args: Any, **kwargs: Any) -> Any:
        stored.append(session_id)
        _boom()

    if failure_stage == "profile":
        monkeypatch.setattr(
            routes_core if bundled else orchestration, "record_profile", _boom_after_storing
        )
    elif failure_stage == "snapshot":
        monkeypatch.setattr(orchestration, "_get_session_snapshot", _boom_after_storing)
    else:
        monkeypatch.setattr(SqlAlchemyConversationStore, "create_conversation", _boom)

    with pytest.raises(RuntimeError, match="simulated create_conversation failure"):
        await _create_git_session(
            client, agent["id"], {"branch_name": "feature/orphan"}, bundled=bundled
        )

    # Omnigent created the worktree, so the rollback force-removed it: one
    # remove frame for the worktree it just made, deleting the branch too.
    assert len(cap.create) == 1, cap.create
    assert len(cap.remove) == 1, f"expected a create-rollback remove frame, got {cap.remove}"
    assert cap.remove[0].branch == "feature/orphan"
    assert cap.remove[0].delete_branch is True
    assert len(stored) == (0 if failure_stage == "persistence" else 1)
    store = SqlAlchemyConversationStore(db_uri)
    assert [store.get_conversation(session_id) for session_id in stored] == [None] * len(stored)


async def test_cancelled_child_create_whose_insert_fails_removes_its_worktree(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child create cancelled while its insert runs, which then fails, removes its worktree.

    The insert finishes in its thread after the cancellation, so its name clash never
    reaches the create's own error handling. The request's undo removes the worktree
    instead, and a second cancellation while it does so doesn't cut that short.
    """
    import threading

    from omnigent.server.routes._sessions import orchestration

    cap = register_worktree_host()
    agent = await create_test_agent(client, name="wt-cancelled-clash-agent")
    parent = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["id"]
    child = {"agent_id": agent["id"], "parent_session_id": parent_id, "title": "reviewer"}
    sibling = await client.post("/v1/sessions", json=child)
    assert sibling.status_code == 201, sibling.text
    inserting, inserted = threading.Event(), threading.Event()
    removing, removed = asyncio.Event(), asyncio.Event()
    create = SqlAlchemyConversationStore.create_conversation
    remove = orchestration._remove_session_worktree_best_effort

    def held_create(self: SqlAlchemyConversationStore, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("git_branch") == "feature/clash":
            inserting.set()
            assert inserted.wait(5)
        # The sibling holds the title, so the real insert fails with a name clash.
        return create(self, *args, **kwargs)

    async def held_remove(**kwargs: Any) -> None:
        removing.set()
        await removed.wait()
        await remove(**kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "create_conversation", held_create)
    monkeypatch.setattr(orchestration, "_remove_session_worktree_best_effort", held_remove)
    body = {
        **child,
        "host_id": _HOST_ID,
        "workspace": _SOURCE_REPO,
        "git": {"branch_name": "feature/clash"},
    }
    request = asyncio.create_task(client.post("/v1/sessions", json=body))
    try:
        assert await asyncio.to_thread(inserting.wait, 5)
        request.cancel()
        inserted.set()
        await asyncio.wait_for(removing.wait(), timeout=5)
        request.cancel()
        await asyncio.sleep(0.2)
        assert not request.done()
        removed.set()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        inserted.set()
        removed.set()
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)

    assert len(cap.create) == 1, cap.create
    assert [frame.branch for frame in cap.remove] == ["feature/clash"]
    children = SqlAlchemyConversationStore(db_uri).list_child_conversation_ids_by_parent(
        [parent_id]
    )
    assert children.get(parent_id) == [sibling.json()["id"]]


async def test_create_rollback_survives_a_file_cleanup_failure(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing file-metadata cleanup still lets the undo delete the session and worktree."""
    from omnigent.server.routes._sessions import orchestration
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    cap = register_worktree_host()
    agent = await create_test_agent(client, name="wt-file-cleanup-agent")
    stored: list[str] = []

    async def _failing_snapshot(_store: Any, session_id: str, *_: Any, **__: Any) -> Any:
        stored.append(session_id)
        raise RuntimeError("simulated snapshot failure")

    def _failing_file_cleanup(self: Any, session_id: str) -> Any:
        raise RuntimeError("simulated file cleanup failure")

    monkeypatch.setattr(orchestration, "_get_session_snapshot", _failing_snapshot)
    monkeypatch.setattr(SqlAlchemyFileStore, "delete_all_for_session", _failing_file_cleanup)

    # The create's own error reaches the caller, not the cleanup's.
    with pytest.raises(RuntimeError, match="simulated snapshot failure"):
        await _create_git_session(client, agent["id"], {"branch_name": "feature/files"})

    [session_id] = stored
    assert SqlAlchemyConversationStore(db_uri).get_conversation(session_id) is None
    assert len(cap.remove) == 1, cap.remove
    assert cap.remove[0].branch == "feature/files"


async def test_failed_create_clears_its_terminal_pending_flag(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal-first create that fails after flagging its spin-up leaves no flag.

    The undo deletes the session, so a flag left set would stay cached for a session
    that no longer exists.
    """
    from omnigent._wrapper_labels import (
        CLAUDE_NATIVE_WRAPPER_VALUE,
        UI_MODE_LABEL_KEY,
        UI_MODE_TERMINAL_VALUE,
        WRAPPER_LABEL_KEY,
    )
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    register_worktree_host()
    agent = await create_test_agent(client, name="claude-native-ui")
    flagged: list[str] = []

    async def _failing_runner_lookup(session_id: str, *_: Any, **__: Any) -> Any:
        # The runner lookup runs just after the create flags the terminal spin-up.
        if sessions_module._session_terminal_pending_cache.get(session_id):
            flagged.append(session_id)
        raise RuntimeError("simulated runner lookup failure")

    monkeypatch.setattr(sessions_module, "_get_runner_client", _failing_runner_lookup)

    with pytest.raises(RuntimeError, match="simulated runner lookup failure"):
        await client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "host_id": _HOST_ID,
                "workspace": _SOURCE_REPO,
                "labels": {
                    UI_MODE_LABEL_KEY: UI_MODE_TERMINAL_VALUE,
                    WRAPPER_LABEL_KEY: CLAUDE_NATIVE_WRAPPER_VALUE,
                },
            },
        )

    [session_id] = flagged
    assert sessions_module._session_terminal_pending_cache.get(session_id) is None
    assert SqlAlchemyConversationStore(db_uri).get_conversation(session_id) is None


@pytest.mark.parametrize("bundled", [False, True])
async def test_create_failure_rollback_preserves_existing_branch(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    bundled: bool,
) -> None:
    """Create-rollback of an ``existing_branch`` recreate keeps the branch.

    The deleted-worktree recreate path checks out a branch that predates
    the request (it may carry unpushed commits). When persistence fails
    after the worktree was recreated, rollback still removes the
    directory but must NOT ``git branch -D`` the user's branch.
    """
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    cap = register_worktree_host()
    agent = await create_test_agent(client, name="wt-existing-branch-rollback-agent")

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated create_conversation failure")

    monkeypatch.setattr(
        SqlAlchemyConversationStore,
        "create_conversation",
        _boom,
    )

    with pytest.raises(RuntimeError, match="simulated create_conversation failure"):
        await _create_git_session(
            client,
            agent["id"],
            {"branch_name": "feature/kept", "existing_branch": True},
            bundled=bundled,
        )

    assert len(cap.create) == 1, cap.create
    assert cap.create[0].existing_branch is True
    assert len(cap.remove) == 1, f"expected a create-rollback remove frame, got {cap.remove}"
    assert cap.remove[0].branch == "feature/kept"
    assert cap.remove[0].delete_branch is False, (
        "rollback of an existing-branch recreate must preserve the user's "
        "pre-existing branch (unpushed commits would be lost)"
    )


async def test_create_preserves_selected_subdirectory(
    register_worktree_host: RegisterHost,
    client: httpx.AsyncClient,
) -> None:
    """Persist the relocated subdirectory returned by the host as the session workspace."""
    workspace = f"{_SOURCE_REPO}-worktrees/worktree-1234abcd/packages/app"
    cap = register_worktree_host(workspace=workspace)
    agent = await create_test_agent(client, name="subdirectory-agent")
    response = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "host_id": _HOST_ID,
            "workspace": f"{_SOURCE_REPO}/packages/app",
            "git": {"branch_name": "worktree-1234abcd"},
        },
    )
    assert response.status_code == 201, response.text
    assert cap.create[0].repo_path == f"{_SOURCE_REPO}/packages/app"
    assert response.json()["workspace"] == workspace
    detail = await client.get(f"/v1/sessions/{response.json()['id']}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["workspace"] == workspace
    from omnigent.server.routes._host_worktree import (
        WORKTREE_ROOT_LABEL_KEY,
        worktree_root_fingerprint,
    )

    assert detail.json()["labels"][WORKTREE_ROOT_LABEL_KEY] == worktree_root_fingerprint(
        f"{_SOURCE_REPO}-worktrees/worktree-1234abcd"
    )


@pytest.mark.parametrize(
    "label_key",
    ["omnigent.git.worktree_root_sha256", "omnigent.scheduled_task_worktree_source_sha256"],
)
async def test_create_rejects_forged_worktree_identity(
    client: httpx.AsyncClient,
    label_key: str,
) -> None:
    """Clients cannot redirect the server-owned cleanup identity."""

    agent = await create_test_agent(client, name="forged-root-agent")
    response = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "labels": {label_key: "forged"}},
    )
    assert response.status_code == 400, response.text


async def test_registry_create_persists_overrides_and_worktree_atomically(
    register_worktree_host, client, app, monkeypatch
):
    from omnigent.server.mcp_registry import McpRegistry, McpRegistryConfig, McpService
    from omnigent.server.routes._host_worktree import (
        WORKTREE_ROOT_LABEL_KEY,
        worktree_root_fingerprint,
    )
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    app.state.mcp_registry = McpRegistry(
        McpRegistryConfig(
            services=[
                McpService(
                    id="tracker",
                    title="Tracker",
                    url="https://example.test/mcp",
                    auth="none",
                    tools=["read_ticket"],
                )
            ]
        ),
        None,
    )
    cap = register_worktree_host()
    agent = await create_test_agent(client, name="registry-worktree-atomic")
    persisted = []
    original_create = SqlAlchemyConversationStore.create_conversation

    def capture(self, **kwargs):
        result = original_create(self, **kwargs)
        persisted.append((kwargs, self.get_conversation(result.id)))
        return result

    monkeypatch.setattr(SqlAlchemyConversationStore, "create_conversation", capture)
    overrides = {
        "cost_control_mode_override": "off",
        "subagent_routing_override": "off",
        "harness_override": "openai-agents",
    }
    response = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "host_id": _HOST_ID,
            "workspace": _SOURCE_REPO,
            "git": {"branch_name": "feature/registry"},
            "mcp_registry_services": ["tracker"],
            **overrides,
        },
    )
    assert response.status_code == 201, response.text
    assert len(cap.create) == len(persisted) == 1
    assert not cap.remove
    initial, stored = persisted[0]
    assert stored.id == response.json()["id"]
    workspace = f"{_SOURCE_REPO}-worktrees/feature-registry"
    for key, value in {
        "agent_id": agent["id"],
        "host_id": _HOST_ID,
        "workspace": workspace,
        "git_branch": "feature/registry",
        **overrides,
    }.items():
        assert initial[key] == value
        assert getattr(stored, key) == value
    assert initial["labels"] == stored.labels
    assert stored.labels["omnigent.mcp_service.tracker"] == "1"
    assert stored.labels[WORKTREE_ROOT_LABEL_KEY] == worktree_root_fingerprint(workspace)

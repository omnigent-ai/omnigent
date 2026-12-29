"""Unit tests for sub-agent terminal-status forward recovery.

Covers :func:`_recover_subagent_status_forward_via_parent`, the server-side
heal for the production hang where a native sub-agent child's ``runner_id``
goes stale after its runner is relaunched under a new id (only the parent is
rebound), so the child's terminal ``idle``/``failed`` forward 503s forever and
the parent never receives the child result.
"""

from __future__ import annotations

import json
import types
from typing import Any

import httpx
import pytest

from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes.sessions import (
    _recover_subagent_status_forward_via_parent,
    _RunnerForwardResult,
)
from omnigent.stores.conversation_store import ConversationNotFoundError


def _conv(
    conv_id: str,
    *,
    runner_id: str | None,
    parent_id: str | None = None,
    root_id: str | None = None,
    labels: dict[str, str] | None = None,
) -> Any:
    """Build a minimal conversation stand-in with the fields the helper reads."""
    return types.SimpleNamespace(
        id=conv_id,
        runner_id=runner_id,
        parent_conversation_id=parent_id,
        root_conversation_id=root_id or conv_id,
        labels=labels or {},
    )


class _FakeStore:
    """Records ``replace_runner_id`` calls and serves a fixed parent."""

    def __init__(self, parent: Any | None, *, raise_on_rebind: bool = False) -> None:
        self._parent = parent
        self._raise_on_rebind = raise_on_rebind
        self.rebinds: list[tuple[str, str]] = []

    def get_conversation(self, conversation_id: str) -> Any | None:
        if self._parent is not None and conversation_id == self._parent.id:
            return self._parent
        return None

    def replace_runner_id(self, conversation_id: str, runner_id: str) -> Any:
        if self._raise_on_rebind:
            # Simulate the child row being deleted between post_event reading
            # it and this heal (a mid-teardown race).
            raise ConversationNotFoundError(conversation_id)
        self.rebinds.append((conversation_id, runner_id))
        return _conv(conversation_id, runner_id=runner_id)


@pytest.fixture
def _patch_forward_and_wait(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """
    Stub ``_forward_session_change_to_runner`` and ``_wait_for_runner_client``.

    Returns a mutable dict the test tunes (``wait_returns`` / ``forward_result``)
    and reads back (``forwarded_with`` — the session id the retry forwarded to).
    """
    state: dict[str, Any] = {
        "wait_returns": object(),  # truthy "client" by default
        "forward_result": _RunnerForwardResult(status_code=202, body=""),
        "forwarded_with": [],
        "waited_for": [],
    }

    async def _fake_wait(session_id: str, *_a: Any, **_k: Any) -> Any:
        state["waited_for"].append(session_id)
        return state["wait_returns"]

    async def _fake_forward(session_id: str, *_a: Any, **_k: Any) -> Any:
        state["forwarded_with"].append(session_id)
        return state["forward_result"]

    monkeypatch.setattr(sessions_mod, "_wait_for_runner_client", _fake_wait)
    monkeypatch.setattr(sessions_mod, "_forward_session_change_to_runner", _fake_forward)
    return state


async def test_recover_rebinds_to_parent_runner_and_redelivers(
    _patch_forward_and_wait: dict[str, Any],
) -> None:
    """
    Stale child id heals to the parent's live runner and the forward re-lands.

    This is the core production fix: the child was pinned to ``runner_old``
    (now dead), the parent has since rebound to ``runner_new``. Recovery must
    rebind the child to ``runner_new`` and re-POST the terminal status THROUGH
    the child id (which now resolves to the live runner), returning the 202.
    """
    child = _conv("conv_child", runner_id="runner_old", parent_id="conv_parent")
    parent = _conv("conv_parent", runner_id="runner_new")
    store = _FakeStore(parent)

    result = await _recover_subagent_status_forward_via_parent(
        child,
        runner_router=None,
        tunnel_registry=object(),  # non-None → the wait path runs
        conversation_store=store,  # type: ignore[arg-type]
        forward_body={"type": "external_session_status", "data": {"status": "idle"}},
    )

    assert result is not None and result.status_code == 202
    # Child healed to the parent's current runner...
    assert store.rebinds == [("conv_child", "runner_new")]
    # ...and the retry forwarded through the (now-rebound) CHILD id.
    assert _patch_forward_and_wait["forwarded_with"] == ["conv_child"]
    assert _patch_forward_and_wait["waited_for"] == ["conv_parent"]


async def test_recover_never_rebinds_a_side_chat(
    _patch_forward_and_wait: dict[str, Any],
) -> None:
    """A side chat's ephemeral fork died with its runner, so it stays unbound."""
    child = _conv(
        "conv_child",
        runner_id="runner_old",
        parent_id="conv_parent",
        labels={"omnigent.codex_native.agent_nickname": "Side chat"},
    )
    store = _FakeStore(_conv("conv_parent", runner_id="runner_new"))

    result = await _recover_subagent_status_forward_via_parent(
        child,
        runner_router=None,
        tunnel_registry=object(),
        conversation_store=store,  # type: ignore[arg-type]
        forward_body={"type": "external_session_status", "data": {"status": "idle"}},
    )

    assert result is None
    assert store.rebinds == []
    assert _patch_forward_and_wait["forwarded_with"] == []


async def test_recover_gives_up_when_parent_runner_never_connects(
    _patch_forward_and_wait: dict[str, Any],
) -> None:
    """
    If the parent's runner tunnel never (re)connects, recovery returns None.

    The caller then fails the forward as before (a 503 the runner retries) —
    we must NOT rebind or forward against a runner we couldn't confirm live.
    """
    _patch_forward_and_wait["wait_returns"] = None  # tunnel never comes up
    child = _conv("conv_child", runner_id="runner_old", parent_id="conv_parent")
    store = _FakeStore(_conv("conv_parent", runner_id="runner_new"))

    result = await _recover_subagent_status_forward_via_parent(
        child,
        runner_router=None,
        tunnel_registry=object(),
        conversation_store=store,  # type: ignore[arg-type]
        forward_body={"type": "external_session_status", "data": {"status": "idle"}},
    )

    assert result is None
    assert store.rebinds == []
    assert _patch_forward_and_wait["forwarded_with"] == []


async def test_recover_no_parent_returns_none(
    _patch_forward_and_wait: dict[str, Any],
) -> None:
    """
    A child with no resolvable parent (root == self) cannot be recovered.

    Guards against a top-level session that was mislabeled, or a child whose
    root points at itself — neither has a distinct parent runner to heal to.
    """
    child = _conv("conv_orphan", runner_id="runner_old", parent_id=None, root_id="conv_orphan")
    store = _FakeStore(None)

    result = await _recover_subagent_status_forward_via_parent(
        child,
        runner_router=None,
        tunnel_registry=object(),
        conversation_store=store,  # type: ignore[arg-type]
        forward_body={"type": "external_session_status", "data": {"status": "idle"}},
    )

    assert result is None
    assert store.rebinds == []
    assert _patch_forward_and_wait["forwarded_with"] == []


async def test_recover_same_runner_skips_rebind_but_retries(
    _patch_forward_and_wait: dict[str, Any],
) -> None:
    """
    A transient gap (child and parent share the SAME live id) retries, no rebind.

    Here the runner reconnected under its stable id, so the child's binding is
    already correct — recovery should NOT issue a needless ``replace_runner_id``
    but should still re-forward after waiting out the reconnect gap.
    """
    child = _conv("conv_child", runner_id="runner_same", parent_id="conv_parent")
    store = _FakeStore(_conv("conv_parent", runner_id="runner_same"))

    result = await _recover_subagent_status_forward_via_parent(
        child,
        runner_router=None,
        tunnel_registry=object(),
        conversation_store=store,  # type: ignore[arg-type]
        forward_body={"type": "external_session_status", "data": {"status": "idle"}},
    )

    assert result is not None and result.status_code == 202
    assert store.rebinds == []  # same id → no rebind
    assert _patch_forward_and_wait["forwarded_with"] == ["conv_child"]


async def test_recover_deleted_child_race_degrades_to_none(
    _patch_forward_and_wait: dict[str, Any],
) -> None:
    """
    A child deleted mid-heal degrades to ``None`` (→ 503), never a 500.

    If the child row is removed between ``post_event`` reading it and the
    rebind, ``replace_runner_id`` raises ``ConversationNotFoundError``. Recovery
    is best-effort: it must swallow that benign race and return ``None`` so the
    caller falls through to the existing 503/no-op, not surface an unhandled
    500. (Polly review note on PR #1446.)
    """
    child = _conv("conv_child", runner_id="runner_old", parent_id="conv_parent")
    store = _FakeStore(_conv("conv_parent", runner_id="runner_new"), raise_on_rebind=True)

    result = await _recover_subagent_status_forward_via_parent(
        child,
        runner_router=None,
        tunnel_registry=object(),
        conversation_store=store,  # type: ignore[arg-type]
        forward_body={"type": "external_session_status", "data": {"status": "idle"}},
    )

    assert result is None
    assert store.rebinds == []
    # The deleted-child race short-circuits before any retry forward.
    assert _patch_forward_and_wait["forwarded_with"] == []


async def test_recover_falls_back_to_root_when_no_direct_parent(
    _patch_forward_and_wait: dict[str, Any],
) -> None:
    """
    When ``parent_conversation_id`` is unset, recovery resolves via ``root``.

    A child persisted without a direct parent pointer (older rows / codex
    nesting) still belongs to a root conversation whose runner is the live one.
    """
    child = _conv("conv_child", runner_id="runner_old", parent_id=None, root_id="conv_root")
    store = _FakeStore(_conv("conv_root", runner_id="runner_new"))

    result = await _recover_subagent_status_forward_via_parent(
        child,
        runner_router=None,
        tunnel_registry=object(),
        conversation_store=store,  # type: ignore[arg-type]
        forward_body={"type": "external_session_status", "data": {"status": "idle"}},
    )

    assert result is not None and result.status_code == 202
    assert store.rebinds == [("conv_child", "runner_new")]
    assert _patch_forward_and_wait["waited_for"] == ["conv_root"]


async def test_recover_real_body_retry_resolves_healed_runner() -> None:
    """
    End-to-end recovery body: the healed ``runner_id`` is what the retry resolves.

    Drives the REAL recovery path with NO stub of
    ``_forward_session_change_to_runner``. A fake router mirrors
    ``RunnerRouter``'s contract — it re-reads the conversation's current
    ``runner_id`` fresh on every resolve and only hands back a client for the
    live runner. This asserts the load-bearing invariant flagged in review:
    after ``replace_runner_id`` heals the child onto the parent's live runner,
    the retry's resolver picks the NEW runner and the forward lands (202) — i.e.
    healing the persisted binding genuinely repoints the retry, rather than
    resolving a stale in-memory id.
    """
    convs: dict[str, Any] = {
        "conv_parent": _conv("conv_parent", runner_id="R_live"),
        "conv_child": _conv("conv_child", runner_id="R_old", parent_id="conv_parent"),
    }
    rebinds: list[tuple[str, str]] = []

    class _Store:
        def get_conversation(self, conversation_id: str) -> Any | None:
            return convs.get(conversation_id)

        def replace_runner_id(self, conversation_id: str, runner_id: str) -> Any:
            rebinds.append((conversation_id, runner_id))
            prev = convs[conversation_id]
            convs[conversation_id] = _conv(
                conversation_id,
                runner_id=runner_id,
                parent_id=prev.parent_conversation_id,
                root_id=prev.root_conversation_id,
            )
            return convs[conversation_id]

    posted: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        posted.append(request.url.path)
        return httpx.Response(202)

    live_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), base_url="http://runner"
    )

    class _Router:
        """Re-reads the conv's CURRENT runner_id; resolves only the live one."""

        def client_for_session_resources(self, conversation_id: str) -> Any:
            runner_id = convs[conversation_id].runner_id
            if runner_id != "R_live":
                raise LookupError(f"runner {runner_id} offline")
            return types.SimpleNamespace(client=live_client)

        def runner_owner(self, _runner_id: str) -> str | None:
            # Registered without an owner (single-user), so the heal proceeds.
            return None

        def runner_is_online(self, _runner_id: str) -> bool:
            return True

    try:
        # tunnel_registry=None → skip the liveness wait and exercise the real
        # rebind + forward + resolver path.
        result = await _recover_subagent_status_forward_via_parent(
            convs["conv_child"],
            runner_router=_Router(),  # type: ignore[arg-type]
            tunnel_registry=None,
            conversation_store=_Store(),  # type: ignore[arg-type]
            forward_body={"type": "external_session_status", "data": {"status": "idle"}},
        )
    finally:
        await live_client.aclose()

    assert result is not None and result.status_code == 202
    # Child healed to the parent's live runner...
    assert rebinds == [("conv_child", "R_live")]
    # ...and the retry forwarded via the CHILD id, which the resolver — reading
    # the freshly healed runner_id — routed to the live runner.
    assert posted == ["/v1/sessions/conv_child/events"]


class _OwnershipStore:
    def __init__(
        self,
        conversations: list[Any],
        owners: dict[str, str],
        shares: dict[str, str] | None = None,
    ) -> None:
        self.conversations = {conversation.id: conversation for conversation in conversations}
        self.owners = owners
        self.shares = shares or {}
        self.rebinds: list[tuple[str, str]] = []

    def get_conversation(self, session_id: str) -> Any | None:
        return self.conversations.get(session_id)

    def get_session_owner(self, session_id: str, *, owner_only: bool = False) -> str | None:
        return self.owners.get(session_id) or (None if owner_only else self.shares.get(session_id))

    def list_conversations_by_runner_id(self, runner_id: str) -> list[Any]:
        return [conv for conv in self.conversations.values() if conv.runner_id == runner_id]

    def replace_runner_id(self, session_id: str, runner_id: str) -> Any:
        self.rebinds.append((session_id, runner_id))
        self.conversations[session_id].runner_id = runner_id
        return self.conversations[session_id]


def _owner_router(owner: str | None, *, online: bool = True) -> Any:
    return types.SimpleNamespace(
        runner_owner=lambda _runner_id: owner,
        runner_is_online=lambda _runner_id: online,
    )


@pytest.mark.parametrize(
    ("child_owner", "root_owner", "runner_owner", "online", "starting_runner", "allowed"),
    [
        ("editor", "owner", "owner", True, "old", False),
        ("owner", "owner", "owner", True, "old", True),
        (None, "owner", "owner", True, "old", True),
        (None, None, "owner", True, "old", False),
        (None, None, "owner", True, "live", True),
        ("owner", "owner", None, False, "old", False),
        (None, "owner", None, True, "old", True),
        (None, None, "local", True, "old", True),
        ("editor", "owner", "local", True, "old", False),
    ],
)
async def test_heal_runner_checks_session_owner(
    monkeypatch: pytest.MonkeyPatch,
    child_owner: str | None,
    root_owner: str | None,
    runner_owner: str | None,
    online: bool,
    starting_runner: str,
    allowed: bool,
) -> None:
    from omnigent.server.routes._sessions import orchestration

    parent = _conv("root", runner_id="live")
    child = _conv("child", runner_id=starting_runner, parent_id="root")
    owners = {key: owner for key, owner in (("root", root_owner), ("child", child_owner)) if owner}
    store = _OwnershipStore([parent, child], owners)
    client = object()

    async def wait(*_args: Any, **_kwargs: Any) -> Any:
        return client

    monkeypatch.setattr(orchestration, "_wait_for_runner_client", wait)
    result = await orchestration._heal_subagent_runner_binding_via_parent(
        child,
        _owner_router(runner_owner, online=online),
        object(),
        store,  # type: ignore[arg-type]
    )
    assert result is (client if allowed else None)
    assert store.rebinds == ([("child", "live")] if allowed and starting_runner != "live" else [])


async def test_heal_resolves_the_nearest_owner_in_a_nested_lineage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes._sessions import orchestration

    root = _conv("root", runner_id="live")
    parent = _conv("parent", runner_id=None, parent_id="root")
    child = _conv("child", runner_id="old", parent_id="parent", root_id="root")
    store = _OwnershipStore([root, parent, child], {"root": "owner", "parent": "editor"})

    async def wait(*_args: Any, **_kwargs: Any) -> Any:
        return object()

    monkeypatch.setattr(orchestration, "_wait_for_runner_client", wait)
    result = await orchestration._heal_subagent_runner_binding_via_parent(
        child,
        _owner_router("owner"),
        object(),
        store,  # type: ignore[arg-type]
    )
    assert result is None
    assert store.rebinds == []


async def test_heal_refuses_router_without_owner_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.server.routes._sessions import orchestration

    parent = _conv("root", runner_id="live")
    child = _conv("child", runner_id="old", parent_id="root")
    store = _OwnershipStore([parent, child], {"root": "owner"})

    async def wait(*_args: Any, **_kwargs: Any) -> Any:
        return object()

    monkeypatch.setattr(orchestration, "_wait_for_runner_client", wait)
    result = await orchestration._heal_subagent_runner_binding_via_parent(
        child,
        types.SimpleNamespace(),
        object(),
        store,  # type: ignore[arg-type]
    )
    assert result is None
    assert store.rebinds == []


async def test_offline_runner_inheritance_uses_the_launch_session_owner() -> None:
    from omnigent.server.routes._sessions import helpers

    root = _conv("root", runner_id="live")
    parent = _conv("parent", runner_id="live", parent_id="root")
    store = _OwnershipStore([root, parent], {"root": "owner", "parent": "editor"})
    router = _owner_router(None, online=False)
    for user, expected in (("owner", "live"), ("editor", None), (None, "live")):
        assert (
            await helpers._inheritable_parent_runner_id(
                parent,
                user_id=user,
                runner_router=router,
                conversation_store=store,  # type: ignore[arg-type]
            )
            == expected
        )
    del store.owners["root"]
    assert (
        await helpers._inheritable_parent_runner_id(
            parent,
            user_id="editor",
            runner_router=router,
            conversation_store=store,  # type: ignore[arg-type]
        )
        is None
    )
    assert (
        await helpers._inheritable_parent_runner_id(
            parent,
            user_id="editor",
            runner_router=_owner_router("editor"),
            conversation_store=store,  # type: ignore[arg-type]
        )
        == "live"
    )
    assert (
        await helpers._inheritable_parent_runner_id(
            parent,
            user_id="editor",
            runner_router=_owner_router("owner"),
            conversation_store=store,  # type: ignore[arg-type]
        )
        is None
    )
    assert (
        await helpers._inheritable_parent_runner_id(
            parent,
            user_id="editor",
            runner_router=None,
            conversation_store=store,  # type: ignore[arg-type]
        )
        == "live"
    )


def test_lineage_owner_is_bounded_and_fails_closed() -> None:
    from omnigent.server.routes._sessions import helpers

    root = _conv("root", runner_id="live")
    conversations = [root]
    parent_id = "root"
    for index in range(40):
        child = _conv(f"child-{index}", runner_id=None, parent_id=parent_id)
        conversations.append(child)
        parent_id = child.id
    store = _OwnershipStore(conversations, {"root": "owner"})
    assert helpers._lineage_session_owner(store, conversations[3]) == "owner"  # type: ignore[arg-type]
    assert helpers._lineage_session_owner(store, conversations[-1]) is None  # type: ignore[arg-type]
    conversations[-1].parent_conversation_id = conversations[-1].id
    assert helpers._lineage_session_owner(store, conversations[-1]) is None  # type: ignore[arg-type]


def test_runner_owner_uses_the_launch_session_and_not_colocated_children() -> None:
    from omnigent.server.app import _runner_owner_from_bound_sessions

    root = _conv("root", runner_id="live")
    child = _conv("child", runner_id="live", parent_id="root")
    separate = _conv("separate", runner_id="separate-runner", parent_id="root")
    store = _OwnershipStore(
        [child, separate, root], {"root": "owner", "child": "editor", "separate": "editor"}
    )
    assert _runner_owner_from_bound_sessions(store, "live") == "owner"
    assert _runner_owner_from_bound_sessions(store, "separate-runner") == "editor"
    store.owners.clear()
    store.shares.update({"root": "editor", "separate": "editor"})
    assert _runner_owner_from_bound_sessions(store, "live") == "editor"
    assert _runner_owner_from_bound_sessions(store, "separate-runner") is None


@pytest.mark.parametrize(
    ("parent_runner_answer", "kept_for_recovery"),
    [
        ({"status_code": 204}, False),
        (
            {
                "status_code": 503,
                "json": {
                    "error": "subagent_delivery_not_confirmed",
                    "reason": "missing_parent_inbox",
                },
            },
            False,
        ),
        (None, True),
    ],
)
@pytest.mark.parametrize("prior_dispatch", [None, "delivered", "undelivered"])
async def test_launch_failure_reaches_the_parent_when_the_child_runner_cannot(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    parent_runner_answer: dict[str, Any] | None,
    kept_for_recovery: bool,
    prior_dispatch: str | None,
) -> None:
    """A child that failed to launch tells its parent's runner, or keeps the result for it."""
    from omnigent.entities import ErrorData
    from omnigent.runner import subagent_work
    from omnigent.server.routes._sessions import orchestration
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
    store.set_runner_id(parent.id, "runner-parent")
    store.set_runner_id(child.id, "runner-child")
    if prior_dispatch is not None:
        labels = {subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: "subagent_prior"}
        if prior_dispatch == "delivered":
            labels[subagent_work.SUBAGENT_DELIVERED_ID_LABEL_KEY] = "subagent_prior"
        store.set_labels(child.id, labels)
    delivered: list[dict[str, Any]] = []

    def child_runner(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("child runner unreachable", request=request)

    def parent_runner(request: httpx.Request) -> httpx.Response:
        delivered.append(json.loads(request.content))
        if parent_runner_answer is None:
            raise httpx.ConnectError("parent runner unreachable", request=request)
        return httpx.Response(**parent_runner_answer)

    router = types.SimpleNamespace(runner_is_online=lambda runner_id: runner_id == "runner-parent")
    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(child_runner), base_url="http://child-runner"
        ) as child_client,
        httpx.AsyncClient(
            transport=httpx.MockTransport(parent_runner), base_url="http://parent-runner"
        ) as parent_client,
    ):

        async def resolve(session_id: str, *_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
            return parent_client if session_id == parent.id else child_client

        monkeypatch.setattr(sessions_mod, "_get_runner_client", resolve)
        await orchestration._forward_native_subagent_terminal_failure(
            child.id,
            store.get_conversation(child.id),
            ErrorData(source="execution", code="workspace_missing", message="Workspace gone."),
            router,
            store,
        )

    assert delivered == [
        {
            "type": "external_session_status",
            "data": {"status": "failed", "output": "Workspace gone."},
        }
    ]
    dispatch_id = subagent_work.undelivered_subagent_dispatch_id(
        store.get_conversation(child.id).labels
    )
    if prior_dispatch == "undelivered":
        assert dispatch_id == "subagent_prior"
    elif kept_for_recovery:
        assert dispatch_id is not None and dispatch_id != "subagent_prior"
    else:
        assert dispatch_id is None


@pytest.mark.parametrize(
    ("wrapper", "parent_readable", "kept_for_recovery"),
    [
        ("claude-code-native-ui-subagent", True, False),
        ("devin-native-ui-subagent", True, False),
        (None, False, True),
    ],
)
async def test_launch_failure_keeps_only_results_bound_for_a_parent_inbox(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    wrapper: str | None,
    parent_readable: bool,
    kept_for_recovery: bool,
) -> None:
    """A mirrored child gets no recovered result, and an unreadable parent does not raise."""
    from omnigent.entities import ErrorData
    from omnigent.harness_plugins import WRAPPER_LABEL_KEY
    from omnigent.runner import subagent_work
    from omnigent.server.routes._sessions import orchestration
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
    store.set_runner_id(parent.id, "runner-parent")
    store.set_runner_id(child.id, "runner-child")
    if wrapper is not None:
        store.set_labels(child.id, {WRAPPER_LABEL_KEY: wrapper})
    child_conv = store.get_conversation(child.id)
    if not parent_readable:
        read = store.get_conversation

        def get_conversation(conversation_id: str, **kwargs: Any) -> Any:
            if conversation_id == parent.id:
                raise RuntimeError("store unavailable")
            return read(conversation_id, **kwargs)

        monkeypatch.setattr(store, "get_conversation", get_conversation)
    parent_requests: list[httpx.Request] = []

    def runner(request: httpx.Request) -> httpx.Response:
        if request.url.host == "child-runner":
            raise httpx.ConnectError("child runner unreachable", request=request)
        parent_requests.append(request)
        return httpx.Response(204)

    router = types.SimpleNamespace(runner_is_online=lambda runner_id: runner_id == "runner-parent")
    transport = httpx.MockTransport(runner)
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://child-runner") as child_client,
        httpx.AsyncClient(transport=transport, base_url="http://parent-runner") as parent_client,
    ):

        async def resolve(session_id: str, *_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
            return parent_client if session_id == parent.id else child_client

        monkeypatch.setattr(sessions_mod, "_get_runner_client", resolve)
        await orchestration._forward_native_subagent_terminal_failure(
            child.id,
            child_conv,
            ErrorData(source="execution", code="workspace_missing", message="Workspace gone."),
            router,
            store,
        )

    assert parent_requests == []
    dispatch_id = subagent_work.undelivered_subagent_dispatch_id(
        store.get_conversation(child.id).labels
    )
    assert (dispatch_id is not None) is kept_for_recovery

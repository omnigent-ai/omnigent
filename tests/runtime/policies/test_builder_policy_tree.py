"""
``build_policy_engine`` reads full rows only for the conversation and its tree root.

Every check (``POST /policies/evaluate``, the MCP proxy, relayed tool calls) builds
an engine, and the build read the whole spawn tree as full rows, though it takes
labels, session state, the model override and the title only from the evaluated
conversation and its root, and from every other member only its place in the tree
and its usage. With a store that offers
:meth:`ConversationStore.list_spawn_tree_for_policy_page`, it now reads exactly
that. These tests check the engine is the one the full listing built, for the
policies that read the tree, and that a caller-gated store sees every read in the
caller's context.
"""

from __future__ import annotations

import asyncio
import contextvars
import threading
from typing import Any

import pytest

from omnigent.entities import Conversation
from omnigent.policies.schema import SESSION_COST_ASK_APPROVED_STATE_KEY
from omnigent.runtime.policies import builder
from omnigent.runtime.policies.builder import build_policy_engine
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.spec.types import (
    AgentSpec,
    FunctionPolicySpec,
    FunctionRef,
    GuardrailsSpec,
    LabelDef,
)
from omnigent.stores.conversation_store import PagedList, SpawnTreeUsage
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_COST = "omnigent.policies.builtins.cost"


class _FullRowsStore(SqlAlchemyConversationStore):
    """The store without the light read: the engine lists the tree's full rows."""

    def list_spawn_tree_for_policy_page(
        self,
        root_conversation_id: str,
        *,
        full_row_ids: frozenset[str],
        limit: int,
        after: str | None = None,
    ) -> PagedList[Conversation | SpawnTreeUsage] | None:
        return None


def _spec() -> AgentSpec:
    """Policies that read the tree: the session and sub-agent budgets, and labels."""
    return AgentSpec(
        spec_version=1,
        name="tree-agent",
        guardrails=GuardrailsSpec(
            labels={"tier": LabelDef(initial="free"), "seen": LabelDef()},
            policies=[
                FunctionPolicySpec(
                    name="session_budget",
                    on=None,
                    function=FunctionRef(
                        path=f"{_COST}.cost_budget", arguments={"max_cost_usd": 100.0}
                    ),
                ),
                FunctionPolicySpec(
                    name="subagent_budget",
                    on=None,
                    function=FunctionRef(
                        path=f"{_COST}.subagent_cost_budget", arguments={"max_cost_usd": 50.0}
                    ),
                ),
            ],
        ),
    )


def _grow_tree(store: SqlAlchemyConversationStore, children: int = 12) -> dict[str, str]:
    """A root, a child under it, a grandchild, siblings (one archived), all with spend.

    :returns: Ids by role: ``root``, ``child``, ``grandchild``.
    """
    root = store.create_conversation(labels={"tier": "pro"}, title="root")
    child = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=root.id,
        labels={"seen": "yes"},
        title="child",
        model_override="claude-opus-4",
    )
    grandchild = store.create_conversation(
        kind="sub_agent", parent_conversation_id=child.id, title="grandchild"
    )
    siblings = [
        store.create_conversation(kind="sub_agent", parent_conversation_id=root.id)
        for _ in range(children)
    ]
    store.update_conversation(siblings[0].id, archived=True)
    store.set_session_state(root.id, {SESSION_COST_ASK_APPROVED_STATE_KEY: 12.5, "root_only": 1})
    store.set_session_state(child.id, {"child_key": "kept"})
    for i, conv in enumerate([root, child, grandchild, *siblings], start=1):
        store.set_session_usage(
            conv.id,
            {
                "total_cost_usd": i * 0.25,
                "input_tokens": i * 100,
                "by_model": {"claude-opus-4": {"total_cost_usd": i * 0.25}},
            },
        )
    return {"root": root.id, "child": child.id, "grandchild": grandchild.id}


def _engine_state(engine: PolicyEngine) -> dict[str, Any]:
    """Everything the engine took from the tree."""
    return {
        "labels": engine.labels,
        "session_state": engine.session_state,
        "usage": engine.usage,
        "subtree_usage": engine._subtree_usage,
        "model": engine.model,
        "title": engine.conversation_title,
        "policies": [p.spec.name for p in engine.policies],
    }


def _build(store: SqlAlchemyConversationStore, conversation_id: str) -> PolicyEngine:
    return build_policy_engine(
        spec=_spec(), conversation_id=conversation_id, conversation_store=store
    )


@pytest.mark.parametrize("role", ["root", "child", "grandchild"])
def test_light_read_builds_the_engine_the_full_rows_built(db_uri: str, role: str) -> None:
    """Labels, session state (own and the root's), both usage seeds, model and title."""
    store = SqlAlchemyConversationStore(db_uri)
    ids = _grow_tree(store)

    light = _engine_state(_build(store, ids[role]))
    full = _engine_state(_build(_FullRowsStore(db_uri), ids[role]))

    assert light == full
    # Not vacuous: the tree's spend and the root's approval reached the engine.
    assert light["usage"]["total_cost_usd"] > 0
    if role != "root":
        assert light["session_state"][SESSION_COST_ASK_APPROVED_STATE_KEY] == 12.5


def test_light_read_hydrates_only_the_conversation_and_its_root(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The full tree listing isn't made; two full rows are read, however big the tree."""
    store = SqlAlchemyConversationStore(db_uri)
    ids = _grow_tree(store, children=40)
    listed: list[dict[str, Any]] = []
    bulk_reads: list[set[str]] = []
    list_conversations = store.list_conversations
    get_conversations = store.get_conversations

    def spy_list(*args: Any, **kwargs: Any) -> PagedList[Conversation]:
        listed.append(kwargs)
        return list_conversations(*args, **kwargs)

    def spy_bulk(conversation_ids: list[str], **kwargs: Any) -> dict[str, Conversation]:
        bulk_reads.append(set(conversation_ids))
        return get_conversations(conversation_ids, **kwargs)

    monkeypatch.setattr(store, "list_conversations", spy_list)
    monkeypatch.setattr(store, "get_conversations", spy_bulk)

    _build(store, ids["grandchild"])

    assert not [k for k in listed if k.get("root_conversation_id")], listed
    # One bulk read of full rows, for the evaluated conversation and its root only.
    assert bulk_reads == [{ids["root"], ids["grandchild"]}], bulk_reads


def test_a_paged_light_read_builds_the_same_engine(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pages of two members still assemble the whole tree, as the full listing does."""
    store = SqlAlchemyConversationStore(db_uri)
    ids = _grow_tree(store, children=7)
    monkeypatch.setattr(builder, "_SUBTREE_USAGE_PAGE_SIZE", 2)

    light = _engine_state(_build(store, ids["child"]))
    full = _engine_state(_build(_FullRowsStore(db_uri), ids["child"]))

    assert light == full


class _DecliningStore(SqlAlchemyConversationStore):
    """Offers the light read, then declines it after the first page."""

    def __init__(self, db_uri: str) -> None:
        super().__init__(db_uri)
        self.pages = 0

    def list_spawn_tree_for_policy_page(
        self,
        root_conversation_id: str,
        *,
        full_row_ids: frozenset[str],
        limit: int,
        after: str | None = None,
    ) -> PagedList[Conversation | SpawnTreeUsage] | None:
        self.pages += 1
        if self.pages > 1:
            return None
        return super().list_spawn_tree_for_policy_page(
            root_conversation_id, full_row_ids=full_row_ids, limit=limit, after=after
        )


def test_a_store_declining_partway_falls_back_to_the_full_rows(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _DecliningStore(db_uri)
    ids = _grow_tree(store, children=5)
    monkeypatch.setattr(builder, "_SUBTREE_USAGE_PAGE_SIZE", 3)

    light = _engine_state(_build(store, ids["child"]))
    full = _engine_state(_build(_FullRowsStore(db_uri), ids["child"]))

    assert store.pages == 2
    assert light == full


# --- a caller-gated store -------------------------------------------------------

_caller: contextvars.ContextVar[str | None] = contextvars.ContextVar("caller", default=None)


class _CallerGatedStore(SqlAlchemyConversationStore):
    """Reads return only the members the current caller may see, as on MAS.

    The caller comes from the request context; a read without one (a thread that
    didn't carry the context over) fails, so a detached read can't pass silently.
    """

    def __init__(self, db_uri: str, visible: dict[str, set[str]], light: bool) -> None:
        super().__init__(db_uri)
        self.visible = visible
        self.light = light
        self.callers: list[str] = []

    def _seen(self) -> set[str]:
        caller = _caller.get()
        assert caller is not None, "store read outside the caller's request context"
        self.callers.append(caller)
        return self.visible[caller]

    def list_conversations(self, *args: Any, **kwargs: Any) -> PagedList[Conversation]:
        page = super().list_conversations(*args, **kwargs)
        seen = self._seen()
        data = [c for c in page.data if c.id in seen]
        return PagedList(
            data=data, first_id=page.first_id, last_id=page.last_id, has_more=page.has_more
        )

    def list_spawn_tree_for_policy_page(
        self,
        root_conversation_id: str,
        *,
        full_row_ids: frozenset[str],
        limit: int,
        after: str | None = None,
    ) -> PagedList[Conversation | SpawnTreeUsage] | None:
        if not self.light:
            return None
        page = super().list_spawn_tree_for_policy_page(
            root_conversation_id, full_row_ids=full_row_ids, limit=limit, after=after
        )
        assert page is not None
        seen = self._seen()
        data = [c for c in page.data if c.id in seen]
        return PagedList(
            data=data, first_id=page.first_id, last_id=page.last_id, has_more=page.has_more
        )

    def get_conversation(self, conversation_id: str, **kwargs: Any) -> Conversation | None:
        row = super().get_conversation(conversation_id, **kwargs)
        return row if row is not None and conversation_id in self._seen() else None


async def _build_as(
    caller: str, store: SqlAlchemyConversationStore, conversation_id: str
) -> PolicyEngine:
    """Build in a worker thread, as the routes do, under *caller*'s request context."""
    token = _caller.set(caller)
    try:
        return await asyncio.to_thread(_build, store, conversation_id)
    finally:
        _caller.reset(token)


async def test_a_caller_gated_store_reads_in_the_callers_context(db_uri: str) -> None:
    """Each caller's engine counts only what that caller may see, read in its context.

    Alice sees the whole tree; Bob sees the root, the child and the grandchild only.
    The light read gives each the engine the full listing gives them, and every
    read the build makes carries the caller.
    """
    seed = SqlAlchemyConversationStore(db_uri)
    ids = _grow_tree(seed, children=6)
    everyone = {
        c.id for c in seed.list_conversations(kind=None, include_archived=True, limit=100).data
    }
    visible = {"alice": everyone, "bob": {ids["root"], ids["child"], ids["grandchild"]}}

    engines: dict[tuple[str, bool], dict[str, Any]] = {}
    for caller in ("alice", "bob"):
        for light in (True, False):
            store = _CallerGatedStore(db_uri, visible, light)
            engines[(caller, light)] = _engine_state(await _build_as(caller, store, ids["child"]))
            assert store.callers and set(store.callers) == {caller}

    assert engines[("alice", True)] == engines[("alice", False)]
    assert engines[("bob", True)] == engines[("bob", False)]
    assert engines[("alice", True)]["usage"] != engines[("bob", True)]["usage"]


def test_the_caller_gated_double_refuses_a_detached_read(db_uri: str) -> None:
    """The double's own guard: a thread without the caller's context fails its read."""
    seed = SqlAlchemyConversationStore(db_uri)
    ids = _grow_tree(seed, children=1)
    store = _CallerGatedStore(db_uri, {"alice": set()}, light=True)
    failures: list[BaseException] = []

    def detached() -> None:
        try:
            _build(store, ids["child"])
        except AssertionError as exc:
            failures.append(exc)

    token = _caller.set("alice")
    try:
        thread = threading.Thread(target=detached)  # a plain thread copies no context
        thread.start()
        thread.join()
    finally:
        _caller.reset(token)

    assert failures and "outside the caller's request context" in str(failures[0])

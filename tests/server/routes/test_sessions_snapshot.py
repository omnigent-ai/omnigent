"""Tests for Sessions API snapshot item pagination."""

from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
import logging
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import StatementError

from omnigent.entities import Conversation, ConversationItem, MessageData, PagedList
from omnigent.host.frames import RUNNER_LOG_TAIL_HEADING
from omnigent.native.native_coding_agents import (
    CLAUDE_NATIVE_CODING_AGENT,
    CODEX_NATIVE_CODING_AGENT,
)
from omnigent.server.routes import sessions as _sessions_mod
from omnigent.server.routes._sessions.helpers import _truncate_error_message_label
from omnigent.server.routes._sessions.orchestration import _build_session_response
from omnigent.server.routes.sessions import (
    _LABEL_VALUE_MAX_LEN,
    SessionLiveness,
    _get_session_snapshot,
    _persist_session_status_error_labels,
    _publish_subtree_cost_to_ancestors,
    _truncate_label,
)
from omnigent.server.schemas import SessionResponse
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.stores.conversation_store import ConversationStore
from tests.budgets import budget


async def _drain_model_options(session_id: str) -> None:
    """Pump the loop until the background native model-options fetch lands.

    Runner model options are eventually consistent: the first
    snapshot returns ``[]`` and starts the runner query; a later snapshot
    serves the cache.
    """
    for _ in range(100):
        if session_id in _sessions_mod._model_options_cache:
            return
        await asyncio.sleep(0)


def test_model_options_wire_keeps_rows_without_display_name() -> None:
    """Provider rows may omit ``displayName`` — the UI falls back to ``id``.

    Codex ``model/list`` and OpenCode ``/api/model`` rows are
    provider-supplied; requiring ``displayName`` would blank the whole
    picker when one row lacks it.
    """
    options = _sessions_mod._model_options_from_wire([{"id": "opencode-go/glm-5.2"}])
    assert [option["id"] for option in options] == ["opencode-go/glm-5.2"]
    assert "displayName" not in options[0]


def test_model_options_wire_skips_malformed_rows_not_the_catalog() -> None:
    """One invalid row (or non-dict) is dropped; its siblings survive."""
    options = _sessions_mod._model_options_from_wire(
        [
            {"id": "opus", "displayName": "Opus 4.10"},
            {"displayName": "no id"},
            "not-a-dict",
            {"id": 42},
        ]
    )
    assert [option["id"] for option in options] == ["opus"]


def test_snapshot_metadata_resolvers_ignore_malformed_agent_ids() -> None:
    """A wrapped UUID bind error degrades optional snapshot metadata to unknown."""

    class _MalformedAgentStore:
        @staticmethod
        def get(agent_id: str) -> Any:
            raise StatementError(
                "invalid agent id",
                {"agent_id": agent_id},
                ValueError("expected a UUID"),
                False,
            )

    conv = Conversation(
        id="legacy_session",
        created_at=1,
        updated_at=1,
        root_conversation_id="legacy_session",
        agent_id="legacy_agent",
    )
    agent_store = _MalformedAgentStore()
    agent_cache = object()

    assert (
        _sessions_mod._resolve_llm_model(
            conv,
            agent_store=agent_store,
            agent_cache=agent_cache,
        )
        is None
    )
    assert (
        _sessions_mod._resolve_harness(
            conv,
            agent_store=agent_store,
            agent_cache=agent_cache,
        )
        is None
    )


@pytest.mark.parametrize(
    ("runner_id", "row_count", "local_count", "expected"),
    [
        pytest.param("runner_remote", 3, 1, 3, id="runner-bound-row-wins"),
        pytest.param(None, 3, 1, 1, id="unbound-local-wins"),
        pytest.param("runner_local", 1, 2, 2, id="local-count-wins"),
    ],
)
def test_session_snapshot_pending_elicitation_count_uses_replica_mirror(
    runner_id: str | None, row_count: int, local_count: int, expected: int
) -> None:
    """Only runner-bound snapshots use the persisted count as a cross-replica floor."""
    conversation = Conversation(
        id="conv_snapshot_count",
        created_at=1,
        updated_at=1,
        root_conversation_id="conv_snapshot_count",
        agent_id="ag_snapshot_count",
        runner_id=runner_id,
        pending_elicitation_count=row_count,
    )
    events = [{"elicitation_id": f"el_{index}"} for index in range(local_count)]

    response = _build_session_response(
        conversation,
        [],
        "running",
        pending_elicitation_events=events,
        harness=None,
    )

    assert response.pending_elicitations == events
    assert response.pending_elicitations_count == expected


@pytest.mark.asyncio
async def test_startup_input_snapshot_adds_receipt_diagnostic_metadata() -> None:
    """Durable queued and failed inputs expose time and peer id for metadata readers."""
    from omnigent.server.startup_inputs import ManagedStartupInputs

    session_id = "conv_snapshot_receipts"
    conversation = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="ag_snapshot_receipts",
    )
    queued = ConversationItem(
        id="item_queued",
        type="message",
        status="incomplete",
        response_id="resp_pending",
        created_at=123,
        data=MessageData(
            role="user",
            content=[
                {
                    "type": "input_text",
                    "text": (
                        '[Message from session conv_peer correlation_id="sample"]'
                        "\nprivate queued body"
                    ),
                }
            ],
        ),
    )
    failed = ConversationItem(
        id="item_failed",
        type="message",
        status="failed",
        response_id="resp_failed",
        created_at=124,
        data=MessageData(
            role="user",
            content=[
                {
                    "type": "input_text",
                    "text": "[Message from session conv_failed_source]\nprivate failed body",
                }
            ],
        ),
    )

    class _Store:
        @staticmethod
        def get_conversation(_session_id: str) -> Conversation:
            return conversation

        @staticmethod
        def pending_input_snapshot(
            _session_id: str, _startup_state: str | None
        ) -> tuple[list[ConversationItem], dict[str, tuple[list[str], list[str]]]]:
            return [queued, failed], {failed.id: ([], [])}

    startup = ManagedStartupInputs.__new__(ManagedStartupInputs)
    startup.conversations = _Store()  # type: ignore[assignment]
    pending, failed_entries = await startup.snapshot(session_id)

    assert pending[0]["created_at"] == 123
    assert pending[0]["source_session_id"] == "conv_peer"
    assert failed_entries[0]["created_at"] == 124
    assert failed_entries[0]["source_session_id"] == "conv_failed_source"


class _ConversationStore:
    """Minimal store that records ``list_items`` calls.

    :param items: Items returned by every ``list_items`` call.
    :param conversations: Optional explicit conversation graph keyed by id,
        used by the subtree-usage tests. When ``None`` (the default), a
        single childless conversation is synthesized per id — preserving the
        original single-session snapshot tests, which have no spawn tree.
    """

    create_background_task = ConversationStore.create_background_task

    def __init__(
        self,
        items: list[ConversationItem],
        conversations: dict[str, Conversation] | None = None,
    ) -> None:
        self.items = items
        self.list_items_calls: list[dict[str, object]] = []
        self._conversations = conversations

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        if self._conversations is not None:
            return self._conversations.get(conversation_id)
        return Conversation(
            id=conversation_id,
            created_at=1,
            updated_at=1,
            root_conversation_id=conversation_id,
            agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        )

    def list_conversations(
        self,
        *,
        limit: int = 100,
        after: str | None = None,
        kind: str | None = "default",
        root_conversation_id: str | None = None,
        include_archived: bool = False,
    ) -> PagedList[Conversation]:
        """Return the spawn tree sharing ``root_conversation_id``.

        ``load_session_usage`` walks the tree via this method to sum a
        parent's subtree usage, and passes ``include_archived=True`` —
        archived conversations still hold spend. With an explicit graph, return every
        conversation sharing the root; otherwise synthesize the single
        childless conversation the legacy tests expect.
        """
        if self._conversations is not None:
            convs = [
                c
                for c in self._conversations.values()
                if c.root_conversation_id == root_conversation_id
            ]
        else:
            convs = [
                Conversation(
                    id=root_conversation_id or "",
                    created_at=1,
                    updated_at=1,
                    root_conversation_id=root_conversation_id or "",
                    agent_id="087b7cb7ac30abf4debfaa578d052ec6",
                )
            ]
        return PagedList(
            data=convs,
            first_id=convs[0].id if convs else None,
            last_id=convs[-1].id if convs else None,
            has_more=False,
        )

    def list_items(
        self,
        *,
        conversation_id: str,
        limit: int = 100,
        after: str | None = None,
        before: str | None = None,
        order: str = "asc",
        type: str | None = None,
    ) -> PagedList[ConversationItem]:
        self.list_items_calls.append(
            {
                "conversation_id": conversation_id,
                "limit": limit,
                "after": after,
                "before": before,
                "order": order,
                "type": type,
            }
        )
        return PagedList(
            data=self.items,
            first_id=self.items[0].id if self.items else None,
            last_id=self.items[-1].id if self.items else None,
            has_more=False,
        )


def _message_item(item_id: str, text: str) -> ConversationItem:
    return ConversationItem(
        id=item_id,
        type="message",
        status="completed",
        response_id=f"resp_{item_id}",
        created_at=1,
        data=MessageData(
            role="user",
            content=[{"type": "input_text", "text": text}],
        ),
    )


@pytest.mark.asyncio
async def test_session_snapshot_reads_latest_items_then_returns_chronological() -> None:
    """GET /sessions/{id} should not expose the store's oldest-page default."""
    # Model the store response for ``order=desc``: newest first.
    newest_first = [
        _message_item("item_105", "newest"),
        _message_item("item_104", "middle"),
        _message_item("item_103", "oldest in latest page"),
    ]
    conv_store = _ConversationStore(newest_first)

    snapshot = await _get_session_snapshot(conv_store, "e1f7c651c9f97fac088ea70ef633409d")  # type: ignore[arg-type]

    assert conv_store.list_items_calls == [
        {
            "conversation_id": "e1f7c651c9f97fac088ea70ef633409d",
            "limit": 100,
            "after": None,
            "before": None,
            "order": "desc",
            "type": None,
        }
    ]
    assert [item.id for item in snapshot.items] == ["item_103", "item_104", "item_105"]
    assert snapshot.agent_id == "087b7cb7ac30abf4debfaa578d052ec6"
    assert snapshot.status == "idle"


@pytest.mark.asyncio
async def test_session_snapshot_uses_child_spec_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Child snapshots expose their selected spec while parents keep the root spec.

    Each snapshot reads the agent row once, off the event loop, and reuses
    it for metadata and harness resolution.
    """
    child_spec = AgentSpec(
        spec_version=1,
        name="executor",
        executor=ExecutorSpec(
            config={"harness": "codex"},
            model="openai-codex/gpt-5.6-sol:medium",
            context_window=100_000,
        ),
    )
    parent_spec = AgentSpec(
        spec_version=1,
        name="advisor",
        executor=ExecutorSpec(
            config={"harness": "codex"},
            model="openai-codex/gpt-5.6-sol:high",
            context_window=200_000,
        ),
        sub_agents=[child_spec],
    )
    conversations = {
        "conv_parent": Conversation(
            id="conv_parent",
            created_at=1,
            updated_at=1,
            root_conversation_id="conv_parent",
            agent_id="ag_advisor",
        ),
        "conv_child": Conversation(
            id="conv_child",
            created_at=1,
            updated_at=1,
            root_conversation_id="conv_parent",
            parent_conversation_id="conv_parent",
            agent_id="ag_advisor",
            kind="sub_agent",
            sub_agent_name="executor",
        ),
    }
    conv_store = _ConversationStore([], conversations=conversations)
    event_loop_thread = threading.get_ident()
    cache_loads: list[bool] = []
    cache_loads_on_loop: list[bool] = []
    agent_reads_on_loop: list[bool] = []

    class _AgentStore:
        @staticmethod
        def get(agent_id: str) -> Any:
            assert agent_id == "ag_advisor"
            agent_reads_on_loop.append(threading.get_ident() == event_loop_thread)
            return type(
                "StoredAgent",
                (),
                {
                    "id": agent_id,
                    "name": "advisor-row",
                    "bundle_location": "bundle",
                    "session_id": None,
                    "operator_authored": True,
                },
            )()

    class _AgentCache:
        @staticmethod
        def load_spec(agent_id: str, bundle_location: str, *, expand_env: bool = False) -> Any:
            return _AgentCache.load(agent_id, bundle_location, expand_env=expand_env).spec

        @staticmethod
        def load(agent_id: str, bundle_location: str, *, expand_env: bool = False) -> Any:
            assert (agent_id, bundle_location) == ("ag_advisor", "bundle")
            cache_loads.append(expand_env)
            cache_loads_on_loop.append(threading.get_ident() == event_loop_thread)
            return type("LoadedAgent", (), {"spec": parent_spec})()

    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: None)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    parent = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "conv_parent",
        agent_store=_AgentStore(),  # type: ignore[arg-type]
        agent_cache=_AgentCache(),  # type: ignore[arg-type]
    )
    child = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "conv_child",
        agent_store=_AgentStore(),  # type: ignore[arg-type]
        agent_cache=_AgentCache(),  # type: ignore[arg-type]
    )

    assert parent.agent_name == "advisor"
    assert parent.llm_model == "openai-codex/gpt-5.6-sol:high"
    assert parent.context_window == 200_000
    assert parent.harness == "codex"
    assert child.agent_name == "executor"
    assert child.llm_model == "openai-codex/gpt-5.6-sol:medium"
    assert child.context_window == 100_000
    assert child.harness == "codex"
    assert cache_loads == [True, True, True, True]
    assert cache_loads_on_loop == [False, False, False, False]
    assert agent_reads_on_loop == [False, False]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spec_config", "harness_override", "expected_harness"),
    [
        pytest.param({"harness": "claude-sdk"}, "grok", "grok", id="grok-override"),
        pytest.param(
            {"harness": "acp", "acp_agent": {"name": "Grok Build", "command": "grok"}},
            None,
            "acp",
            id="spec-embedded-acp",
        ),
    ],
)
async def test_session_snapshot_does_not_claim_agent_model_for_own_auth_acp(
    monkeypatch: pytest.MonkeyPatch,
    spec_config: dict[str, Any],
    harness_override: str | None,
    expected_harness: str,
) -> None:
    """A self-authenticated ACP session must not inherit the spec's unrelated model pin.

    Both routes into own-auth ACP are covered: a Grok override on a provider-routed
    spec, and a spec whose own harness is the generic ACP wrap.
    """
    spec = AgentSpec(
        spec_version=1,
        name="polly",
        executor=ExecutorSpec(config=spec_config, model="claude-opus-5", context_window=1_000_000),
    )
    conv = Conversation(
        id="conv_acp",
        created_at=1,
        updated_at=1,
        root_conversation_id="conv_acp",
        agent_id="ag_polly",
        harness_override=harness_override,
    )
    store = _ConversationStore([], conversations={conv.id: conv})

    class _AgentStore:
        @staticmethod
        def get(agent_id: str) -> Any:
            return type(
                "StoredAgent",
                (),
                {
                    "id": agent_id,
                    "name": "polly",
                    "bundle_location": "bundle",
                    "session_id": None,
                    "operator_authored": False,
                },
            )()

    class _AgentCache:
        @staticmethod
        def load_spec(agent_id: str, bundle_location: str, *, expand_env: bool = False) -> Any:
            return _AgentCache.load(agent_id, bundle_location, expand_env=expand_env).spec

        @staticmethod
        def load(agent_id: str, bundle_location: str, *, expand_env: bool = False) -> Any:
            return type("LoadedAgent", (), {"spec": spec})()

    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: None)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    snapshot = await _get_session_snapshot(
        store,  # type: ignore[arg-type]
        conv.id,
        agent_store=_AgentStore(),  # type: ignore[arg-type]
        agent_cache=_AgentCache(),  # type: ignore[arg-type]
    )

    assert snapshot.harness == expected_harness
    assert snapshot.llm_model is None
    assert snapshot.context_window is None


@pytest.mark.asyncio
async def test_session_snapshot_unresolvable_sub_agent_warns_and_reports_parent(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A child session whose ``sub_agent_name`` no longer resolves in the
    parent bundle publishes the PARENT's identity, model and context window,
    and warns.

    Reporting the parent is long-standing: this path already retained the
    parent spec and published its name, model and context window on a miss.
    What the snapshot did not do was say so. The warning is the new part, and
    it is what makes this the same answer the runner-side consumers of
    ``_find_spec_by_name`` give across a separate process boundary.

    Both halves are asserted: the warning must be emitted AND the parent's
    values must be published — a silent fallback satisfies neither.

    :param monkeypatch: Pytest monkeypatch, used to stub runner lookups.
    :param caplog: Pytest log capture, used to confirm the unresolved
        sub-agent is reported rather than passed over in silence.
    """
    parent_spec = AgentSpec(
        spec_version=1,
        name="advisor",
        executor=ExecutorSpec(
            config={"harness": "codex"},
            model="openai-codex/gpt-5.6-sol:high",
            context_window=200_000,
        ),
        # No sub_agents: "executor" (recorded on the child conversation row)
        # cannot resolve — simulates a spec edit removing the sub-agent
        # after the child session was created.
    )
    conversations = {
        "conv_parent": Conversation(
            id="conv_parent",
            created_at=1,
            updated_at=1,
            root_conversation_id="conv_parent",
            agent_id="ag_advisor",
        ),
        "conv_child": Conversation(
            id="conv_child",
            created_at=1,
            updated_at=1,
            root_conversation_id="conv_parent",
            parent_conversation_id="conv_parent",
            agent_id="ag_advisor",
            kind="sub_agent",
            sub_agent_name="executor",
        ),
    }
    conv_store = _ConversationStore([], conversations=conversations)

    class _AgentStore:
        @staticmethod
        def get(agent_id: str) -> Any:
            assert agent_id == "ag_advisor"
            return type(
                "StoredAgent",
                (),
                {
                    "id": agent_id,
                    "name": "advisor-row",
                    "bundle_location": "bundle",
                    "session_id": None,
                    "operator_authored": True,
                },
            )()

    class _AgentCache:
        @staticmethod
        def load_spec(agent_id: str, bundle_location: str, *, expand_env: bool = False) -> Any:
            return _AgentCache.load(agent_id, bundle_location, expand_env=expand_env).spec

        @staticmethod
        def load(agent_id: str, bundle_location: str, *, expand_env: bool = True) -> Any:
            assert (agent_id, bundle_location) == ("ag_advisor", "bundle")
            return type("LoadedAgent", (), {"spec": parent_spec})()

    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: None)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    with caplog.at_level(logging.WARNING, logger="omnigent.server.routes._sessions.orchestration"):
        child = await _get_session_snapshot(
            conv_store,  # type: ignore[arg-type]
            "conv_child",
            agent_store=_AgentStore(),  # type: ignore[arg-type]
            agent_cache=_AgentCache(),  # type: ignore[arg-type]
        )

    assert "'executor'" in caplog.text and "did not resolve" in caplog.text, (
        f"The unresolved sub-agent must be warned about; got {caplog.text!r}."
    )
    # The PARENT spec is what the session actually runs on, so it is what the
    # snapshot reports: the spec's own name ("advisor"), not the agent ROW's
    # name ("advisor-row") and not the recorded child name ("executor").
    assert child.agent_name == "advisor"
    assert child.llm_model == "openai-codex/gpt-5.6-sol:high"
    assert child.context_window == 200_000


@pytest.mark.asyncio
async def test_session_snapshot_native_sub_agent_reports_parent_without_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A native sub-agent's CLI-chosen name never resolves in the parent spec.

    Claude Code names its Task sub-agents (``general-purpose``, ``Explore``) and
    Codex its spawned agents; the parent spec doesn't list them, so the parent's
    identity is the expected answer and is not worth a warning on every snapshot.
    """
    parent_spec = AgentSpec(
        spec_version=1,
        name="claude-native-ui",
        executor=ExecutorSpec(config={"harness": "claude-native"}, model="claude-sonnet"),
    )
    conversations = {
        "conv_parent": Conversation(
            id="conv_parent",
            created_at=1,
            updated_at=1,
            root_conversation_id="conv_parent",
            agent_id="ag_claude",
        ),
        "conv_child": Conversation(
            id="conv_child",
            created_at=1,
            updated_at=1,
            root_conversation_id="conv_parent",
            parent_conversation_id="conv_parent",
            agent_id="ag_claude",
            kind="sub_agent",
            sub_agent_name="general-purpose",
            labels={"omnigent.wrapper": "claude-code-native-ui-subagent"},
        ),
    }
    conv_store = _ConversationStore([], conversations=conversations)

    class _AgentStore:
        @staticmethod
        def get(agent_id: str) -> Any:
            return type(
                "StoredAgent",
                (),
                {
                    "id": agent_id,
                    "name": "claude-native-ui",
                    "bundle_location": "bundle",
                    "session_id": None,
                    "operator_authored": False,
                },
            )()

    class _AgentCache:
        @staticmethod
        def load_spec(agent_id: str, bundle_location: str, *, expand_env: bool = False) -> Any:
            return _AgentCache.load(agent_id, bundle_location, expand_env=expand_env).spec

        @staticmethod
        def load(agent_id: str, bundle_location: str, *, expand_env: bool = True) -> Any:
            return type("LoadedAgent", (), {"spec": parent_spec})()

    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: None)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    with caplog.at_level(logging.WARNING, logger="omnigent.server.routes._sessions.orchestration"):
        child = await _get_session_snapshot(
            conv_store,  # type: ignore[arg-type]
            "conv_child",
            agent_store=_AgentStore(),  # type: ignore[arg-type]
            agent_cache=_AgentCache(),  # type: ignore[arg-type]
        )

    assert "did not resolve" not in caplog.text
    assert child.agent_name == "claude-native-ui"
    assert child.labels.get("omnigent.ui") is None
    assert child.llm_model == "claude-sonnet"


@pytest.mark.asyncio
async def test_session_snapshot_populates_runner_online_from_session_lookup() -> None:
    """GET /sessions/{id} carries session-scoped runner + host liveness."""
    conv_store = _ConversationStore([_message_item("item_1", "hi")])
    lookup_calls: list[list[str]] = []

    def _liveness_lookup(session_ids: list[str]) -> dict[str, SessionLiveness]:
        """
        Return scripted liveness for the requested session ids.

        :param session_ids: Session ids to resolve, e.g.
            ``["1949523062921b6989466e2fc257925a"]``.
        :returns: Session-scoped split liveness by id.
        """
        lookup_calls.append(session_ids)
        return {
            "1949523062921b6989466e2fc257925a": SessionLiveness(
                runner_online=False, host_online=False
            )
        }

    snapshot = await _get_session_snapshot(
        conv_store,
        "1949523062921b6989466e2fc257925a",  # type: ignore[arg-type]
        liveness_lookup=_liveness_lookup,
    )

    assert lookup_calls == [["1949523062921b6989466e2fc257925a"]]
    assert snapshot.runner_online is False
    assert snapshot.host_online is False


class _JobTaggingExecutor(concurrent.futures.ThreadPoolExecutor):
    """Default executor that tags every submitted job with a sequence number."""

    def __init__(self) -> None:
        super().__init__(max_workers=1)
        self.current = threading.local()
        self._next_job = itertools.count()

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> concurrent.futures.Future[Any]:
        job = next(self._next_job)

        def run() -> Any:
            self.current.job = job
            return fn(*args, **kwargs)

        return super().submit(run)


@pytest.mark.asyncio
async def test_session_snapshot_reads_overlays_in_one_executor_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Liveness, usage and the resume-host read share one executor hop.

    Each ``asyncio.to_thread`` hop waits in the default executor's queue, so on
    a busy replica the snapshot's latency grows with its hop count.
    """
    from omnigent.server.routes._sessions import orchestration

    session_id = "1949523062921b6989466e2fc257925a"
    conv_store = _ConversationStore([_message_item("item_1", "hi")])
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    conv.host_id = "host_1"
    executor = _JobTaggingExecutor()
    jobs: dict[str, int] = {}

    def _liveness_lookup(session_ids: list[str]) -> dict[str, SessionLiveness]:
        jobs["liveness"] = executor.current.job
        return {session_id: SessionLiveness(runner_online=True, host_online=False)}

    class _HostStore:
        def get_host(self, host_id: str) -> object:
            jobs["host"] = executor.current.job
            return SimpleNamespace(id=host_id)

    real_usage = orchestration.load_session_usage

    def _usage(*args: Any, **kwargs: Any) -> Any:
        jobs["usage"] = executor.current.job
        return real_usage(*args, **kwargs)

    monkeypatch.setattr(orchestration, "load_session_usage", _usage)
    monkeypatch.setattr(orchestration, "host_resume_supported", lambda host, config: True)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(executor)
    try:
        snapshot = await _get_session_snapshot(
            conv_store,  # type: ignore[arg-type]
            session_id,
            conversation=conv,
            liveness_lookup=_liveness_lookup,
            host_store=_HostStore(),  # type: ignore[arg-type]
            sandbox_config=SimpleNamespace(),  # type: ignore[arg-type]
        )
    finally:
        loop.set_default_executor(concurrent.futures.ThreadPoolExecutor())
        executor.shutdown(wait=True)

    assert set(jobs) == {"liveness", "host", "usage"}
    assert len(set(jobs.values())) == 1
    assert snapshot.runner_online is True
    assert snapshot.host_online is False
    assert snapshot.host_resumable is True
    assert snapshot.usage_included is True


@pytest.mark.asyncio
async def test_session_snapshot_makes_one_hop_per_read_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The snapshot's reads take three executor hops, one per phase.

    The items page and the runner routing share the hop before the live-status
    probe; the agent row, its spec, the model and context window and the harness
    share the hop after it; the overlays take the last one.
    """
    from omnigent.server.routes._sessions import orchestration

    session_id = "1949523062921b6989466e2fc257925a"
    spec = AgentSpec(
        spec_version=1,
        name="assistant",
        executor=ExecutorSpec(config={"harness": "codex"}, model="gpt-4o", context_window=64_000),
    )
    executor = _JobTaggingExecutor()
    jobs: dict[str, int] = {}

    class _RecordingConversationStore(_ConversationStore):
        def list_items(self, **kwargs: Any) -> PagedList[ConversationItem]:
            jobs["items"] = executor.current.job
            return super().list_items(**kwargs)

    conv_store = _RecordingConversationStore([_message_item("item_1", "hi")])
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    conv.agent_id = "ag_assistant"

    class _Router:
        def client_for_session_resources(self, conversation_id: str, **kwargs: Any) -> Any:
            jobs["routing"] = executor.current.job
            raise LookupError("no runner bound")

    class _AgentStore:
        @staticmethod
        def get(agent_id: str) -> Any:
            jobs["agent"] = executor.current.job
            return SimpleNamespace(
                id=agent_id,
                name="assistant-row",
                bundle_location="bundle",
                session_id=None,
                operator_authored=False,
            )

    class _AgentCache:
        @staticmethod
        def load_spec(agent_id: str, bundle_location: str, *, expand_env: bool = False) -> Any:
            return spec

        @staticmethod
        def load(agent_id: str, bundle_location: str, *, expand_env: bool = False) -> Any:
            jobs["spec"] = executor.current.job
            return SimpleNamespace(spec=spec)

    real_model_and_window = orchestration._session_model_and_context_window
    real_resolve_harness = orchestration._resolve_harness

    def _model_and_window(*args: Any, **kwargs: Any) -> Any:
        jobs["model"] = executor.current.job
        return real_model_and_window(*args, **kwargs)

    def _resolve_harness(*args: Any, **kwargs: Any) -> Any:
        jobs["harness"] = executor.current.job
        return real_resolve_harness(*args, **kwargs)

    def _liveness_lookup(session_ids: list[str]) -> dict[str, SessionLiveness]:
        jobs["overlays"] = executor.current.job
        return {}

    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: None)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", _Router)
    monkeypatch.setattr(orchestration, "_session_model_and_context_window", _model_and_window)
    monkeypatch.setattr(orchestration, "_resolve_harness", _resolve_harness)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(executor)
    try:
        snapshot = await _get_session_snapshot(
            conv_store,  # type: ignore[arg-type]
            session_id,
            agent_store=_AgentStore(),  # type: ignore[arg-type]
            agent_cache=_AgentCache(),  # type: ignore[arg-type]
            conversation=conv,
            liveness_lookup=_liveness_lookup,
        )
        hops = next(executor._next_job)
    finally:
        loop.set_default_executor(concurrent.futures.ThreadPoolExecutor())
        executor.shutdown(wait=True)

    assert jobs["items"] == jobs["routing"]
    assert jobs["agent"] == jobs["spec"] == jobs["model"] == jobs["harness"]
    assert jobs["items"] < jobs["agent"] < jobs["overlays"]
    assert hops == 3
    assert [item.id for item in snapshot.items] == ["item_1"]
    assert snapshot.agent_name == "assistant"
    assert snapshot.llm_model == "gpt-4o"
    assert snapshot.context_window == 64_000
    assert snapshot.harness == "codex"


@pytest.mark.asyncio
async def test_session_snapshot_surfaces_runner_exit_report_as_failed() -> None:
    """A crashed runner's exit report surfaces as failed + last_task_error.

    This is the reload-durability leg: the live ``session.status:failed``
    push is gone by the time a page reloads, so the snapshot must read the
    cause from ``RunnerExitReports`` (keyed by the session's runner_id) and
    project it as ``status="failed"`` + ``last_task_error`` — exactly what
    the web's synthetic-error path renders. Without this, a reload after a
    runner crash shows no error.
    """
    from omnigent.server.host_registry import RunnerExitReports

    conv = Conversation(
        id="87876a3cec563d43c2430b633747c7b7",
        created_at=1,
        updated_at=1,
        root_conversation_id="87876a3cec563d43c2430b633747c7b7",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        runner_id="runner_dead",
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={"87876a3cec563d43c2430b633747c7b7": conv},
    )
    reports = RunnerExitReports()
    daemon_error = "runner process exited with code 1\n--- runner log tail ---\nboom"
    reports.record("runner_dead", daemon_error, owner=None)

    snapshot = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "87876a3cec563d43c2430b633747c7b7",
        runner_exit_reports=reports,
    )

    # Forced to failed by the exit report even though no task ran and the
    # status cache is empty (a fresh crash before any turn).
    assert snapshot.status == "failed"
    assert snapshot.last_task_error is not None
    assert snapshot.last_task_error["code"] == "runner_failed_to_start"
    # The daemon's full cause (incl. log tail) rides through verbatim.
    assert snapshot.last_task_error["message"] == daemon_error


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True], ids=["persisted", "cached"])
@pytest.mark.parametrize("live_status", ["failed", "running"])
async def test_session_snapshot_existing_failure_survives_runner_exit(
    monkeypatch: pytest.MonkeyPatch, cached: bool, live_status: str
) -> None:
    """A saved failure cause outlives the exit report; an interrupted turn still takes it."""
    from omnigent.server.host_registry import RunnerExitReports
    from omnigent.server.routes import sessions as sessions_module

    session_id = "30cc5cfcaab3427698d56838f8b636cd"
    original = {"code": "native_turn_error", "message": "Synthetic provider rejection"}
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        runner_id="runner_exit_after_failure",
        agent_id="synthetic-agent",
        live_status=None if cached else live_status,
        labels={
            "omnigent.last_task_error_code": original["code"],
            "omnigent.last_task_error_message": original["message"],
        },
    )
    store = _ConversationStore([], conversations={session_id: conv})
    _use_runner_client(monkeypatch, None)
    if cached:
        monkeypatch.setitem(sessions_module._session_status_cache, session_id, live_status)
    else:
        monkeypatch.delitem(sessions_module._session_status_cache, session_id, raising=False)
    reports = RunnerExitReports()
    reports.record(conv.runner_id, "Synthetic runner exit", owner=None)

    snapshot = await _get_session_snapshot(
        store,
        session_id,
        runner_exit_reports=reports,  # type: ignore[arg-type]
    )

    assert snapshot.status == "failed"
    assert snapshot.last_task_error == (
        original
        if live_status == "failed"
        else {"code": "runner_failed_to_start", "message": "Synthetic runner exit"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_matches", [True, False], ids=["same_runner", "replacement_runner"])
async def test_session_snapshot_scopes_existing_failure_to_owning_runner(
    monkeypatch: pytest.MonkeyPatch, owner_matches: bool
) -> None:
    """A failed cause owned by a prior runner yields to the current runner's exit.

    When a session is rebound to a new runner that then dies before connecting,
    the snapshot surfaces that runner's startup failure instead of the previous
    runner's stale cause; a cause owned by the current runner still survives.
    """
    from omnigent.server.host_registry import RunnerExitReports
    from omnigent.server.routes import sessions as sessions_module

    session_id = "4d9f2c1b7a0e4d5e8c1f2a3b4c5d6e7f"
    original = {"code": "native_turn_error", "message": "Synthetic provider rejection"}
    owner_runner = "runner_current" if owner_matches else "runner_previous"
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        runner_id="runner_current",
        agent_id="synthetic-agent",
        live_status="failed",
        labels={
            "omnigent.last_task_error_code": original["code"],
            "omnigent.last_task_error_message": original["message"],
            "omnigent.last_task_error_runner_id": owner_runner,
        },
    )
    store = _ConversationStore([], conversations={session_id: conv})
    _use_runner_client(monkeypatch, None)
    monkeypatch.delitem(sessions_module._session_status_cache, session_id, raising=False)
    reports = RunnerExitReports()
    reports.record("runner_current", "Synthetic runner exit", owner=None)

    snapshot = await _get_session_snapshot(
        store,
        session_id,
        runner_exit_reports=reports,  # type: ignore[arg-type]
    )

    assert snapshot.status == "failed"
    assert snapshot.last_task_error == (
        original
        if owner_matches
        else {"code": "runner_failed_to_start", "message": "Synthetic runner exit"}
    )


@pytest.mark.asyncio
async def test_session_snapshot_surfaces_status_error_labels_as_last_task_error() -> None:
    """
    A terminal/runtime failure captured from ``session.status`` survives reload.

    Required terminal boot failures can happen before any assistant transcript
    or runner-crash report exists. The live SSE carries ``error``, and the
    relay persists it as labels so a later snapshot can still render a useful
    failure banner instead of ``last_task_error=None``.
    """
    conv = Conversation(
        id="bb66c1adb93f9520bc882bcd05c838e2",
        created_at=1,
        updated_at=1,
        root_conversation_id="bb66c1adb93f9520bc882bcd05c838e2",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        labels={
            "omnigent.last_task_error_code": "required_terminal_exited",
            "omnigent.last_task_error_message": "Required terminal exited unexpectedly",
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={"bb66c1adb93f9520bc882bcd05c838e2": conv},
    )

    snapshot = await _get_session_snapshot(  # type: ignore[arg-type]
        conv_store,
        "bb66c1adb93f9520bc882bcd05c838e2",
    )

    assert snapshot.last_task_error == {
        "code": "required_terminal_exited",
        "message": "Required terminal exited unexpectedly",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "API Error: Request rejected (429) · REQUEST_LIMIT_EXCEEDED",
        'API Error: 429 {"error": {"code": "insufficient_quota"}}',
        "HTTP 429: billing_hard_limit_reached",
        "API Error: 429: Your credit balance is too low to access the API.",
    ],
)
@pytest.mark.parametrize(
    ("stored_code", "expected_code"),
    [
        ("native_turn_error", "rate_limit_exceeded"),
        ("codex_turn_error", "rate_limit_exceeded"),
        ("codex_reauth_required", "codex_reauth_required"),
    ],
)
async def test_session_snapshot_classifies_preexisting_native_rate_limit_errors(
    message: str,
    stored_code: str,
    expected_code: str,
) -> None:
    """Failures saved without a rate-limit code become retryable on reload."""
    session_id = "319c3d34a4ab4e6d983872bf898a19b4"
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        labels={
            "omnigent.last_task_error_code": stored_code,
            "omnigent.last_task_error_message": message,
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_rate_limit", message)],
        conversations={session_id: conv},
    )

    snapshot = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]

    assert snapshot.last_task_error == {"code": expected_code, "message": message}
    assert conv.labels["omnigent.last_task_error_code"] == stored_code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "expected_code"),
    [
        ('API Error: 499 {"error_code":"CANCELLED","message":""}', "transient_upstream_error"),
        (
            'API Error: 400 {"message":"Claude Code 2.1.217 does not support this model; '
            'version 2.1.280 or newer is required."}',
            "client_update_required",
        ),
        (
            "API Error: Sonnet 4 can't help with this. Start a new session to continue.",
            "content_policy_refusal",
        ),
        (
            "Output limit reached — the response exceeded the model’s maximum output "
            "length and was cut off. Ask for a shorter answer, or break the request "
            "into smaller pieces and continue step by step.",
            "output_limit_exceeded",
        ),
        (
            "Claude Code ended the turn with an API error (max_output_tokens).",
            "output_limit_exceeded",
        ),
    ],
)
async def test_session_snapshot_classifies_preexisting_generic_native_errors(
    message: str,
    expected_code: str,
) -> None:
    """Failures saved as generic native errors pick up the new codes on reload."""
    session_id = "7c1f0a52d3b94e6c8a5d2e9f4b6a1c30"
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        labels={
            "omnigent.last_task_error_code": "native_turn_error",
            "omnigent.last_task_error_message": message,
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_native_error", message)],
        conversations={session_id: conv},
    )

    snapshot = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]

    assert snapshot.last_task_error == {"code": expected_code, "message": message}
    assert conv.labels["omnigent.last_task_error_code"] == "native_turn_error"


@pytest.mark.asyncio
async def test_session_snapshot_no_exit_report_stays_unfailed() -> None:
    """A session whose runner has no exit report is not marked failed.

    Guards the override from firing for healthy/idle sessions — only a
    recorded crash for THIS session's runner should flip it.
    """
    from omnigent.server.host_registry import RunnerExitReports

    conv = Conversation(
        id="428fdbbaac5e190e6360103acc4fe6c5",
        created_at=1,
        updated_at=1,
        root_conversation_id="428fdbbaac5e190e6360103acc4fe6c5",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        runner_id="runner_live",
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={"428fdbbaac5e190e6360103acc4fe6c5": conv},
    )
    reports = RunnerExitReports()  # empty — no crash recorded

    snapshot = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "428fdbbaac5e190e6360103acc4fe6c5",
        runner_exit_reports=reports,
    )

    # No report for runner_live → no forced failure, no synthetic error.
    assert snapshot.status != "failed"
    assert snapshot.last_task_error is None


_RUNNER_EXIT_ERROR = "runner process exited with code 254"


async def _snapshot_after_runner_exit(
    monkeypatch: pytest.MonkeyPatch, *, live_status: str, connection_source: str = "replica"
) -> SessionResponse:
    """Snapshot a session whose runner connected to this server, then reported an exit.

    :param monkeypatch: Used to stamp the runner's liveness and to keep the
        snapshot from probing a leaked process-wide runner client.
    :param live_status: The session's persisted ``live_status``, e.g. ``"idle"``.
    :returns: The session snapshot read while the exit report is still held.
    """
    from omnigent.server import session_live_state
    from omnigent.server.host_registry import RunnerExitReports

    session_id = "2d7a5c9e1b3f4a6c8e0d1f2a3b4c5d6e"
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        runner_id="runner_ran",
        live_status=live_status,
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={session_id: conv},
    )
    _use_runner_client(monkeypatch, None)
    if connection_source == "replica":
        monkeypatch.setitem(session_live_state._last_liveness_stamp, "runner_ran", 1)
    else:
        monkeypatch.delitem(session_live_state._last_liveness_stamp, "runner_ran", raising=False)
    reports = RunnerExitReports()
    reports.record(
        "runner_ran",
        _RUNNER_EXIT_ERROR,
        owner=None,
        had_connected=True if connection_source == "host" else None,
    )

    return await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
        runner_exit_reports=reports,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("connection_source", ["replica", "host"])
async def test_session_snapshot_idle_session_of_connected_runner_ignores_exit_report(
    monkeypatch: pytest.MonkeyPatch,
    connection_source: str,
) -> None:
    """An idle session whose runner connected is not repainted failed by the exit report.

    When the host dies after its runner ran, ``_on_runner_exited`` leaves the
    idle session idle (no work was lost). The snapshot must agree while the
    report is held, instead of showing a crash banner on every reload.
    """
    snapshot = await _snapshot_after_runner_exit(
        monkeypatch, live_status="idle", connection_source=connection_source
    )

    assert snapshot.status == "idle"
    assert snapshot.last_task_error is None


@pytest.mark.asyncio
@pytest.mark.parametrize("live_status", ["running", "waiting", "failed"])
@pytest.mark.parametrize("connection_source", ["replica", "host"])
async def test_session_snapshot_exit_report_still_fails_non_idle_session_of_connected_runner(
    monkeypatch: pytest.MonkeyPatch, live_status: str, connection_source: str
) -> None:
    """A session caught mid-turn (or already failed) still surfaces the exit report.

    The host dying interrupts in-flight work, so the liveness stamp that spares
    an idle session must not hide the crash cause from these.
    """
    snapshot = await _snapshot_after_runner_exit(
        monkeypatch, live_status=live_status, connection_source=connection_source
    )

    assert snapshot.status == "failed"
    assert snapshot.last_task_error == {
        "code": "runner_process_crash",
        "message": _RUNNER_EXIT_ERROR,
    }


@pytest.mark.asyncio
async def test_session_snapshot_queries_runner_on_cache_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When _session_status_cache is empty, the snapshot should
    query the runner for live status."""
    from omnigent.server.routes import sessions as _mod

    _mod._session_status_cache.clear()

    # Fake runner client that returns status="running".
    class _FakeResponse:
        status_code = 200

        def json(self) -> dict[str, str]:
            return {"status": "running"}

    class _FakeRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            self.get_calls.append(url)
            return _FakeResponse()

    fake_client = _FakeRunnerClient()
    monkeypatch.setattr(
        "omnigent.runtime.get_runner_client",
        lambda: fake_client,
    )

    conv_store = _ConversationStore([_message_item("item_1", "hi")])
    snapshot = await _get_session_snapshot(
        conv_store,
        "cef2fb55a9d4841cff0b30b2826d91f1",  # type: ignore[arg-type]
    )

    # Runner was queried for this session's status.
    assert "/v1/sessions/cef2fb55a9d4841cff0b30b2826d91f1" in fake_client.get_calls[0]
    assert snapshot.status == "running"

    # Verify the cache is warm: a second call should NOT query the
    # runner again (proves the cache was populated).
    snapshot2 = await _get_session_snapshot(
        conv_store,
        "cef2fb55a9d4841cff0b30b2826d91f1",  # type: ignore[arg-type]
    )
    # Still "running" from the cached value.
    assert snapshot2.status == "running"
    # Status is server-cached, so only the FIRST snapshot queries the
    # runner for status; the second hits the cache.
    status_calls = fake_client.get_calls
    assert len(status_calls) == 1, (
        f"Expected 1 runner status GET (cache hit on second call), "
        f"got {len(status_calls)}. If 2, the cache "
        f"wasn't populated after the first query."
    )


class _HangingRunnerClient:
    """Fake runner whose status GET never answers, like a stalled runner behind a live tunnel."""

    def __init__(self) -> None:
        self.get_calls: list[str] = []

    async def get(self, url: str, timeout: float) -> Any:
        self.get_calls.append(url)
        await asyncio.Future()


class _NotFoundRunnerClient:
    """Fake runner that does not know the session."""

    def __init__(self) -> None:
        self.get_calls: list[str] = []

    async def get(self, url: str, timeout: float) -> Any:
        self.get_calls.append(url)
        return SimpleNamespace(status_code=404, json=lambda: {"error": "not_found"})


class _GatedRunnerClient:
    """Fake runner whose status GET blocks until released, so callers provably overlap."""

    def __init__(self, *, status: str = "running", status_code: int = 200) -> None:
        self.get_calls: list[str] = []
        self.arrived = asyncio.Event()
        self.release = asyncio.Event()
        self.status = status
        self.status_code = status_code

    async def get(self, url: str, timeout: float) -> Any:
        self.get_calls.append(url)
        self.arrived.set()
        await self.release.wait()
        return SimpleNamespace(status_code=self.status_code, json=lambda: {"status": self.status})


def _use_runner_client(monkeypatch: pytest.MonkeyPatch, runner_client: object) -> None:
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: runner_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_http_status", [200, 404])
@pytest.mark.parametrize(
    ("probed_status", "published_status"),
    [("running", "idle"), ("idle", "running"), ("idle", "waiting"), ("running", "failed")],
)
async def test_session_snapshot_preserves_status_published_during_probe(
    monkeypatch: pytest.MonkeyPatch,
    probed_status: str,
    published_status: str,
    probe_http_status: int,
) -> None:
    """A late status reply cannot undo a turn edge or make completed work fail on disconnect."""
    from omnigent.server.routes._sessions import helpers, orchestration

    session_id = "52970ab86e2a4eeaa9804421091d5002"
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        runner_id="runner_status_race",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
    )
    conv_store = _ConversationStore([], conversations={session_id: conv})
    _sessions_mod._session_status_cache.pop(session_id, None)
    _sessions_mod._runner_status_probe_backoff.pop(session_id, None)
    persisted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        helpers.session_live_state,
        "persist_live_status",
        lambda key, status: persisted.append((key, status)),
    )
    monkeypatch.setattr(
        helpers.session_live_state,
        "persist_scheduled_run_completion",
        lambda *args, **kwargs: None,
    )
    runner_client = _GatedRunnerClient(status=probed_status, status_code=probe_http_status)
    _use_runner_client(monkeypatch, runner_client)
    snapshot_task = asyncio.create_task(
        _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
    )
    try:
        await asyncio.wait_for(runner_client.arrived.wait(), timeout=budget(1.0))
        helpers._publish_status(
            session_id, published_status, failure_origin="synthetic_native_failure"
        )
        runner_client.release.set()
        snapshot = await asyncio.wait_for(snapshot_task, timeout=budget(1.0))

        assert snapshot.status == (
            "running" if published_status == "waiting" else published_status
        )
        assert _sessions_mod._session_status_cache.get(session_id) == published_status
        assert persisted == [(session_id, published_status)]
        assert _sessions_mod._runner_status_probe_inflight.get(session_id) is None
        assert _sessions_mod._runner_status_probe_backoff.get(session_id) is None
        assert await orchestration._runner_disconnect_requires_failure(
            session_id,
            conv_store,  # type: ignore[arg-type]
            origin="runner_offline_sweep",
            snapshot=conv,
        ) is (published_status in {"running", "waiting"})
    finally:
        runner_client.release.set()
        await asyncio.gather(snapshot_task, return_exceptions=True)
        _sessions_mod._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
async def test_session_status_edge_before_probe_task_starts_takes_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queued probe cannot treat an intervening turn edge as its original cache state."""
    from omnigent.server.routes._sessions import helpers, orchestration

    session_id = "b9dfc503c89441fdbfcf9db877ae361b"
    _sessions_mod._session_status_cache.pop(session_id, None)
    _sessions_mod._runner_status_probe_backoff.pop(session_id, None)
    monkeypatch.setattr(helpers.session_live_state, "persist_live_status", lambda *args: None)
    monkeypatch.setattr(
        helpers.session_live_state,
        "persist_scheduled_run_completion",
        lambda *args, **kwargs: None,
    )
    runner_client = _GatedRunnerClient()
    probe = asyncio.create_task(
        orchestration._probe_runner_live_status(runner_client, session_id)  # type: ignore[arg-type]
    )
    try:
        await asyncio.sleep(0)
        assert not runner_client.arrived.is_set()
        assert _sessions_mod._runner_status_probe_inflight.get(session_id) is not None
        helpers._publish_status(session_id, "idle")
        runner_client.release.set()
        assert await asyncio.wait_for(probe, timeout=budget(1.0)) == "idle"
        assert _sessions_mod._session_status_cache.get(session_id) == "idle"
    finally:
        runner_client.release.set()
        await asyncio.gather(probe, return_exceptions=True)
        _sessions_mod._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
async def test_session_snapshot_skips_runner_status_probe_when_excluded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``include_live_status=False`` reports cached/persisted status without probing.

    Runner-owned session reads pass the flag because the probe targets the
    very runner waiting on this response.
    """
    from omnigent.server.routes import sessions as _mod

    session_id = "3db1c2a4e5f60718293a4b5c6d7e8f90"
    _mod._session_status_cache.pop(session_id, None)
    _mod._runner_status_probe_backoff.pop(session_id, None)

    class _RunningRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        async def get(self, url: str, timeout: float = 5.0) -> Any:
            self.get_calls.append(url)
            return SimpleNamespace(status_code=200, json=lambda: {"status": "running"})

    runner_client = _RunningRunnerClient()
    _use_runner_client(monkeypatch, runner_client)
    conv_store = _ConversationStore([_message_item("item_1", "hi")])

    trimmed = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
        include_live_status=False,
    )
    assert runner_client.get_calls == []
    assert trimmed.status == "idle"

    # Same cold cache without the flag: the probe fires and reports.
    full = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
    assert runner_client.get_calls == [f"/v1/sessions/{session_id}"]
    assert full.status == "running"


@pytest.mark.asyncio
async def test_session_snapshot_status_probe_is_bounded_and_backed_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A runner that never answers costs one bounded probe, then none until the backoff ends.

    The tunnel transport ignores httpx timeouts, so an unanswered probe used to
    hold every snapshot of the session until the runner spoke or its tunnel
    dropped, and nothing was cached, so the next snapshot waited again.
    """
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import orchestration

    session_id = "0a4d2f9c6b1e4e8f9c3a7d5b2e1f0a9c"
    _mod._session_status_cache.pop(session_id, None)
    _mod._runner_status_probe_backoff.pop(session_id, None)
    monkeypatch.setattr(orchestration, "_RUNNER_STATUS_PROBE_TIMEOUT_S", 0.05)
    runner_client = _HangingRunnerClient()
    _use_runner_client(monkeypatch, runner_client)
    conv_store = _ConversationStore([_message_item("item_1", "hi")])

    with caplog.at_level(logging.WARNING, logger="omnigent.server.routes.sessions"):
        first = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
        second = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]

    assert first.status == "idle"
    assert second.status == "idle"
    # One probe, cut off at the budget; the second snapshot skipped it entirely.
    assert runner_client.get_calls == [f"/v1/sessions/{session_id}"]
    assert _mod._session_status_cache.get(session_id) is None
    assert _mod._runner_status_probe_backoff.get(session_id).failures == 1
    warnings = [r for r in caplog.records if "Runner status probe" in r.getMessage()]
    assert len(warnings) == 1
    assert "no answer within 0.05s" in warnings[0].getMessage()
    assert "skipping it for 30s" in warnings[0].getMessage()


@pytest.mark.asyncio
async def test_session_snapshot_concurrent_cache_misses_share_one_status_probe() -> None:
    """Callers racing on a cold status cache await one shared in-flight probe.

    The runner's answer is gated on an event the test controls, so the second
    caller provably attaches while the first probe is still in flight; the pass
    cannot come from two probes merely running back to back.
    """
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import orchestration

    session_id = "4e8b6d3a0f5c4c2d9a7e9b6f5c3d4e1a"
    _mod._session_status_cache.pop(session_id, None)
    _mod._runner_status_probe_backoff.pop(session_id, None)
    runner_client = _GatedRunnerClient()

    first = asyncio.create_task(
        orchestration._probe_runner_live_status(runner_client, session_id)  # type: ignore[arg-type]
    )
    await asyncio.wait_for(runner_client.arrived.wait(), timeout=budget(1.0))
    second = asyncio.create_task(
        orchestration._probe_runner_live_status(runner_client, session_id)  # type: ignore[arg-type]
    )
    # One yield schedules `second` onto the shared probe; only then may it finish.
    await asyncio.sleep(0)
    runner_client.release.set()

    assert await asyncio.gather(first, second) == ["running", "running"]
    assert runner_client.get_calls == [f"/v1/sessions/{session_id}"]
    assert _mod._session_status_cache.get(session_id) == "running"
    assert _mod._runner_status_probe_inflight.get(session_id) is None


@pytest.mark.asyncio
async def test_session_snapshot_cancelled_caller_does_not_abort_shared_status_probe() -> None:
    """Cancelling one caller's snapshot leaves the shared probe running for the rest."""
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import orchestration

    session_id = "5f9c7e4b1a2d4d3e8b0f1c9d6e5a7b2c"
    _mod._session_status_cache.pop(session_id, None)
    _mod._runner_status_probe_backoff.pop(session_id, None)
    runner_client = _GatedRunnerClient()

    first = asyncio.create_task(
        orchestration._probe_runner_live_status(runner_client, session_id)  # type: ignore[arg-type]
    )
    await asyncio.wait_for(runner_client.arrived.wait(), timeout=budget(1.0))
    second = asyncio.create_task(
        orchestration._probe_runner_live_status(runner_client, session_id)  # type: ignore[arg-type]
    )
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    runner_client.release.set()

    assert await second == "running"
    assert runner_client.get_calls == [f"/v1/sessions/{session_id}"]
    assert _mod._session_status_cache.get(session_id) == "running"


@pytest.mark.asyncio
async def test_session_snapshot_status_probe_resumes_after_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the backoff has elapsed the next snapshot probes the runner again."""
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import orchestration

    session_id = "1b5e3a0d7c2f4f9a8d4b6e3c2f0a1b8d"
    _mod._session_status_cache.pop(session_id, None)
    _mod._runner_status_probe_backoff.pop(session_id, None)
    monkeypatch.setattr(orchestration, "_RUNNER_STATUS_PROBE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(orchestration, "_RUNNER_STATUS_PROBE_BACKOFF_S", 0.0)
    runner_client = _HangingRunnerClient()
    _use_runner_client(monkeypatch, runner_client)
    conv_store = _ConversationStore([_message_item("item_1", "hi")])

    await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
    await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]

    assert len(runner_client.get_calls) == 2


@pytest.mark.asyncio
async def test_session_snapshot_status_probe_asks_again_after_non_200(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A runner that does not know the session yet is asked again on the next snapshot.

    A freshly bound runner answers 404 until session init lands; that answer is
    cheap, so it must not put the session in the slow-probe backoff.
    """
    from omnigent.server.routes import sessions as _mod

    session_id = "2c6f4b1e8d3a4a0b9e5c7f4d3a1b2c9e"
    _mod._session_status_cache.pop(session_id, None)
    _mod._runner_status_probe_backoff.pop(session_id, None)
    runner_client = _NotFoundRunnerClient()
    _use_runner_client(monkeypatch, runner_client)
    conv_store = _ConversationStore([_message_item("item_1", "hi")])

    first = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
    second = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]

    assert first.status == "idle"
    assert second.status == "idle"
    assert len(runner_client.get_calls) == 2
    assert _mod._session_status_cache.get(session_id) is None
    assert _mod._runner_status_probe_backoff.get(session_id) is None


class _SlowNotFoundRunnerClient:
    """Fake runner that answers 404 only after a delay: stalled, and without the session."""

    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s
        self.get_calls: list[str] = []

    async def get(self, url: str, timeout: float) -> Any:
        self.get_calls.append(url)
        await asyncio.sleep(self.delay_s)
        return SimpleNamespace(status_code=404, json=lambda: {"error": "not_found"})


@pytest.mark.asyncio
async def test_session_snapshot_slow_non_200_probe_enters_backoff(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A non-200 that took longer than the slow threshold is treated like a failed probe."""
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import orchestration

    session_id = "6a0d8f5c2b7e4e4f9c1a3b8d7e6f5a4b"
    _mod._session_status_cache.pop(session_id, None)
    _mod._runner_status_probe_backoff.pop(session_id, None)
    monkeypatch.setattr(orchestration, "_RUNNER_STATUS_PROBE_SLOW_S", 0.01)
    runner_client = _SlowNotFoundRunnerClient(delay_s=0.05)
    _use_runner_client(monkeypatch, runner_client)
    conv_store = _ConversationStore([_message_item("item_1", "hi")])

    with caplog.at_level(logging.WARNING, logger="omnigent.server.routes.sessions"):
        await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
        await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]

    assert len(runner_client.get_calls) == 1
    assert _mod._runner_status_probe_backoff.get(session_id).failures == 1
    warnings = [r for r in caplog.records if "Runner status probe" in r.getMessage()]
    assert len(warnings) == 1
    assert "HTTP 404 after" in warnings[0].getMessage()


class _SwitchableRunnerClient:
    """Fake runner that hangs until told to answer 200."""

    def __init__(self) -> None:
        self.get_calls: list[str] = []
        self.answer = False

    async def get(self, url: str, timeout: float) -> Any:
        self.get_calls.append(url)
        if self.answer:
            return SimpleNamespace(status_code=200, json=lambda: {"status": "idle"})
        await asyncio.Future()
        return None


@pytest.mark.asyncio
async def test_session_snapshot_probe_backoff_doubles_per_slow_probe_and_resets_on_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Consecutive slow probes double the skip window up to the cap; a prompt answer clears it."""
    import time

    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import orchestration

    session_id = "7b1e9a6d3c8f4f5a0d2b4c9e8f7a6b5c"
    _mod._session_status_cache.pop(session_id, None)
    _mod._runner_status_probe_backoff.pop(session_id, None)
    monkeypatch.setattr(orchestration, "_RUNNER_STATUS_PROBE_TIMEOUT_S", 0.05)
    runner_client = _SwitchableRunnerClient()
    _use_runner_client(monkeypatch, runner_client)
    conv_store = _ConversationStore([_message_item("item_1", "hi")])

    def _window_s() -> float:
        return _mod._runner_status_probe_backoff.get(session_id).skip_until - time.monotonic()

    def _expire_window() -> None:
        _mod._runner_status_probe_backoff.get(session_id).skip_until = time.monotonic() - 1.0

    expected_windows = [30.0, 60.0, 120.0, 240.0, 300.0, 300.0]
    for failures, expected in enumerate(expected_windows, start=1):
        await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
        entry = _mod._runner_status_probe_backoff.get(session_id)
        assert entry.failures == failures
        assert abs(_window_s() - expected) < 2.0, (failures, _window_s())
        _expire_window()
    assert len(runner_client.get_calls) == len(expected_windows)

    runner_client.answer = True
    snapshot = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]

    assert snapshot.status == "idle"
    assert _mod._session_status_cache.get(session_id) == "idle"
    assert _mod._runner_status_probe_backoff.get(session_id) is None


class _MalformedRunnerClient:
    """Fake runner whose 200 carries a body that is not a JSON object."""

    def __init__(self) -> None:
        self.get_calls: list[str] = []

    async def get(self, url: str, timeout: float) -> Any:
        self.get_calls.append(url)
        return SimpleNamespace(status_code=200, json=lambda: ["not", "an", "object"])


@pytest.mark.asyncio
async def test_session_snapshot_malformed_200_probe_fails_softly_for_every_waiter(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A 200 without a status object is a failed probe, not an exception every waiter sees."""
    from omnigent.server.routes import sessions as _mod

    session_id = "8c2f0b7e4d9a4a6b1e3c5d0f9a8b7c6d"
    _mod._session_status_cache.pop(session_id, None)
    _mod._runner_status_probe_backoff.pop(session_id, None)
    runner_client = _MalformedRunnerClient()
    _use_runner_client(monkeypatch, runner_client)
    conv_store = _ConversationStore([_message_item("item_1", "hi")])

    with caplog.at_level(logging.WARNING, logger="omnigent.server.routes.sessions"):
        first, second = await asyncio.gather(
            _get_session_snapshot(conv_store, session_id),  # type: ignore[arg-type]
            _get_session_snapshot(conv_store, session_id),  # type: ignore[arg-type]
        )

    assert (first.status, second.status) == ("idle", "idle")
    assert len(runner_client.get_calls) == 1
    assert _mod._session_status_cache.get(session_id) is None
    assert _mod._runner_status_probe_backoff.get(session_id).failures == 1
    warnings = [r for r in caplog.records if "Runner status probe" in r.getMessage()]
    assert len(warnings) == 1
    assert "malformed body" in warnings[0].getMessage()


@pytest.mark.asyncio
async def test_session_snapshot_probe_backoff_is_discarded_when_the_runner_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A skip window recorded against one runner does not silence probes of its replacement."""
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import orchestration

    session_id = "9d3a1c8f6b5e4e7d0f2a4b6c8e1d3f5a"
    _mod._session_status_cache.pop(session_id, None)
    _mod._runner_status_probe_backoff.pop(session_id, None)
    stalled = _HangingRunnerClient()

    monkeypatch.setattr(orchestration, "_RUNNER_STATUS_PROBE_TIMEOUT_S", 0.05)
    assert await orchestration._probe_runner_live_status(stalled, session_id, "runner_old") is None  # type: ignore[arg-type]
    assert _mod._runner_status_probe_backoff.get(session_id).runner_id == "runner_old"

    class _HealthyRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        async def get(self, url: str, timeout: float) -> Any:
            self.get_calls.append(url)
            return SimpleNamespace(status_code=200, json=lambda: {"status": "running"})

    replacement = _HealthyRunnerClient()
    status = await orchestration._probe_runner_live_status(replacement, session_id, "runner_new")  # type: ignore[arg-type]

    assert status == "running"
    assert replacement.get_calls == [f"/v1/sessions/{session_id}"]
    assert _mod._runner_status_probe_backoff.get(session_id) is None
    assert _mod._session_status_cache.get(session_id) == "running"


@pytest.mark.asyncio
async def test_session_snapshot_status_probe_bound_holds_over_the_tunnel_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over the real tunnel an unanswered probe ends at the budget with nothing in flight."""
    import time

    import httpx

    from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.runner.transports.ws_tunnel.transport import WSTunnelTransport
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import orchestration

    class _IdleWS:
        async def send_text(self, data: str) -> None:
            return None

        async def receive_text(self) -> str:
            return await asyncio.Future()

    session_id = "3d7a5c2f9e4b4b1c8f6d8a5e4b2c3d0f"
    _mod._session_status_cache.pop(session_id, None)
    _mod._runner_status_probe_backoff.pop(session_id, None)
    monkeypatch.setattr(orchestration, "_RUNNER_STATUS_PROBE_TIMEOUT_S", 0.1)
    registry = TunnelRegistry()
    registry.register(
        "runner_one",
        _IdleWS(),
        HelloFrame(runner_version="0.1.0", frame_protocol_version=1, harnesses=[], envs=[]),
    )
    runner_client = httpx.AsyncClient(
        transport=WSTunnelTransport(registry, "runner_one"), base_url="http://runner"
    )
    _use_runner_client(monkeypatch, runner_client)
    conv_store = _ConversationStore([_message_item("item_1", "hi")])

    try:
        started = time.monotonic()
        snapshot = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
        elapsed = time.monotonic() - started
    finally:
        await runner_client.aclose()

    assert snapshot.status == "idle"
    assert elapsed < budget(1.0)
    tunnel = registry.get("runner_one")
    assert tunnel is not None
    assert tunnel.in_flight == {}
    assert _mod._runner_status_probe_backoff.get(session_id) is not None


@pytest.mark.asyncio
async def test_session_snapshot_uses_persisted_status_after_server_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recycled server keeps a native turn running from its durable status.

    Native harness injection returns before the external turn completes, so the
    runner's generic session endpoint can report ``idle`` while Codex is still
    working. After a server restart clears the in-memory status cache, the
    conversation row is the surviving relay truth and must win over that probe.
    """
    from omnigent.server.routes import sessions as _mod

    session_id = "bef42153ba7a4f2cb35350dc23b27c93"
    _mod._session_status_cache.pop(session_id, None)

    class _IdleRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        async def get(self, url: str, timeout: float = 5.0) -> Any:
            self.get_calls.append(url)
            raise AssertionError("persisted running status must avoid the idle runner probe")

    runner_client = _IdleRunnerClient()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: runner_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        live_status="running",
    )

    try:
        snapshot = await _get_session_snapshot(
            _ConversationStore([], conversations={session_id: conv}),  # type: ignore[arg-type]
            session_id,
        )
    finally:
        _mod._session_status_cache.pop(session_id, None)

    assert snapshot.status == "running"
    status_calls = runner_client.get_calls
    assert status_calls == []


@pytest.mark.asyncio
async def test_session_snapshot_defaults_idle_when_runner_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the runner is unreachable on cache miss, status
    defaults to idle rather than crashing."""
    from omnigent.server.routes import sessions as _mod

    _mod._session_status_cache.clear()

    # No runner client available (both router and singleton).
    monkeypatch.setattr(
        "omnigent.runtime.get_runner_client",
        lambda: None,
    )
    monkeypatch.setattr(
        "omnigent.runtime.get_runner_router",
        lambda: None,
    )

    conv_store = _ConversationStore([_message_item("item_1", "hi")])
    snapshot = await _get_session_snapshot(
        conv_store,
        "68dcdb50d850d9c2b905cad807dad25f",  # type: ignore[arg-type]
    )

    assert snapshot.status == "idle"


@pytest.mark.asyncio
async def test_session_snapshot_uses_router_when_singleton_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Router-only deployments (the production shape, plus the
    tunnel-three-layer test fixture) must reach the runner via
    ``get_runner_router()`` on cache miss. Before the fix, the
    cache-miss path only consulted the legacy ``get_runner_client``
    singleton; in any router-only setup that singleton is ``None``,
    so status silently defaulted to ``"idle"`` even when the runner
    had an active turn — which is exactly the cold-start race that
    flaked ``test_native_session_happy_path_via_ws_tunnel``.
    """
    from omnigent.server.routes import sessions as _mod

    _mod._session_status_cache.clear()

    class _FakeResponse:
        status_code = 200

        def json(self) -> dict[str, str]:
            return {"status": "running"}

    class _FakeRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            self.get_calls.append(url)
            return _FakeResponse()

    from omnigent.runner.routing import RoutedRunner

    fake_client = _FakeRunnerClient()

    class _FakeRouter:
        def __init__(self) -> None:
            self.resolved_for: list[str] = []

        def client_for_session_resources(
            self,
            conversation_id: str,
            *,
            conversation: Conversation | None = None,
        ) -> RoutedRunner:
            # Mirrors the real router: callers hand over the row they already
            # authorized so it need not re-read the conversation.
            del conversation
            self.resolved_for.append(conversation_id)
            return RoutedRunner(runner_id="runner_test", client=fake_client)  # type: ignore[arg-type]

    fake_router = _FakeRouter()

    # Singleton stays None (production-shape router-only deployment);
    # router resolves the runner via the conversation's affinity.
    monkeypatch.setattr(
        "omnigent.runtime.get_runner_client",
        lambda: None,
    )
    monkeypatch.setattr(
        "omnigent.runtime.get_runner_router",
        lambda: fake_router,
    )

    conv_store = _ConversationStore([_message_item("item_1", "hi")])
    snapshot = await _get_session_snapshot(
        conv_store,
        "3ce755917a74a49f0c8feaf50f058ed9",  # type: ignore[arg-type]
    )

    assert fake_router.resolved_for == ["3ce755917a74a49f0c8feaf50f058ed9"], (
        "snapshot should have consulted the runner_router on cache miss "
        "instead of synthesizing a default status"
    )
    assert snapshot.status == "running"
    assert fake_client.get_calls == [
        "/v1/sessions/3ce755917a74a49f0c8feaf50f058ed9",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_id", "wrapper_attr"),
    [
        ("conv_codex_options", "_CODEX_NATIVE_WRAPPER_LABEL_VALUE"),
        ("conv_opencode_options", "_OPENCODE_NATIVE_WRAPPER_LABEL_VALUE"),
    ],
)
async def test_session_snapshot_includes_model_options_from_runner(
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    wrapper_attr: str,
) -> None:
    """
    Codex-native model and effort controls use Codex's live ``model/list``.

    The session snapshot first returns no options and kicks a background
    runner fetch. Once the fetch lands, the next snapshot exposes Codex's
    returned model ids, display names, and model-specific efforts. If this
    regresses to a hardcoded frontend list, this runner path would not be
    called and the snapshot would stay empty.
    """
    from omnigent.server.routes import sessions as _mod

    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()

    class _FakeResponse:
        def __init__(self, payload: dict[str, object]) -> None:
            self.status_code = 200
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            self.get_calls.append(url)
            if url.endswith("/model-options"):
                return _FakeResponse(
                    {
                        "models": [
                            {
                                "id": "gpt-5.5",
                                "model": "databricks-gpt-5-5",
                                "displayName": "GPT-5.5",
                                "defaultReasoningEffort": "high",
                                "supportedReasoningEfforts": [
                                    {"reasoningEffort": "low", "description": "Low"},
                                    {"reasoningEffort": "medium", "description": "Medium"},
                                    {"reasoningEffort": "high", "description": "High"},
                                    {"reasoningEffort": "xhigh", "description": "Extra high"},
                                ],
                                "isDefault": True,
                            }
                        ]
                    }
                )
            return _FakeResponse({"status": "idle"})

    fake_client = _FakeRunnerClient()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: fake_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="ag_test",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: getattr(_mod, wrapper_attr),
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={session_id: conv},
    )

    first = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
    )
    assert first.model_options == []
    await _drain_model_options(session_id)
    snapshot = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
    )

    assert f"/v1/sessions/{session_id}/model-options" in fake_client.get_calls
    assert [m.id for m in snapshot.model_options] == ["gpt-5.5"]
    assert snapshot.model_options[0].displayName == "GPT-5.5"
    assert [
        effort.model_dump(exclude_none=True)
        for effort in snapshot.model_options[0].supportedReasoningEfforts
    ] == [
        {"reasoningEffort": "low", "description": "Low"},
        {"reasoningEffort": "medium", "description": "Medium"},
        {"reasoningEffort": "high", "description": "High"},
        {"reasoningEffort": "xhigh", "description": "Extra high"},
    ]


@pytest.mark.asyncio
async def test_kiro_session_snapshot_loads_runner_model_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older runner without the unified route still fills the picker.

    The fake runner 404s ``/model-options`` (it predates the unified
    route), so the server's loader must drop to the legacy harness-named
    route and serve its rows — the compat lane until 0.11.0.
    """
    from omnigent.server.routes import sessions as _mod

    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()

    class _FakeResponse:
        def __init__(self, payload: dict[str, object], status_code: int = 200) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            del timeout
            self.get_calls.append(url)
            if url.endswith("/model-options"):
                return _FakeResponse({"detail": "Not Found"}, status_code=404)
            if url.endswith("/kiro-model-options"):
                return _FakeResponse(
                    {
                        "models": [
                            {
                                "id": "provider-latest",
                                "displayName": "Provider Latest",
                                "isDefault": True,
                                "description": "Provider supplied description",
                                "contextWindow": 256_000,
                                "rateMultiplier": 0.5,
                                "rateUnit": "Credit",
                            }
                        ]
                    }
                )
            return _FakeResponse({"status": "idle"})

    session_id = "5c782829093f4ebcbf18684eed8a9155"
    fake_client = _FakeRunnerClient()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: fake_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="ag_test",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._KIRO_NATIVE_WRAPPER_LABEL_VALUE,
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={session_id: conv},
    )

    first = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
    assert first.model_options == []
    await _drain_model_options(session_id)
    snapshot = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]

    # The unified route was tried first, then the legacy alias filled in.
    assert f"/v1/sessions/{session_id}/model-options" in fake_client.get_calls
    assert f"/v1/sessions/{session_id}/kiro-model-options" in fake_client.get_calls
    assert [model.id for model in snapshot.model_options] == ["provider-latest"]
    assert snapshot.model_options[0].model_dump()["description"] == (
        "Provider supplied description"
    )
    assert snapshot.model_options[0].model_dump()["contextWindow"] == 256_000
    assert snapshot.model_options[0].model_dump()["rateMultiplier"] == 0.5
    assert snapshot.model_options[0].model_dump()["rateUnit"] == "Credit"


@pytest.mark.asyncio
async def test_claude_session_snapshot_loads_launch_time_model_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude snapshots populate from the runner's launch-time catalog."""
    from omnigent.server.routes import sessions as _mod

    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()

    class _FakeResponse:
        status_code = 200

        def __init__(self, payload: dict[str, object]) -> None:
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            self.get_calls.append(url)
            if url.endswith("/model-options"):
                return _FakeResponse(
                    {
                        "models": [
                            {
                                "id": "opus",
                                "model": "system.ai.claude-opus-4-10",
                                "displayName": "Opus 4.10",
                                "isDefault": True,
                            },
                            {
                                "id": "haiku",
                                "model": "system.ai.claude-haiku-4-5",
                                "displayName": "Haiku 4.5",
                                "isDefault": False,
                            },
                        ]
                    }
                )
            return _FakeResponse({"status": "idle"})

    session_id = "conv_claude_options"
    fake_client = _FakeRunnerClient()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: fake_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="ag_test",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._CLAUDE_NATIVE_WRAPPER_LABEL_VALUE,
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={session_id: conv},
    )

    first = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
    assert first.model_options == []
    await _drain_model_options(session_id)
    snapshot = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]

    assert f"/v1/sessions/{session_id}/model-options" in fake_client.get_calls
    assert [(m.id, m.displayName) for m in snapshot.model_options] == [
        ("opus", "Opus 4.10"),
        ("haiku", "Haiku 4.5"),
    ]


@pytest.mark.asyncio
async def test_session_snapshot_serves_pi_model_options_from_extension_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Pi-native model options come from the extension-PUSHED cache, not a fetch.

    Pi's picker catalog is reported by the resident extension (its live
    ``ctx.modelRegistry``) via ``external_model_options``, landing in
    ``_pushed_model_options_cache``. The snapshot serves that directly — no
    runner round-trip — so the picker populates regardless of how pi
    authenticated (Omnigent provider OR pi's own ``/login``). Before any push,
    the snapshot returns ``[]`` and hides the picker.
    """
    from omnigent.server.routes import sessions as _mod

    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()
    _mod._pushed_model_options_cache.clear()

    class _FakeResponse:
        def __init__(self, payload: dict[str, object]) -> None:
            self.status_code = 200
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            self.get_calls.append(url)
            return _FakeResponse({"status": "idle"})

    fake_client = _FakeRunnerClient()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: fake_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    conv = Conversation(
        id="conv_pi_options",
        created_at=1,
        updated_at=1,
        root_conversation_id="conv_pi_options",
        agent_id="ag_test",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._PI_NATIVE_WRAPPER_LABEL_VALUE,
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={"conv_pi_options": conv},
    )

    # Before the extension pushes its catalog, the picker has nothing.
    before = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "conv_pi_options",
    )
    assert before.model_options == []

    # The ``external_model_options`` handler lands the catalog here.
    from omnigent.server.schemas import SessionEventInput

    _mod._persist_external_model_options(
        "conv_pi_options",
        conv,
        SessionEventInput(
            type="external_model_options",
            data={
                "models": [
                    {"id": "databricks-claude-sonnet-4-6", "displayName": "Sonnet 4.6"},
                    {"id": "anthropic-claude-opus-4-1", "displayName": "Opus 4.1"},
                ]
            },
        ),
    )

    snapshot = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "conv_pi_options",
    )

    # Served straight from the pushed cache — no runner model-options fetch.
    assert not any("model-options" in url for url in fake_client.get_calls)
    assert [m.id for m in snapshot.model_options] == [
        "databricks-claude-sonnet-4-6",
        "anthropic-claude-opus-4-1",
    ]
    assert snapshot.model_options[0].displayName == "Sonnet 4.6"


@pytest.mark.asyncio
async def test_session_snapshot_fetches_live_cursor_model_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cursor options are fetched from the runner and cached for later snapshots."""
    from omnigent.server.routes import sessions as _mod

    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()

    class _FakeResponse:
        def __init__(self, payload: dict[str, object]) -> None:
            self.status_code = 200
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            self.get_calls.append(url)
            if url.endswith("/model-options"):
                return _FakeResponse(
                    {
                        "models": [
                            {
                                "id": "provider-latest",
                                "displayName": "Provider Latest",
                                "isDefault": True,
                            }
                        ]
                    }
                )
            return _FakeResponse({"status": "idle"})

    fake_client = _FakeRunnerClient()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: fake_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    conv = Conversation(
        id="4747fb03a3b45bb1f96bf130f4d704e5",
        created_at=1,
        updated_at=1,
        root_conversation_id="4747fb03a3b45bb1f96bf130f4d704e5",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._CURSOR_NATIVE_WRAPPER_LABEL_VALUE,
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={"4747fb03a3b45bb1f96bf130f4d704e5": conv},
    )

    first = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "4747fb03a3b45bb1f96bf130f4d704e5",
    )
    assert first.model_options == []

    await _drain_model_options("4747fb03a3b45bb1f96bf130f4d704e5")
    snapshot = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "4747fb03a3b45bb1f96bf130f4d704e5",
    )

    assert [m.id for m in snapshot.model_options] == ["provider-latest"]
    assert snapshot.model_options[0].displayName == "Provider Latest"
    assert "/v1/sessions/4747fb03a3b45bb1f96bf130f4d704e5/model-options" in fake_client.get_calls
    assert "4747fb03a3b45bb1f96bf130f4d704e5" in _mod._model_options_cache


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper_name", ["cursor", "codex"])
async def test_snapshot_refresh_scopes_cached_options_to_cursor(
    monkeypatch: pytest.MonkeyPatch,
    wrapper_name: str,
) -> None:
    """
    ``refresh_state=True`` retains only Cursor's previous picker options.

    Browser reloads and effort changes can request a refresh while the runner
    catalog fetch is still in flight. The previous catalog remains available
    for Cursor until the live response replaces it; Codex retains its existing
    drop-on-refresh behavior.
    """
    from omnigent.server.routes import sessions as _mod

    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()
    _mod._model_options_cache["3626053dfa9668a8604cc06e0b590ae0"] = [
        {
            "id": "stale-model",
            "model": "stale-provider-model",
            "displayName": "Stale Model",
            "defaultReasoningEffort": "low",
            "supportedReasoningEfforts": [{"reasoningEffort": "low", "description": "Low"}],
            "isDefault": False,
        }
    ]

    class _FakeResponse:
        def __init__(self, payload: dict[str, object]) -> None:
            self.status_code = 200
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            self.get_calls.append(url)
            if url.endswith("/model-options"):
                return _FakeResponse(
                    {
                        "models": [
                            {
                                "id": "fresh-model",
                                "displayName": "Fresh Model",
                                "isDefault": True,
                            }
                        ]
                    }
                )
            return _FakeResponse({"status": "idle"})

    fake_client = _FakeRunnerClient()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: fake_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    conv = Conversation(
        id="3626053dfa9668a8604cc06e0b590ae0",
        created_at=1,
        updated_at=1,
        root_conversation_id="3626053dfa9668a8604cc06e0b590ae0",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: getattr(
                _mod,
                f"_{wrapper_name.upper()}_NATIVE_WRAPPER_LABEL_VALUE",
            ),
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={"3626053dfa9668a8604cc06e0b590ae0": conv},
    )

    refreshed = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "3626053dfa9668a8604cc06e0b590ae0",
        refresh_state=True,
    )
    expected_during_refresh = ["stale-model"] if wrapper_name == "cursor" else []
    assert [m.id for m in refreshed.model_options] == expected_during_refresh
    await _drain_model_options("3626053dfa9668a8604cc06e0b590ae0")
    snapshot = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "3626053dfa9668a8604cc06e0b590ae0",
    )

    assert "/v1/sessions/3626053dfa9668a8604cc06e0b590ae0/model-options" in fake_client.get_calls
    assert [m.id for m in snapshot.model_options] == ["fresh-model"]
    assert snapshot.model_options[0].displayName == "Fresh Model"


@pytest.mark.asyncio
async def test_session_snapshot_serves_cached_model_options_while_runner_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The cached catalog outlives runner death so asleep pickers stay filled.

    A model/effort change is valid while the runner is down (the PATCH
    persists and applies at the next wake), so a browser reload of an
    asleep session must not blank the model picker: relay teardown only
    marks the catalog stale, and a ``refresh_state`` snapshot that resolves
    no runner client keeps serving the cached rows.
    """
    from omnigent.server.routes import sessions as _mod

    session_id = "conv_offline_catalog"
    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()
    _mod._model_options_stale.discard(session_id)

    class _FakeResponse:
        def __init__(self, payload: dict[str, object]) -> None:
            self.status_code = 200
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeRunnerClient:
        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            if url.endswith("/model-options"):
                return _FakeResponse({"models": [{"id": "gpt-5.5", "displayName": "GPT-5.5"}]})
            return _FakeResponse({"status": "idle"})

    fake_client = _FakeRunnerClient()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: fake_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="ag_test",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._CODEX_NATIVE_WRAPPER_LABEL_VALUE,
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={session_id: conv},
    )

    first = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
    )
    assert first.model_options == []
    await _drain_model_options(session_id)

    # Runner death: the relay's exit path invalidates, then later snapshots
    # resolve no runner client at all.
    _mod._invalidate_runner_backed_snapshot_state(
        session_id, cancel_inflight=True, drop_model_options=False
    )
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: None)

    refreshed = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
        refresh_state=True,
    )
    assert [m.id for m in refreshed.model_options] == ["gpt-5.5"]


@pytest.mark.asyncio
async def test_session_snapshot_refetches_stale_model_options_after_relaunch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A stale catalog serves immediately, then converges on the live one.

    After runner death marks the cache stale, the first snapshot with a
    relaunched runner must not blank the picker: it serves the old rows
    while a background re-fetch runs, and once that lands a later snapshot
    serves the runner's current catalog.
    """
    from omnigent.server.routes import sessions as _mod

    session_id = "conv_stale_catalog"
    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()
    _mod._model_options_stale.discard(session_id)

    class _FakeResponse:
        def __init__(self, payload: dict[str, object]) -> None:
            self.status_code = 200
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeRunnerClient:
        def __init__(self) -> None:
            self.model_id = "old-model"

        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            if url.endswith("/model-options"):
                return _FakeResponse({"models": [{"id": self.model_id}]})
            return _FakeResponse({"status": "idle"})

    fake_client = _FakeRunnerClient()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: fake_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="ag_test",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._CODEX_NATIVE_WRAPPER_LABEL_VALUE,
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={session_id: conv},
    )

    first = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
    )
    assert first.model_options == []
    await _drain_model_options(session_id)

    _mod._invalidate_runner_backed_snapshot_state(
        session_id, cancel_inflight=True, drop_model_options=False
    )
    fake_client.model_id = "new-model"

    stale = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
    )
    assert [m.id for m in stale.model_options] == ["old-model"]
    # The cache already holds this session, so ``_drain_model_options``
    # would return immediately — wait on the re-fetch task instead.
    for _ in range(100):
        if session_id not in _mod._model_options_inflight:
            break
        await asyncio.sleep(0)
    snapshot = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
    )
    assert [m.id for m in snapshot.model_options] == ["new-model"]


@pytest.mark.asyncio
async def test_session_snapshot_fills_cold_claude_catalog_from_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A cold cache with no runner falls back to the session's host.

    A server restart while a claude-native session sleeps empties the
    in-memory catalog and there is no runner to refill it. The snapshot
    then asks the session's host — the same pre-launch source the
    new-session picker uses — so the model picker refills without a wake.
    Host rows are stale-marked so the next live runner replaces them with
    its launch-exact catalog.
    """
    from omnigent.server.routes import sessions as _mod

    session_id = "conv_host_catalog"
    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()
    _mod._model_options_stale.discard(session_id)

    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: None)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    host_queries: list[str] = []

    async def _fake_host_options(
        host_id: str, harness: str = "claude-native"
    ) -> list[dict[str, object]] | None:
        assert harness == "claude-native"
        host_queries.append(host_id)
        return [{"id": "opus", "displayName": "Opus"}]

    monkeypatch.setattr(_mod, "_host_model_options_via_registry", _fake_host_options)

    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="ag_test",
        host_id="host_abc",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._CLAUDE_NATIVE_WRAPPER_LABEL_VALUE,
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={session_id: conv},
    )

    first = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
    )
    assert first.model_options == []
    await _drain_model_options(session_id)
    snapshot = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
    )
    assert host_queries == ["host_abc"]
    assert [m.id for m in snapshot.model_options] == ["opus"]
    assert session_id in _mod._model_options_stale


@pytest.mark.asyncio
@pytest.mark.parametrize("inherited_host", [False, True])
@pytest.mark.parametrize("first_host_failure", [False, True], ids=["success", "retry"])
async def test_session_snapshot_fills_cold_pi_catalog_from_host(
    monkeypatch: pytest.MonkeyPatch,
    inherited_host: bool,
    first_host_failure: bool,
) -> None:
    """Cold Pi snapshots refill from direct or inherited hosts and retry failed lookups."""
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.schemas import SessionEventInput

    session_id = "conv_pi_host_catalog"
    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()
    _mod._pushed_model_options_cache.clear()

    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: None)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    host_queries: list[tuple[str, str]] = []
    release_host = asyncio.Event()
    published: list[str] = []
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._publish_model_options", published.append
    )

    async def _fake_host_options(
        host_id: str, harness: str = "claude-native"
    ) -> list[dict[str, object]] | None:
        host_queries.append((host_id, harness))
        await release_host.wait()
        if first_host_failure and len(host_queries) == 1:
            return None
        return [{"id": "provider/test-model", "displayName": "Test Model"}]

    monkeypatch.setattr(_mod, "_host_model_options_via_registry", _fake_host_options)

    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id="parent" if inherited_host else session_id,
        parent_conversation_id="parent" if inherited_host else None,
        kind="sub_agent" if inherited_host else "default",
        agent_id="ag_test",
        host_id=None if inherited_host else "host_abc",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._PI_NATIVE_WRAPPER_LABEL_VALUE,
        },
    )
    parent = Conversation(
        id="parent",
        created_at=1,
        updated_at=1,
        root_conversation_id="parent",
        host_id="host_abc",
        agent_id="ag_test",
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={session_id: conv, "parent": parent},
    )

    first = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
    )
    assert first.model_options == []
    filling = _mod._model_options_inflight[session_id]
    second = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
    assert second.model_options == []
    assert _mod._model_options_inflight[session_id] is filling
    release_host.set()
    await asyncio.wait_for(filling, timeout=5)
    assert session_id not in _mod._model_options_inflight
    if first_host_failure:
        assert session_id not in _mod._pushed_model_options_cache
        assert published == []
        release_host.clear()
        retry = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
        assert retry.model_options == []
        refilling = _mod._model_options_inflight[session_id]
        assert refilling is not filling
        release_host.set()
        await asyncio.wait_for(refilling, timeout=5)
        assert session_id not in _mod._model_options_inflight
    assert published == [session_id]
    snapshot = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        session_id,
    )
    assert host_queries == [("host_abc", "pi-native")] * (2 if first_host_failure else 1)
    assert [m.id for m in snapshot.model_options] == ["provider/test-model"]
    # Not stale-marked: pi's picker reads only the pushed cache.
    assert session_id not in _mod._model_options_stale

    _mod._persist_external_model_options(
        session_id,
        conv,
        SessionEventInput(type="external_model_options", data={"models": [{"id": "extension"}]}),
    )
    replaced = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
    assert [model.id for model in replaced.model_options] == ["extension"]
    assert session_id not in _mod._model_options_inflight


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_push", [False, True], ids=["catalog", "cleared"])
async def test_pi_host_fill_does_not_clobber_extension_push(
    monkeypatch: pytest.MonkeyPatch,
    empty_push: bool,
) -> None:
    """An accepted catalog or clear during host recovery wins, including later snapshots."""
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.schemas import SessionEventInput

    session_id = "conv_pi_push_wins"
    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()
    _mod._pushed_model_options_cache.clear()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: None)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="ag_test",
        host_id="host_abc",
        labels={_mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._PI_NATIVE_WRAPPER_LABEL_VALUE},
    )
    conv_store = _ConversationStore([], conversations={session_id: conv})
    pushed_models = [] if empty_push else [{"id": "pushed"}]
    host_queries: list[tuple[str, str]] = []

    async def _fake_host_options(
        host_id: str, harness: str = "claude-native"
    ) -> list[dict[str, object]] | None:
        host_queries.append((host_id, harness))
        _mod._persist_external_model_options(
            session_id,
            conv,
            SessionEventInput(type="external_model_options", data={"models": pushed_models}),
        )
        return [{"id": "from-host"}]

    monkeypatch.setattr(_mod, "_host_model_options_via_registry", _fake_host_options)

    await _mod._load_model_options_from_host(session_id, "host_abc", "pi-native")

    expected_ids = [] if empty_push else ["pushed"]
    assert [model["id"] for model in _mod._pushed_model_options_cache[session_id]] == expected_ids
    snapshot = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
    assert [model.id for model in snapshot.model_options] == expected_ids
    assert session_id not in _mod._model_options_inflight
    assert host_queries == [("host_abc", "pi-native")]


@pytest.mark.asyncio
async def test_session_snapshot_retries_empty_model_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An early empty Codex catalog is treated as not-ready, not cached.

    This covers the startup race where the AP snapshot asks the runner for
    model options before the codex-native forwarder has recorded bridge state.
    Older runners returned ``200 {"models": []}`` for that window; caching
    that response permanently hid the picker until AP restart.
    """
    from omnigent.server.routes import sessions as _mod

    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()
    monkeypatch.setattr(_mod, "_MODEL_OPTIONS_RETRY_DELAYS_S", (0.0,))

    class _FakeResponse:
        def __init__(self, payload: dict[str, object]) -> None:
            self.status_code = 200
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []
            self._codex_payloads: list[dict[str, object]] = [
                {"models": []},
                {
                    "models": [
                        {
                            "id": "gpt-5.5",
                            "model": "databricks-gpt-5-5",
                            "displayName": "GPT-5.5",
                            "defaultReasoningEffort": "xhigh",
                            "supportedReasoningEfforts": [
                                {"reasoningEffort": "high", "description": "High"},
                                {"reasoningEffort": "xhigh", "description": "Extra high"},
                            ],
                            "isDefault": True,
                        }
                    ]
                },
            ]

        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            self.get_calls.append(url)
            if url.endswith("/model-options"):
                return _FakeResponse(self._codex_payloads.pop(0))
            return _FakeResponse({"status": "idle"})

    fake_client = _FakeRunnerClient()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: fake_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    conv = Conversation(
        id="a17f935755fe66e4a0f42878eee28820",
        created_at=1,
        updated_at=1,
        root_conversation_id="a17f935755fe66e4a0f42878eee28820",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._CODEX_NATIVE_WRAPPER_LABEL_VALUE,
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={"a17f935755fe66e4a0f42878eee28820": conv},
    )

    first = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "a17f935755fe66e4a0f42878eee28820",
    )
    assert first.model_options == []
    await _drain_model_options("a17f935755fe66e4a0f42878eee28820")
    snapshot = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "a17f935755fe66e4a0f42878eee28820",
    )

    # Two codex-model-options calls means the empty catalog was not cached;
    # one call would recreate the missing-picker regression.
    assert (
        fake_client.get_calls.count("/v1/sessions/a17f935755fe66e4a0f42878eee28820/model-options")
        == 2
    )
    assert [m.id for m in snapshot.model_options] == ["gpt-5.5"]
    assert snapshot.model_options[0].defaultReasoningEffort == "xhigh"


@pytest.mark.asyncio
async def test_session_snapshot_retries_503_model_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A runner ``503`` during Codex bridge startup is retried in the background.

    The codex-native runner reports model options as unavailable until the
    TUI-created thread is recorded in bridge state. The AP background fetch
    should stay alive across that transient 503 and publish/cache the catalog
    once the next retry succeeds.
    """
    from omnigent.server.routes import sessions as _mod

    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()
    monkeypatch.setattr(_mod, "_MODEL_OPTIONS_RETRY_DELAYS_S", (0.0,))

    class _FakeResponse:
        def __init__(
            self,
            payload: dict[str, object],
            *,
            status_code: int = 200,
        ) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeRunnerClient:
        def __init__(self) -> None:
            self.get_calls: list[str] = []
            self._codex_responses: list[_FakeResponse] = [
                _FakeResponse(
                    {
                        "error": "codex_native_model_options_failed",
                        "detail": "Codex-native model options are not ready yet.",
                    },
                    status_code=503,
                ),
                _FakeResponse(
                    {
                        "models": [
                            {
                                "id": "gpt-5.4",
                                "model": "databricks-gpt-5-4",
                                "displayName": "GPT-5.4",
                                "defaultReasoningEffort": "medium",
                                "supportedReasoningEfforts": [
                                    {"reasoningEffort": "medium", "description": "Medium"},
                                    {"reasoningEffort": "high", "description": "High"},
                                ],
                                "isDefault": False,
                            }
                        ]
                    }
                ),
            ]

        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            self.get_calls.append(url)
            if url.endswith("/model-options"):
                return self._codex_responses.pop(0)
            return _FakeResponse({"status": "idle"})

    fake_client = _FakeRunnerClient()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: fake_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)

    conv = Conversation(
        id="a5cf1ddab988dcc43e643401b70c56d0",
        created_at=1,
        updated_at=1,
        root_conversation_id="a5cf1ddab988dcc43e643401b70c56d0",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._CODEX_NATIVE_WRAPPER_LABEL_VALUE,
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={"a5cf1ddab988dcc43e643401b70c56d0": conv},
    )

    first = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "a5cf1ddab988dcc43e643401b70c56d0",
    )
    assert first.model_options == []
    await _drain_model_options("a5cf1ddab988dcc43e643401b70c56d0")
    snapshot = await _get_session_snapshot(
        conv_store,  # type: ignore[arg-type]
        "a5cf1ddab988dcc43e643401b70c56d0",
    )

    # Two calls proves the transient 503 did not terminate discovery; one
    # call would leave the cache cold forever until another snapshot request.
    assert (
        fake_client.get_calls.count("/v1/sessions/a5cf1ddab988dcc43e643401b70c56d0/model-options")
        == 2
    )
    assert [m.id for m in snapshot.model_options] == ["gpt-5.4"]
    assert snapshot.model_options[0].defaultReasoningEffort == "medium"


@pytest.mark.asyncio
async def test_session_snapshot_holds_off_a_failed_model_options_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A failed Codex catalog fetch holds off the next one, longer each time, until one succeeds.

    A reaped pane leaves its app-server dead. Without the hold, every snapshot the web
    UI reads would ask the runner again. These are the web UI's own ``refresh_state``
    reads, which drop the cached catalog each time but must keep the hold.
    """
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import helpers as _helpers

    session_id = "c41a6b0f7f2e4d1e9a3b5c7d9e1f2a3b"
    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()
    _mod._model_options_failure_hold.clear()
    # One runner request per fetch, and a clock the test steps.
    monkeypatch.setattr(_mod, "_MODEL_OPTIONS_RETRY_DELAYS_S", ())
    now = [1000.0]
    monkeypatch.setattr(_helpers, "_model_options_hold_clock", lambda: now[0])

    class _FakeResponse:
        def __init__(self, payload: dict[str, object], *, status_code: int = 200) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeRunnerClient:
        def __init__(self) -> None:
            self.model_option_calls = 0
            self.healthy = False

        async def get(self, url: str, timeout: float = 5.0) -> _FakeResponse:
            if not url.endswith("/model-options"):
                return _FakeResponse({"status": "idle"})
            self.model_option_calls += 1
            if not self.healthy:
                return _FakeResponse(
                    {"error": "codex_native_model_options_failed", "detail": "refused"},
                    status_code=503,
                )
            return _FakeResponse(
                {
                    "models": [
                        {
                            "id": "gpt-5.4",
                            "model": "databricks-gpt-5-4",
                            "displayName": "GPT-5.4",
                            "defaultReasoningEffort": "medium",
                            "supportedReasoningEfforts": [
                                {"reasoningEffort": "medium", "description": "Medium"},
                            ],
                            "isDefault": False,
                        }
                    ]
                }
            )

    fake_client = _FakeRunnerClient()
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: fake_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._CODEX_NATIVE_WRAPPER_LABEL_VALUE,
        },
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={session_id: conv},
    )

    async def snapshot(*, refresh_state: bool = True) -> list[str]:
        snap = await _get_session_snapshot(
            conv_store,  # type: ignore[arg-type]
            session_id,
            refresh_state=refresh_state,
        )
        if (task := _mod._model_options_inflight.get(session_id)) is not None:
            await task
            await asyncio.sleep(0)  # let the fetch's done callback clear it
        return [option.id for option in snap.model_options]

    await snapshot()
    assert fake_client.model_option_calls == 1
    # Inside the first 15 s hold the runner isn't asked.
    await snapshot()
    assert fake_client.model_option_calls == 1
    # The hold ran out: asked again, failed again, now held for 30 s.
    now[0] += 15.0
    await snapshot()
    assert fake_client.model_option_calls == 2
    now[0] += 15.0
    await snapshot()
    assert fake_client.model_option_calls == 2
    # Each further failure doubles the hold, up to its 2 min cap.
    holds = []
    for _ in range(3):
        now[0] += _mod._model_options_failure_hold[session_id][0]
        await snapshot()
        holds.append(_mod._model_options_failure_hold[session_id][0])
    assert holds == [60.0, 120.0, 120.0]
    assert fake_client.model_option_calls == 5
    # Asked again once the hold is up; this fetch succeeds and clears the hold.
    now[0] += 120.0
    fake_client.healthy = True
    await snapshot()
    assert fake_client.model_option_calls == 6
    assert await snapshot(refresh_state=False) == ["gpt-5.4"]
    assert fake_client.model_option_calls == 6
    assert session_id not in _mod._model_options_failure_hold


class _CatalogResponse:
    """A runner response with a JSON body."""

    def __init__(self, payload: dict[str, object], *, status_code: int = 200) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict[str, object]:
        return self._payload


class _StalledRelayStream:
    """The relay's event stream: one heartbeat, then nothing until cancelled."""

    async def __aenter__(self) -> _StalledRelayStream:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_text(self) -> AsyncIterator[str]:
        yield 'data: {"type": "session.heartbeat"}\n\n'
        await asyncio.Event().wait()


class _CatalogRunner:
    """A runner whose catalog is a 503 or one model, answered once its gate (if any) opens."""

    def __init__(self, *, healthy: bool, gate: asyncio.Event | None = None) -> None:
        self.healthy = healthy
        self.gate = gate
        self.model_option_calls = 0

    def stream(self, method: str, path: str, *, timeout: object) -> _StalledRelayStream:
        return _StalledRelayStream()

    async def get(self, url: str, timeout: float = 5.0) -> _CatalogResponse:
        if not url.endswith("/model-options"):
            return _CatalogResponse({"status": "idle"})
        self.model_option_calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if not self.healthy:
            return _CatalogResponse({"error": "refused"}, status_code=503)
        return _CatalogResponse(
            {
                "models": [
                    {"id": "gpt-5.4", "model": "databricks-gpt-5-4", "displayName": "GPT-5.4"}
                ]
            }
        )


def _codex_catalog_session(
    monkeypatch: pytest.MonkeyPatch, session_id: str
) -> tuple[Conversation, _ConversationStore]:
    """A codex-native session with clean catalog state, one fetch attempt and a frozen clock."""
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import helpers as _helpers

    _mod._session_status_cache.clear()
    _mod._model_options_cache.clear()
    _mod._model_options_inflight.clear()
    _mod._model_options_failure_hold.clear()
    _mod._runner_relay_tasks.pop(session_id, None)
    monkeypatch.setattr(_mod, "_MODEL_OPTIONS_RETRY_DELAYS_S", ())
    monkeypatch.setattr(_helpers, "_model_options_hold_clock", lambda: 1000.0)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)
    conv = Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        labels={
            _mod._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _mod._CODEX_NATIVE_WRAPPER_LABEL_VALUE,
        },
    )
    store = _ConversationStore([_message_item("item_1", "hi")], conversations={session_id: conv})
    return conv, store


@pytest.mark.asyncio
@pytest.mark.parametrize("old_fetch", ["failed", "pending"])
async def test_binding_a_new_runner_clears_the_model_options_hold(
    monkeypatch: pytest.MonkeyPatch, old_fetch: str
) -> None:
    """
    A runner that binds after the old one's relay already ended is asked at once.

    The old runner's fetch either already failed and left a hold, or is still waiting
    on the old runner and fails after the rebind. The clock doesn't move.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import helpers as _helpers

    session_id = "d52b7c1e9f0a4b6c8d2e4f6a8b0c1d3e"
    _conv, conv_store = _codex_catalog_session(monkeypatch, session_id)

    async def snapshot() -> list[str]:
        snap = await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
        if (task := _mod._model_options_inflight.get(session_id)) is not None:
            await task
            await asyncio.sleep(0)  # let the fetch's done callback clear it
        return [option.id for option in snap.model_options]

    gate = asyncio.Event() if old_fetch == "pending" else None
    old = _CatalogRunner(healthy=False, gate=gate)
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: old)
    if gate is None:
        await snapshot()
        assert _helpers._model_options_held(session_id)
    else:
        await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
        old_task = _mod._model_options_inflight[session_id]
        await asyncio.sleep(0)  # the fetch is now waiting on the old runner
    assert old.model_option_calls == 1

    # No relay is left for the old runner; the replacement binds.
    replacement = _CatalogRunner(healthy=True)
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: replacement)
    handle = _mod._ensure_runner_relay(session_id, "runner-replacement", replacement)  # type: ignore[arg-type]
    assert handle is not None
    try:
        if gate is not None:
            # The old runner answers its fetch's 503 only after the rebind.
            gate.set()
            await asyncio.gather(old_task, return_exceptions=True)
            await asyncio.sleep(0)
        await snapshot()
        assert replacement.model_option_calls == 1
        assert await snapshot() == ["gpt-5.4"]
    finally:
        handle.task.cancel()
        await asyncio.gather(handle.task, return_exceptions=True)
        _mod._runner_relay_tasks.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_a_cancelled_catalog_fetch_leaves_its_replacement_tracked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A rebind's cancelled fetch, cleaned up a loop turn later, keeps the replacement tracked.

    On a runner reconnect, the rebind cancels the old runner's fetch, and the routing
    prefetch starts the new runner's before the loop yields. The cancelled fetch's
    done callback runs after that. If it dropped the replacement's entry, a snapshot
    would start a second fetch, and the next rebind couldn't cancel the replacement,
    whose failure would put back the hold that rebind cleared.
    """
    import dataclasses

    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as _mod
    from omnigent.server.routes._sessions import helpers as _helpers

    async def _no_runner_catalog(*_args: object) -> None:
        return None

    session_id = "5e0c3a7b1d9f4e2a8c6b0d4f2a8e6c1b"
    conv, conv_store = _codex_catalog_session(monkeypatch, session_id)
    # Only the picker catalog is under test, not routing's own runner catalog.
    monkeypatch.setattr(
        "omnigent.server.smart_routing.prefetch_runner_catalog", _no_runner_catalog
    )
    old = _CatalogRunner(healthy=False, gate=asyncio.Event())
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: old)
    await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
    old_fetch = _mod._model_options_inflight[session_id]
    await asyncio.sleep(0)  # the fetch is now waiting on the old runner

    replacement_gate = asyncio.Event()
    replacement = _CatalogRunner(healthy=False, gate=replacement_gate)
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: replacement)
    handles = [_mod._ensure_runner_relay(session_id, "runner-replacement", replacement)]  # type: ignore[arg-type]
    # What the reconnect does right after the rebind, before the loop yields.
    _mod.prefetch_session_routing_catalogs(
        session_id,
        dataclasses.replace(conv, cost_control_mode_override="on"),
        replacement,  # type: ignore[arg-type]
    )
    replacement_fetch = _mod._model_options_inflight[session_id]
    try:
        await asyncio.gather(old_fetch, return_exceptions=True)
        await asyncio.sleep(0)  # the cancelled fetch's done callback has run
        assert _mod._model_options_inflight.get(session_id) is replacement_fetch
        await _get_session_snapshot(conv_store, session_id)  # type: ignore[arg-type]
        await asyncio.sleep(0)
        assert replacement.model_option_calls == 1

        # The next rebind cancels the replacement, so its 503 can't hold the third runner off.
        third = _CatalogRunner(healthy=True)
        monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: third)
        handles.append(_mod._ensure_runner_relay(session_id, "runner-third", third))  # type: ignore[arg-type]
        replacement_gate.set()
        await asyncio.gather(replacement_fetch, return_exceptions=True)
        await asyncio.sleep(0)
        assert replacement_fetch.cancelled()
        assert not _helpers._model_options_held(session_id)
    finally:
        relays = [handle.task for handle in handles if handle is not None]
        for relay in relays:
            relay.cancel()
        await asyncio.gather(*relays, return_exceptions=True)
        _mod._runner_relay_tasks.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_session_snapshot_prefers_router_over_singleton(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When both the router and the legacy singleton are wired, the
    router wins — it knows the per-conversation runner affinity, the
    singleton is process-wide and only correct in single-runner mode.
    """
    from omnigent.runner.routing import RoutedRunner
    from omnigent.server.routes import sessions as _mod

    _mod._session_status_cache.clear()

    class _Response:
        def __init__(self, status: str) -> None:
            self.status_code = 200
            self._status = status

        def json(self) -> dict[str, str]:
            return {"status": self._status}

    class _Client:
        def __init__(self, status: str) -> None:
            self._status = status
            self.get_calls: list[str] = []

        async def get(self, url: str, timeout: float = 5.0) -> _Response:
            self.get_calls.append(url)
            return _Response(self._status)

    router_client = _Client("running")
    singleton_client = _Client("idle")

    class _FakeRouter:
        def client_for_session_resources(
            self,
            conversation_id: str,
            *,
            conversation: Conversation | None = None,
        ) -> RoutedRunner:
            """Mirrors the real router's already-authorized-row parameter."""
            del conversation_id, conversation
            return RoutedRunner(runner_id="runner_test", client=router_client)  # type: ignore[arg-type]

    monkeypatch.setattr(
        "omnigent.runtime.get_runner_router",
        lambda: _FakeRouter(),
    )
    monkeypatch.setattr(
        "omnigent.runtime.get_runner_client",
        lambda: singleton_client,
    )

    conv_store = _ConversationStore([_message_item("item_1", "hi")])
    snapshot = await _get_session_snapshot(
        conv_store,
        "1cef6d7d1ef0c577c6ccfc690e5bc8ed",  # type: ignore[arg-type]
    )

    assert snapshot.status == "running"
    assert router_client.get_calls == [
        "/v1/sessions/1cef6d7d1ef0c577c6ccfc690e5bc8ed",
    ]
    assert singleton_client.get_calls == [], (
        "singleton should not have been queried when the router resolved a client"
    )


@dataclass
class _PublishedUsage:
    """One ``session.usage`` event captured from the session stream.

    :param conversation_id: Conversation the event was published to.
    :param event: The serialized ``SessionUsageEvent`` payload.
    """

    conversation_id: str
    event: dict[str, object]


@dataclass
class _UsageStreamRecorder:
    """Captures ``session_stream.publish`` calls for assertions.

    :param published: Every ``(conversation_id, event)`` publish, in order.
    """

    published: list[_PublishedUsage] = field(default_factory=list)

    def publish(self, conversation_id: str, event: dict[str, object]) -> None:
        self.published.append(_PublishedUsage(conversation_id=conversation_id, event=event))


def _graph_conv(
    conv_id: str,
    *,
    root: str,
    parent: str | None,
    cost: float | None,
    tokens: dict[str, float] | None = None,
    by_model: dict[str, dict[str, float]] | None = None,
) -> Conversation:
    """Build a spawn-tree conversation with optional priced ``session_usage``.

    :param conv_id: This conversation's id, e.g. ``"ff5cac23d0beb79fad914046049f32ff"``.
    :param root: Shared spawn-tree root id (every node in a tree shares it).
    :param parent: Parent conversation id, or ``None`` for the tree root.
    :param cost: ``total_cost_usd`` to record, or ``None`` for an unpriced
        conversation (no cost key).
    :param tokens: Per-bucket token counts to record alongside the cost, e.g.
        ``{"input_tokens": 100, "output_tokens": 20}``. ``None`` records no
        token buckets.
    :param by_model: Nested per-model usage to record under ``by_model``, e.g.
        ``{"claude-sonnet-4-6": {"input_tokens": 100, "total_cost_usd": 0.1}}``.
        ``None`` records no per-model breakdown.
    """
    usage: dict[str, Any] = {} if cost is None else {"total_cost_usd": cost}
    if tokens is not None:
        usage.update(tokens)
    if by_model is not None:
        usage["by_model"] = by_model
    return Conversation(
        id=conv_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=root,
        parent_conversation_id=parent,
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        kind="default" if parent is None else "sub_agent",
        session_usage=usage,
    )


@pytest.mark.asyncio
async def test_session_snapshot_cost_sums_subagent_subtree() -> None:
    """A parent's displayed cost includes its sub-agents' spend.

    The snapshot seeds ``total_cost_usd`` from ``load_session_usage`` (the
    subtree sum), not the parent's own ``session_usage``. A sub-agent persists
    its spend on its own child conversation, so without the subtree sum the
    parent's badge would never reflect it.
    """
    parent = _graph_conv(
        "ead6d59a6b650d19dbdf61ec32426f4e",
        root="ead6d59a6b650d19dbdf61ec32426f4e",
        parent=None,
        cost=1.0,
    )
    child = _graph_conv(
        "ff5cac23d0beb79fad914046049f32ff",
        root="ead6d59a6b650d19dbdf61ec32426f4e",
        parent="ead6d59a6b650d19dbdf61ec32426f4e",
        cost=2.5,
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={
            "ead6d59a6b650d19dbdf61ec32426f4e": parent,
            "ff5cac23d0beb79fad914046049f32ff": child,
        },
    )

    snapshot = await _get_session_snapshot(conv_store, "ead6d59a6b650d19dbdf61ec32426f4e")  # type: ignore[arg-type]

    # 3.5 = parent $1.00 + sub-agent $2.50. If this reads 1.00, the snapshot
    # regressed to the parent's own session_usage and dropped the subtree sum —
    # a sub-agent burning budget would be invisible on the parent's badge.
    assert snapshot.total_cost_usd == 3.5


@pytest.mark.asyncio
async def test_session_snapshot_cost_is_own_usage_for_childless_session() -> None:
    """A session with no sub-agents shows exactly its own cost.

    Guards the fallback: a childless session's subtree is just itself, so the
    badge must equal the conversation's own ``total_cost_usd`` (not None/0).
    """
    solo = _graph_conv(
        "6d996c055256e5975b8e5683c4d77d47",
        root="6d996c055256e5975b8e5683c4d77d47",
        parent=None,
        cost=0.42,
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={"6d996c055256e5975b8e5683c4d77d47": solo},
    )

    snapshot = await _get_session_snapshot(conv_store, "6d996c055256e5975b8e5683c4d77d47")  # type: ignore[arg-type]

    # 0.42 = the session's own cost; no descendants to add.
    assert snapshot.total_cost_usd == 0.42


@pytest.mark.asyncio
async def test_session_snapshot_sums_by_model_over_subtree() -> None:
    """The snapshot's ``usage_by_model`` sums token buckets across the subtree.

    Mirrors the cost roll-up: each model's per-bucket counts on the parent's
    snapshot must include the sub-agent's tokens, so the per-model breakdown
    reflects the full spawn tree, not just the parent's own turns. When parent
    and child share the same model, their buckets must be summed.
    """
    parent = _graph_conv(
        "ead6d59a6b650d19dbdf61ec32426f4e",
        root="ead6d59a6b650d19dbdf61ec32426f4e",
        parent=None,
        cost=1.0,
        tokens={"input_tokens": 100, "output_tokens": 20},
        by_model={"model-a": {"input_tokens": 100, "output_tokens": 20, "total_cost_usd": 1.0}},
    )
    child = _graph_conv(
        "ff5cac23d0beb79fad914046049f32ff",
        root="ead6d59a6b650d19dbdf61ec32426f4e",
        parent="ead6d59a6b650d19dbdf61ec32426f4e",
        cost=2.5,
        tokens={"input_tokens": 400, "output_tokens": 80},
        by_model={"model-a": {"input_tokens": 400, "output_tokens": 80, "total_cost_usd": 2.5}},
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={
            "ead6d59a6b650d19dbdf61ec32426f4e": parent,
            "ff5cac23d0beb79fad914046049f32ff": child,
        },
    )

    snapshot = await _get_session_snapshot(conv_store, "ead6d59a6b650d19dbdf61ec32426f4e")  # type: ignore[arg-type]

    # The per-model buckets must be parent + child summed.
    assert snapshot.usage_by_model is not None
    assert snapshot.usage_by_model["model-a"].input_tokens == 500
    assert snapshot.usage_by_model["model-a"].output_tokens == 100
    assert snapshot.usage_by_model["model-a"].total_cost_usd == 3.5


@pytest.mark.asyncio
async def test_session_snapshot_usage_by_model_none_when_unrecorded() -> None:
    """An unpriced session with no per-model usage omits ``usage_by_model``.

    ``None`` (no row rendered) rather than an empty dict — an empty dict
    would imply models were tracked but none contributed.
    """
    solo = _graph_conv(
        "6d996c055256e5975b8e5683c4d77d47",
        root="6d996c055256e5975b8e5683c4d77d47",
        parent=None,
        cost=None,
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={"6d996c055256e5975b8e5683c4d77d47": solo},
    )

    snapshot = await _get_session_snapshot(conv_store, "6d996c055256e5975b8e5683c4d77d47")  # type: ignore[arg-type]

    assert snapshot.usage_by_model is None


@pytest.mark.asyncio
async def test_session_snapshot_usage_by_model_merges_differing_models() -> None:
    """The snapshot's ``usage_by_model`` folds in a sub-agent on a different model.

    A parent on ``model-a`` and a sub-agent on ``model-b`` must both appear in
    the parent's per-model breakdown, summed over the subtree and typed as
    :class:`ModelUsage`. Without the subtree merge a supervisor delegating to a
    differently-modeled worker would hide that model's spend.
    """
    parent = _graph_conv(
        "ead6d59a6b650d19dbdf61ec32426f4e",
        root="ead6d59a6b650d19dbdf61ec32426f4e",
        parent=None,
        cost=0.10,
        tokens={"input_tokens": 1000},
        by_model={"model-a": {"input_tokens": 1000, "total_cost_usd": 0.10}},
    )
    child = _graph_conv(
        "ff5cac23d0beb79fad914046049f32ff",
        root="ead6d59a6b650d19dbdf61ec32426f4e",
        parent="ead6d59a6b650d19dbdf61ec32426f4e",
        cost=0.04,
        tokens={"input_tokens": 150},
        by_model={"model-b": {"input_tokens": 150, "total_cost_usd": 0.04}},
    )
    conv_store = _ConversationStore(
        [_message_item("item_1", "hi")],
        conversations={
            "ead6d59a6b650d19dbdf61ec32426f4e": parent,
            "ff5cac23d0beb79fad914046049f32ff": child,
        },
    )

    snapshot = await _get_session_snapshot(conv_store, "ead6d59a6b650d19dbdf61ec32426f4e")  # type: ignore[arg-type]

    assert snapshot.usage_by_model is not None
    # Both models present (typed ModelUsage), each with its own attributed
    # tokens/cost. A missing "model-b" would mean the sub-agent's model was
    # dropped from the parent's per-model view.
    assert snapshot.usage_by_model["model-a"].input_tokens == 1000
    assert snapshot.usage_by_model["model-a"].total_cost_usd == 0.10
    assert snapshot.usage_by_model["model-b"].input_tokens == 150
    assert snapshot.usage_by_model["model-b"].total_cost_usd == 0.04


def test_publish_subtree_cost_to_ancestors_publishes_each_ancestor_subtree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child usage update re-publishes every ancestor's subtree cost.

    A sub-agent's spend lives on its own child conversation, so an ancestor's
    stored usage never moves — without this re-publish a parent's live badge
    would never reflect a running sub-agent. For a grandparent($1) →
    parent($2) → child($4) tree, updating the child must publish
    parent=$6 ({parent, child}) and grandparent=$7 ({all three}), and must NOT
    publish to the originating child.
    """
    g = _graph_conv(
        "8463f762110b86b1ba33ddf7a8fc1172",
        root="8463f762110b86b1ba33ddf7a8fc1172",
        parent=None,
        cost=1.0,
        tokens={"input_tokens": 10},
        by_model={"model-a": {"input_tokens": 10, "total_cost_usd": 1.0}},
    )
    p = _graph_conv(
        "b460374fc8e697b296708f52dc9d8179",
        root="8463f762110b86b1ba33ddf7a8fc1172",
        parent="8463f762110b86b1ba33ddf7a8fc1172",
        cost=2.0,
        tokens={"input_tokens": 20},
        by_model={"model-a": {"input_tokens": 20, "total_cost_usd": 2.0}},
    )
    c = _graph_conv(
        "405bfe154d5c0e795a2b87021bc897bf",
        root="8463f762110b86b1ba33ddf7a8fc1172",
        parent="b460374fc8e697b296708f52dc9d8179",
        cost=4.0,
        tokens={"input_tokens": 40},
        by_model={"model-a": {"input_tokens": 40, "total_cost_usd": 4.0}},
    )
    conv_store = _ConversationStore(
        [],
        conversations={
            "8463f762110b86b1ba33ddf7a8fc1172": g,
            "b460374fc8e697b296708f52dc9d8179": p,
            "405bfe154d5c0e795a2b87021bc897bf": c,
        },
    )
    recorder = _UsageStreamRecorder()
    monkeypatch.setattr(_sessions_mod, "session_stream", recorder)

    _publish_subtree_cost_to_ancestors(conv_store, "405bfe154d5c0e795a2b87021bc897bf")  # type: ignore[arg-type]

    by_conv = {pub.conversation_id: pub.event for pub in recorder.published}
    # Only the two ancestors are re-published — never the originating child.
    # A "conv_c" entry would mean the helper republished the node that already
    # got its own session.usage event (double broadcast); a missing ancestor
    # would mean the parent-to-root walk stopped early.
    assert set(by_conv) == {"b460374fc8e697b296708f52dc9d8179", "8463f762110b86b1ba33ddf7a8fc1172"}
    # parent subtree = parent $2 + child $4. A wrong value means the walk
    # summed the wrong subtree (parent-only, or the whole tree w/ grandparent).
    assert by_conv["b460374fc8e697b296708f52dc9d8179"]["total_cost_usd"] == 6.0
    # grandparent subtree = $1 + $2 + $4 (itself + both descendants).
    assert by_conv["8463f762110b86b1ba33ddf7a8fc1172"]["total_cost_usd"] == 7.0
    # The per-model breakdown rolls up the same subtree alongside the cost.
    assert (
        by_conv["b460374fc8e697b296708f52dc9d8179"]["usage_by_model"]["model-a"]["input_tokens"]
        == 60
    )
    assert (
        by_conv["8463f762110b86b1ba33ddf7a8fc1172"]["usage_by_model"]["model-a"]["input_tokens"]
        == 70
    )
    # The payload is a session.usage broadcast the web client renders as the badge.
    assert by_conv["b460374fc8e697b296708f52dc9d8179"]["type"] == "session.usage"


# ── _truncate_label ──────────────────────────────────────────────────────────


def test_truncate_label_long_value_fits_column() -> None:
    """Truncated output fits the column, keeps the head, and flags the cut."""
    long_value = "a" * (_LABEL_VALUE_MAX_LEN + 100)
    result = _truncate_label(long_value)
    assert len(result) == _LABEL_VALUE_MAX_LEN
    # The informative head is preserved and a marker signals the truncation.
    assert result.endswith("…")
    assert result[:-1] == long_value[: _LABEL_VALUE_MAX_LEN - 1]


def test_truncate_label_at_limit_no_marker() -> None:
    """A value exactly at the limit is kept verbatim — no spurious ellipsis."""
    value = "b" * _LABEL_VALUE_MAX_LEN
    result = _truncate_label(value)
    assert result == value
    assert not result.endswith("…")


def test_truncate_label_empty_string() -> None:
    """Empty string is returned unchanged (no off-by-one crash)."""
    assert _truncate_label("") == ""


# ── _truncate_error_message_label ────────────────────────────────────────────

_REJECTED_TUNNEL_ERROR = (
    "error: runner tunnel rejected by server (HTTP 401 persisted across 3 attempts); "
    "run `omnigent login https://omnigent.example.com/omnigent` to re-authenticate"
)
_TRACEBACK_LINES = (
    "Traceback (most recent call last):",
    *(f'  File "/venv/site-packages/pkg/module_{n}.py", line {n}, in call' for n in range(10)),
    "asyncio.exceptions.CancelledError",
)
_RUNNER_SHUTDOWN_LOG_LINES = (
    "INFO  10-28 23:03:02.662 debug_logging                    _post              | "
    "debug-log sink: first batch delivered to example.default.debug_logs (1 row(s))",
    "DEBUG 10-28 23:03:02.663 runner._zygote                   _flush_child       | "
    "flushing runner output",
    "WARN  10-28 23:03:02.664 debug_logging                    _diag              | "
    "debug-log sink: flush timed out",
)


def _runner_exit_report(summary: str, *tail_lines: str) -> str:
    """Build a host runner-exit report: summary, log-tail heading, tail lines."""
    return "\n".join([summary, RUNNER_LOG_TAIL_HEADING, *tail_lines])


@pytest.mark.parametrize(
    ("cause", "trailing_lines"),
    [
        pytest.param(_REJECTED_TUNNEL_ERROR, (), id="last-line"),
        pytest.param(_REJECTED_TUNNEL_ERROR, _RUNNER_SHUTDOWN_LOG_LINES[:1], id="debug-upload"),
        pytest.param(
            _REJECTED_TUNNEL_ERROR, ("", *_RUNNER_SHUTDOWN_LOG_LINES), id="shutdown-logs"
        ),
        pytest.param(
            "OSError: [Errno 28] No space left on device: '/tmp/runner-specs-example'",
            _RUNNER_SHUTDOWN_LOG_LINES,
            id="disk-full-traceback",
        ),
        pytest.param(
            "ERROR 10-28 23:03:02.660 runner._zygote _child_main | runner child failed",
            _RUNNER_SHUTDOWN_LOG_LINES,
            id="error-record",
        ),
    ],
)
def test_truncate_error_message_label_keeps_runner_exit_cause(
    cause: str, trailing_lines: tuple[str, ...]
) -> None:
    """Shutdown diagnostics must not displace the failure in a saved report."""
    summary = "runner process exited with code 1 (log on host: ~/logs/runner-a1.log)"
    report = _runner_exit_report(summary, *_TRACEBACK_LINES, cause, *trailing_lines)
    assert len(report) > _LABEL_VALUE_MAX_LEN

    result = _truncate_error_message_label(report)

    # The traceback is dropped; the line naming the cause survives whole.
    assert result == f"{summary}\n…\n{cause}"
    assert len(result) <= _LABEL_VALUE_MAX_LEN


@pytest.mark.parametrize("trailing_lines", [(), _RUNNER_SHUTDOWN_LOG_LINES])
def test_truncate_error_message_label_trims_an_oversized_last_line(
    trailing_lines: tuple[str, ...],
) -> None:
    """An oversized cause is trimmed so the summary's start still fits."""
    report = _runner_exit_report(
        "runner process exited with code 1 (log on host: ~/x.log)",
        "error: " + "y" * 400,
        *trailing_lines,
    )

    result = _truncate_error_message_label(report)

    assert len(result) == _LABEL_VALUE_MAX_LEN
    assert result.startswith("runner process exited with code 1")
    assert "…\n…\nerror: yyy" in result
    assert result.endswith("y…")


def test_truncate_error_message_label_keeps_last_log_when_no_cause_is_available() -> None:
    summary = "runner process exited with code 1"
    report = _runner_exit_report(summary, *_RUNNER_SHUTDOWN_LOG_LINES)

    result = _truncate_error_message_label(report)

    assert result == f"{summary}\n…\n{_RUNNER_SHUTDOWN_LOG_LINES[-1]}"
    assert len(result) <= _LABEL_VALUE_MAX_LEN


@pytest.mark.parametrize(
    "message",
    [
        pytest.param("Runner MCP execute failed: " + "x" * 300, id="no-log-tail"),
        pytest.param(_runner_exit_report("x" * 300, ""), id="empty-log-tail"),
    ],
)
def test_truncate_error_message_label_head_truncates_other_messages(message: str) -> None:
    """Without a runner log tail line to keep, the message keeps its head."""
    assert _truncate_error_message_label(message) == _truncate_label(message)


def test_truncate_error_message_label_short_report_unchanged() -> None:
    """A report that fits the column is stored verbatim, log tail included."""
    report = _runner_exit_report("runner process exited with code 1", "error: boom")
    assert _truncate_error_message_label(report) == report


# ── _persist_session_status_error_labels ─────────────────────────────────────


@pytest.mark.parametrize(
    ("response_id", "names", "expected"),
    [
        ("failed_turn", ["claude-native-ui"], "claude-native-ui"),
        ("failed_turn", ["claude-native-ui", "codex-native-ui"], None),
        ("other_turn", ["claude-native-ui"], None),
        (None, ["claude-native-ui"], None),
    ],
)
def test_status_error_identity_requires_an_unambiguous_response(
    response_id: str | None, names: list[str], expected: str | None
) -> None:
    from omnigent.entities import MessageData
    from omnigent.server.routes._sessions.helpers import _response_agent_name_from_store

    items = [
        SimpleNamespace(
            response_id="failed_turn",
            data=MessageData(role="assistant", agent=name, content=[]),
        )
        for name in names
    ]
    store = SimpleNamespace(list_items=lambda *args, **kwargs: SimpleNamespace(data=items))
    assert _response_agent_name_from_store(store, "session", response_id) == expected


@pytest.mark.asyncio
async def test_persist_error_labels_truncates_long_message() -> None:
    """A failure message longer than 256 chars is truncated before the store
    write, preventing the ``DataError`` that silently dropped the reason."""
    from omnigent.server.schemas import ErrorDetail

    captured: dict[str, dict[str, str]] = {}

    class _MockStore:
        def set_labels(self, session_id: str, updates: dict[str, str]) -> None:
            captured[session_id] = updates

    long_message = "Runner MCP execute failed: " + "x" * 300
    error = ErrorDetail(code="mcp_error", message=long_message)

    await _persist_session_status_error_labels(
        "0099dc8be6d82871e2e450424d46d1b7", error, _MockStore()
    )  # type: ignore[arg-type]

    stored = captured["0099dc8be6d82871e2e450424d46d1b7"]["omnigent.last_task_error_message"]
    assert len(stored) <= _LABEL_VALUE_MAX_LEN
    # The diagnostic prefix survives so the reload-visible reason is still useful.
    assert stored.startswith("Runner MCP execute failed: ")


@pytest.mark.asyncio
@pytest.mark.parametrize("trailing_lines", [(), _RUNNER_SHUTDOWN_LOG_LINES])
async def test_persist_error_labels_keeps_host_runner_exit_cause(
    tmp_path: Path, trailing_lines: tuple[str, ...]
) -> None:
    """A host's runner-exit report still names its cause once stored.

    The live failure event carries the whole report, but a reloaded session
    shows the stored label, so the runner's final error line must survive it.
    """
    from omnigent.host.connect import _runner_exit_error
    from omnigent.server.schemas import ErrorDetail

    log_path = tmp_path / "runner.log"
    log_path.write_text(
        "\n".join([*_TRACEBACK_LINES, _REJECTED_TUNNEL_ERROR, *trailing_lines]) + "\n"
    )
    captured: dict[str, dict[str, str]] = {}

    class _MockStore:
        def set_labels(self, session_id: str, updates: dict[str, str]) -> None:
            captured[session_id] = updates

    error = ErrorDetail(code="runner_failed_to_start", message=_runner_exit_error(1, log_path))
    assert len(error.message) > _LABEL_VALUE_MAX_LEN

    await _persist_session_status_error_labels(
        "d397345925f08ea06e7303c01686efff", error, _MockStore()
    )  # type: ignore[arg-type]

    stored = captured["d397345925f08ea06e7303c01686efff"]["omnigent.last_task_error_message"]
    assert len(stored) <= _LABEL_VALUE_MAX_LEN
    assert stored.startswith("runner process exited with code 1")
    assert stored.endswith(f"\n…\n{_REJECTED_TUNNEL_ERROR}")


@pytest.mark.asyncio
async def test_persist_error_labels_timestamp_and_recovery_preserve_activity(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failure occurrence and recovery leave the transcript timestamp unchanged."""
    from omnigent.server.routes._sessions import helpers
    from omnigent.server.schemas import ErrorDetail
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    error = ErrorDetail(code="runner_error", message="Process exited with code 1")

    for occurred_at in (conversation.updated_at + 60, conversation.updated_at + 120):
        monkeypatch.setattr(helpers.time, "time", lambda occurred_at=occurred_at: occurred_at)
        await _persist_session_status_error_labels(conversation.id, error, store)

        stored = store.get_conversation(conversation.id)
        assert stored is not None
        assert stored.labels["omnigent.last_task_error_message"] == error.message
        assert stored.labels["omnigent.last_task_error_code"] == error.code
        assert stored.labels["omnigent.last_task_error_at"] == str(occurred_at)
        assert stored.updated_at == conversation.updated_at

    await _persist_session_status_error_labels(conversation.id, None, store)

    recovered = store.get_conversation(conversation.id)
    assert recovered is not None
    assert recovered.labels["omnigent.last_task_error_at"] == ""
    assert all(
        value == ""
        for key, value in recovered.labels.items()
        if key.startswith("omnigent.last_task_error_")
    )
    assert recovered.updated_at == conversation.updated_at


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "keep_run_interruption", "expected"),
    [
        ("runner_disconnected", False, "1700000000"),
        ("runner_interrupted", False, "1700000000"),
        ("session_recovery_failed", False, "1700000000"),
        # A genuine task failure replaces an earlier interruption.
        ("runner_error", False, ""),
        # Any clear ends it, except a passive runner reconnect.
        (None, False, ""),
        (None, True, None),
    ],
)
async def test_persist_error_labels_marks_run_interruptions(
    monkeypatch: pytest.MonkeyPatch,
    code: str | None,
    keep_run_interruption: bool,
    expected: str | None,
) -> None:
    """Only host or runner loss marks a run interrupted; only a passive reconnect keeps it."""
    from omnigent.server.routes._sessions import helpers
    from omnigent.server.schemas import ErrorDetail
    from omnigent.stores.conversation_store import RUN_INTERRUPTED_AT_LABEL_KEY

    captured: dict[str, str] = {}

    class _MockStore:
        def set_labels(self, session_id: str, updates: dict[str, str]) -> None:
            captured.update(updates)

    monkeypatch.setattr(helpers.time, "time", lambda: 1_700_000_000)
    error = None if code is None else ErrorDetail(code=code, message="The turn stopped.")
    await _persist_session_status_error_labels(
        "cc33dd44ee55ff667788990011223344",
        error,
        _MockStore(),  # type: ignore[arg-type]
        keep_run_interruption=keep_run_interruption,
    )

    assert captured.get(RUN_INTERRUPTED_AT_LABEL_KEY) == expected


# ── _runner_reject_detail ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "status,payload,expected",
    [
        (
            503,
            {"error": "harness_spawn_failed", "detail": "harness spawn failed (see log)"},
            "harness_spawn_failed: harness spawn failed (see log)",
        ),
        (
            400,
            {"error": {"code": "invalid_input", "message": "unsupported harness configuration"}},
            "invalid_input: unsupported harness configuration",
        ),
        (
            400,
            {"error": {"code": "invalid_input", "message": "  "}, "detail": "policy rejected"},
            "invalid_input: policy rejected",
        ),
    ],
    ids=["flat-spawn-failure", "nested-policy-failure", "blank-nested-message-keeps-detail"],
)
def test_runner_reject_detail_combines_error_code_and_detail(
    status: int, payload: dict[str, object], expected: str
) -> None:
    """Flat and nested runner rejections retain a readable code and detail."""
    import httpx

    from omnigent.server.routes.sessions import _runner_reject_detail

    resp = httpx.Response(
        status,
        request=httpx.Request("POST", "http://runner/v1/sessions/conv_x/events"),
        json=payload,
    )
    assert _runner_reject_detail(resp) == expected


def test_runner_reject_detail_falls_back_through_code_body_and_status() -> None:
    """Each degraded body shape still yields a non-empty reason.

    The reason becomes the user-visible ``last_task_error``, so an
    error-code-only body, a non-JSON body, and an empty body must each
    produce something better than a bare "failed".
    """
    import httpx

    from omnigent.server.routes.sessions import _runner_reject_detail

    req = httpx.Request("POST", "http://runner/v1/sessions/conv_x/events")

    code_only = httpx.Response(501, request=req, json={"error": "not_implemented"})
    assert _runner_reject_detail(code_only) == "not_implemented"

    non_json = httpx.Response(400, request=req, text="bad request body")
    assert _runner_reject_detail(non_json) == "bad request body"

    empty = httpx.Response(503, request=req)
    assert _runner_reject_detail(empty) == "runner returned status 503"


def test_runner_reject_detail_tolerates_status_only_response_fake() -> None:
    """A fake exposing only ``status_code`` degrades to the status line.

    Runner-client stubs across the server tests return lightweight fakes
    without ``json()``; the helper must not raise on them.
    """
    from omnigent.server.routes.sessions import _runner_reject_detail

    class _Fake:
        status_code = 503

    assert _runner_reject_detail(_Fake()) == "runner returned status 503"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_persist_and_project_structured_error_round_trip() -> None:
    """Structured title/cause/remediation survive persist → project.

    A classified failure stores its friendly fields as labels, and
    ``_last_task_error_from_labels`` projects them back so a reload renders the
    same clear card instead of just code + message.
    """
    from omnigent.server.routes.sessions import _last_task_error_from_labels
    from omnigent.server.schemas import ErrorDetail

    captured: dict[str, dict[str, str]] = {}

    class _MockStore:
        def set_labels(self, session_id: str, updates: dict[str, str]) -> None:
            captured[session_id] = updates

    error = ErrorDetail(
        code="required_terminal_exited",
        message="Claude Code can't run as root\n\n...diagnostics...",
        title="Claude Code can't run as root",
        cause="The agent terminal exited immediately because Claude Code refuses ...",
        remediation="Run the host as a non-root user (uid != 0).",
    )
    await _persist_session_status_error_labels(
        "aa11bb22cc33dd44ee55ff6677889900", error, _MockStore(), agent_name="claude-native-ui"
    )  # type: ignore[arg-type]

    labels = captured["aa11bb22cc33dd44ee55ff6677889900"]
    projected = _last_task_error_from_labels(labels)
    assert projected == {
        "agent_name": "claude-native-ui",
        "code": "required_terminal_exited",
        "message": "Claude Code can't run as root\n\n...diagnostics...",
        "title": "Claude Code can't run as root",
        "cause": "The agent terminal exited immediately because Claude Code refuses ...",
        "remediation": "Run the host as a non-root user (uid != 0).",
    }


@pytest.mark.asyncio
async def test_persist_error_labels_clears_stale_structured_fields() -> None:
    """An unclassified failure must not inherit a prior failure's title/cause.

    The label store is upsert-only, so every persist writes all structured keys
    (empty when absent). An error with no title/cause/remediation therefore
    projects back to just code + message.
    """
    from omnigent.server.routes.sessions import _last_task_error_from_labels
    from omnigent.server.schemas import ErrorDetail

    captured: dict[str, dict[str, str]] = {}

    class _MockStore:
        def set_labels(self, session_id: str, updates: dict[str, str]) -> None:
            captured[session_id] = updates

    error = ErrorDetail(code="runner_error", message="turn setup failed")
    await _persist_session_status_error_labels(
        "bb22cc33dd44ee55ff66778899001122", error, _MockStore()
    )  # type: ignore[arg-type]

    labels = captured["bb22cc33dd44ee55ff66778899001122"]
    # All structured keys are written empty so a stale value can't leak.
    assert labels["omnigent.last_task_error_title"] == ""
    assert labels["omnigent.last_task_error_cause"] == ""
    assert labels["omnigent.last_task_error_remediation"] == ""
    assert labels["omnigent.last_task_error_agent_name"] == ""
    assert _last_task_error_from_labels(labels) == {
        "code": "runner_error",
        "message": "turn setup failed",
    }


async def test_snapshot_does_not_query_runner_skills_or_publish_skill_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import sessions as mod

    mod._session_status_cache.clear()
    calls: list[str] = []
    published: list[dict[str, object]] = []

    class Runner:
        async def get(self, url: str, **kwargs: Any) -> Any:
            calls.append(url)
            assert not url.endswith("/skills")

            class Response:
                status_code = 200

                def json(self) -> dict[str, str]:
                    return {"status": "idle"}

            return Response()

    class Stream:
        @staticmethod
        def publish(session_id: str, event: dict[str, object]) -> None:
            published.append(event)

    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: Runner())
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)
    monkeypatch.setattr(mod, "session_stream", Stream)
    snapshot = await _get_session_snapshot(_ConversationStore([]), "session-menu-independent")  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert "skills" not in snapshot.model_dump()
    assert "skills_status" not in snapshot.model_dump()
    assert all(not url.endswith("/skills") for url in calls)
    assert all(event.get("type") != "session.skills" for event in published)


@pytest.mark.parametrize("agent", [CODEX_NATIVE_CODING_AGENT, CLAUDE_NATIVE_CODING_AGENT])
@pytest.mark.parametrize("ownership", ["root", "mirror", "explicit_child"])
def test_native_terminal_fallback_respects_child_ownership(agent, ownership: str) -> None:
    parent_id = None if ownership == "root" else "parent"
    labels = {}
    if ownership == "mirror":
        labels = {"omnigent.wrapper": agent.wrapper_label + "-subagent"}
    elif ownership == "explicit_child":
        labels = {"omnigent.wrapper": agent.wrapper_label, "omnigent.ui": "terminal"}
    conversation = Conversation(
        id="session",
        root_conversation_id=parent_id or "session",
        parent_conversation_id=parent_id,
        agent_id="agent",
        created_at=0,
        updated_at=0,
        labels=labels,
    )
    response = _build_session_response(conversation, [], "running", agent_name=agent.agent_name)
    assert response.labels.get("omnigent.ui") == (None if ownership == "mirror" else "terminal")
    assert conversation.labels == labels

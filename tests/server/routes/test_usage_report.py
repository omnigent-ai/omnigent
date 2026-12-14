"""Tests for the ``GET /v1/usage`` report builder and its helpers."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.routes.usage import (
    _build_usage_report,
    _day_offset,
    _session_cost,
    _session_models,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from tests._helpers.statements import recorded_statements

_DAY = 86_400
# Agent ids are stored as 16-byte uuids, so tests use a valid 32-char hex id.
_AGENT_ID = "0123456789abcdef0123456789abcdef"


def test_day_offset() -> None:
    # Inclusive windows: today + the 6 prior days = a 7-day window.
    assert _day_offset("2026-07-22", days=6) == "2026-07-16"
    assert _day_offset("2026-07-22", days=29) == "2026-06-23"
    # Crosses a month boundary correctly.
    assert _day_offset("2026-07-01", days=1) == "2026-06-30"


def test_session_cost_priced() -> None:
    assert _session_cost({"total_cost_usd": 2.5}) == 2.5


def test_session_cost_unpriced_or_malformed() -> None:
    # Absent key (unpriced) and malformed values both read as 0.0.
    assert _session_cost({}) == 0.0
    assert _session_cost({"total_cost_usd": "oops"}) == 0.0


def test_session_models_faithful_no_collapse() -> None:
    # Per-model costs are projected verbatim — no alias collapsing, no
    # requirement that they sum to the session total (matches the web UI).
    usage = {
        "total_cost_usd": 14.03,
        "by_model": {
            "system.ai.claude-opus-4-8[1m]": {"total_cost_usd": 14.03},
            "system.ai.claude-sonnet-4-6[1m]": {"total_cost_usd": 12.36},
        },
    }
    assert _session_models(usage) == {
        "system.ai.claude-opus-4-8[1m]": 14.03,
        "system.ai.claude-sonnet-4-6[1m]": 12.36,
    }


def test_session_models_omits_unpriced_and_malformed() -> None:
    usage = {
        "by_model": {
            "claude-opus-4-8": {"total_cost_usd": 1.0},
            "unpriced-model": {"input_tokens": 100},  # no cost key -> omitted
            "bad-model": {"total_cost_usd": "nan-ish"},  # malformed -> omitted
        }
    }
    assert _session_models(usage) == {"claude-opus-4-8": 1.0}


@pytest.mark.parametrize("value", [None, {}, "not-a-dict", 5])
def test_session_models_missing(value: object) -> None:
    assert _session_models({"by_model": value}) == {}
    assert _session_models({}) == {}


def _add_session(
    store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ts: int,
    cost: float,
    by_model: dict[str, dict[str, float]],
    title: str,
) -> str:
    # create_conversation stamps updated_at from now_epoch; pin it so the
    # session lands at a specific time. set_session_usage does not touch it.
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
        lambda: ts,
    )
    conv = store.create_conversation(title=title, agent_id=_AGENT_ID)
    store.set_session_usage(conv.id, {"total_cost_usd": cost, "by_model": by_model})
    return conv.id


def test_build_usage_report_summary_from_daily_rollup(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    # The summary windows are sourced from the per-user daily rollup, NOT from
    # each session's last-activity time — so record spend directly on the
    # rollup, attributed to calendar days relative to "today".
    store.add_daily_cost(RESERVED_USER_LOCAL, "2026-07-22", 1.0)  # today
    store.add_daily_cost(RESERVED_USER_LOCAL, "2026-07-18", 2.0)  # within 7d
    store.add_daily_cost(RESERVED_USER_LOCAL, "2026-07-01", 4.0)  # within 30d
    store.add_daily_cost(RESERVED_USER_LOCAL, "2026-05-01", 8.0)  # older, all-time only

    # 1_784_678_400 == 2026-07-22T00:00:00Z. usage._utc_today reads now_epoch
    # from omnigent.db.utils, so patch it there.
    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: 1_784_678_400)
    report = _build_usage_report(store, None)

    assert report.cost_today == 1.0
    assert report.cost_last_7d == 3.0  # today + 2026-07-18
    assert report.cost_last_30d == 7.0  # + 2026-07-01
    assert report.total_cost_usd == 15.0  # + 2026-05-01
    # The legacy CLI report remains available while page-only details stay dark.
    assert report.daily_costs == []


def test_build_usage_report_includes_page_details_when_enabled(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    store.add_daily_cost(RESERVED_USER_LOCAL, "2026-07-22", 1.25)
    session_id = _add_session(
        store,
        monkeypatch,
        ts=1_784_678_400,
        cost=1.25,
        by_model={"model-a": {"total_cost_usd": 1.25}},
        title="page session",
    )
    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: 1_784_678_400)
    monkeypatch.setattr(
        "omnigent.server.routes.usage._resolve_session_harness",
        lambda _conv: "codex-native",
    )
    monkeypatch.setattr(
        "omnigent.server.routes.usage._resolve_llm_model",
        lambda _conv: "model-a",
    )

    report = _build_usage_report(store, None, include_page_details=True)

    assert [(item.day, item.cost_usd) for item in report.daily_costs] == [("2026-07-22", 1.25)]
    session = next(item for item in report.sessions if item.id == session_id)
    assert session.harness == "codex-native"
    assert session.llm_model == "model-a"


def test_build_usage_report_skips_page_resolution_while_disabled(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    _add_session(
        store,
        monkeypatch,
        ts=1_700_000_000,
        cost=1.0,
        by_model={},
        title="legacy session",
    )

    def _unexpected(_conv: object) -> str:
        pytest.fail("page-only metadata was resolved while usage_page was off")

    monkeypatch.setattr("omnigent.server.routes.usage._resolve_session_harness", _unexpected)
    monkeypatch.setattr("omnigent.server.routes.usage._resolve_llm_model", _unexpected)

    report = _build_usage_report(store, None)

    assert report.daily_costs == []
    assert report.sessions[0].harness is None
    assert report.sessions[0].llm_model is None


def test_build_usage_report_sessions_detail(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    now = 1_700_000_000

    recent = _add_session(
        store,
        monkeypatch,
        ts=now - 3600,
        cost=1.0,
        by_model={"claude-opus-4-8": {"total_cost_usd": 1.0}},
        title="recent",
    )
    older = _add_session(
        store,
        monkeypatch,
        ts=now - 3 * _DAY,
        cost=6.02,
        # Multi-model session whose per-model costs deliberately do NOT sum to
        # the session total (native cumulative attribution) — shown faithfully.
        by_model={
            "claude-opus-4-8": {"total_cost_usd": 6.02},
            "system.ai.claude-opus-4-8[1m]": {"total_cost_usd": 13.58},
        },
        title="older",
    )

    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: now)
    report = _build_usage_report(store, None)

    # Newest activity first; authoritative session cost + faithful per-model map.
    assert [s.id for s in report.sessions] == [recent, older]
    assert [s.cost_usd for s in report.sessions] == [1.0, 6.02]
    assert report.sessions[0].models == {"claude-opus-4-8": 1.0}
    assert report.sessions[1].models == {
        "claude-opus-4-8": 6.02,
        "system.ai.claude-opus-4-8[1m]": 13.58,
    }


def test_build_usage_report_empty(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    report = _build_usage_report(store, None)
    assert report.sessions == []
    assert report.cost_today == 0.0
    assert report.cost_last_7d == 0.0
    assert report.cost_last_30d == 0.0
    assert report.total_cost_usd == 0.0


def test_build_usage_report_unpriced_session(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    now = 1_700_000_000
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
        lambda: now,
    )
    # A session with no recorded usage: cost falls back to 0.0, no models.
    conv = store.create_conversation(title="bare", agent_id=_AGENT_ID)

    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: now)
    report = _build_usage_report(store, None)

    bare = next(s for s in report.sessions if s.id == conv.id)
    assert bare.cost_usd == 0.0
    assert bare.models == {}


def test_sum_daily_cost_range(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    store.add_daily_cost("alice", "2026-07-01", 1.0)
    store.add_daily_cost("alice", "2026-07-10", 2.0)
    store.add_daily_cost("alice", "2026-07-20", 4.0)
    store.add_daily_cost("bob", "2026-07-20", 100.0)  # other user, excluded

    assert store.sum_daily_cost("alice", "2026-07-10") == 6.0  # 10th + 20th
    assert store.sum_daily_cost("alice", "0000-00-00") == 7.0  # all-time
    assert store.sum_daily_cost("alice", "2026-08-01") == 0.0  # nothing in range
    assert store.sum_daily_cost("nobody", "0000-00-00") == 0.0


class _OneTreeAtATimeStore(SqlAlchemyConversationStore):
    """A store without the batched tree read, so the report reads each tree on its own."""

    def list_spawn_tree_usage_for_roots(self, root_conversation_ids: Any) -> None:
        return None


def _seed_spawn_trees(store: SqlAlchemyConversationStore, sessions: int) -> None:
    for index in range(sessions):
        root = store.create_conversation(title=f"session {index}", agent_id=_AGENT_ID)
        store.set_session_usage(
            root.id,
            {"total_cost_usd": index / 4, "by_model": {"model-a": {"total_cost_usd": index / 4}}},
        )
        if index % 2:
            child = store.create_conversation(
                kind="sub_agent",
                parent_conversation_id=root.id,
                agent_id=_AGENT_ID,
                labels={"harness": "codex-native"},
            )
            store.set_session_usage(
                child.id,
                {"total_cost_usd": 0.5, "by_model": {"model-b": {"total_cost_usd": 0.5}}},
            )
            grandchild = store.create_conversation(
                kind="sub_agent", parent_conversation_id=child.id, agent_id=_AGENT_ID
            )
            store.set_session_usage(grandchild.id, {"total_cost_usd": 0.25})
            # Archived sub-agents still hold spend, so the report counts them.
            store.update_conversation(grandchild.id, archived=True)
        if index == 2:
            # An archived session is left out of the report, its tree included.
            store.update_conversation(root.id, archived=True)


@pytest.mark.parametrize("include_page_details", [False, True])
def test_build_usage_report_batched_trees_match_one_tree_at_a_time(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, include_page_details: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    _seed_spawn_trees(store, 5)
    monkeypatch.setattr(
        "omnigent.server.routes.usage._resolve_session_harness",
        lambda conv: conv.labels.get("harness", "claude-native"),
    )
    monkeypatch.setattr("omnigent.server.routes.usage._resolve_llm_model", lambda _conv: "m")

    batched = _build_usage_report(store, None, include_page_details=include_page_details)
    one_by_one = _build_usage_report(
        _OneTreeAtATimeStore(db_uri), None, include_page_details=include_page_details
    )

    assert batched == one_by_one
    assert len(batched.sessions) == 4
    with_tree = next(s for s in batched.sessions if s.title == "session 3")
    assert with_tree.cost_usd == 0.75 + 0.5 + 0.25
    assert with_tree.models == {"model-a": 0.75, "model-b": 0.5}
    if include_page_details:
        assert with_tree.other_harnesses == ["codex-native"]


def test_build_usage_report_json_matches_one_tree_at_a_time_byte_for_byte(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report's JSON, not just its values, matches reading each tree on its own.

    Sums of float costs depend on the order the tree's members are added, and the
    per-model map keeps the order models first appear in, so a batched read that
    returned a tree's members in another order would change the bytes the client
    gets. The sub-agents here share a creation time, so their order comes from the
    store's tiebreaker, and their costs round differently in different orders.
    """
    monkeypatch.setattr(
        "omnigent.server.routes.usage._resolve_session_harness",
        lambda conv: conv.labels.get("harness", "claude-native"),
    )
    monkeypatch.setattr("omnigent.server.routes.usage._resolve_llm_model", lambda _conv: "m")
    store = SqlAlchemyConversationStore(db_uri)
    for index in range(3):
        root = store.create_conversation(title=f"tree {index}", agent_id=_AGENT_ID)
        store.set_session_usage(
            root.id, {"total_cost_usd": 0.1, "by_model": {"model-root": {"total_cost_usd": 0.1}}}
        )
        for child_index, cost in enumerate((0.2, 0.3, 0.7, 0.1, 0.4)):
            child = store.create_conversation(
                kind="sub_agent", parent_conversation_id=root.id, agent_id=_AGENT_ID
            )
            store.set_session_usage(
                child.id,
                {
                    "total_cost_usd": cost,
                    "by_model": {f"model-{(child_index + index) % 4}": {"total_cost_usd": cost}},
                },
            )

    batched = _build_usage_report(store, None, include_page_details=False)
    one_by_one = _build_usage_report(
        _OneTreeAtATimeStore(db_uri), None, include_page_details=False
    )

    assert len(batched.sessions) == 3
    assert batched.model_dump_json() == one_by_one.model_dump_json()


@pytest.mark.parametrize("include_page_details", [False, True])
def test_build_usage_report_json_is_unchanged_when_trees_reach_the_batched_read_limit(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, include_page_details: bool
) -> None:
    """Trees at or past the batched read's row limit give the same report bytes.

    With small limits, the page's trees span several batched member reads and some
    reach the row limit, which the store leaves out for the route to read one at a
    time. The report must not change either way. ``raising=False``: the limits are
    no-op names on stores that read every tree in one statement.
    """
    from omnigent.stores.conversation_store import sqlalchemy_store

    monkeypatch.setattr(sqlalchemy_store, "_TREE_USAGE_BATCH_ROWS", 4, raising=False)
    # Two roots per member read, so the page's six trees span three reads.
    monkeypatch.setattr(sqlalchemy_store, "_TREE_USAGE_BATCH_ROOTS", 2, raising=False)
    monkeypatch.setattr(
        "omnigent.server.routes.usage._resolve_session_harness",
        lambda conv: conv.labels.get("harness", "claude-native"),
    )
    monkeypatch.setattr("omnigent.server.routes.usage._resolve_llm_model", lambda _conv: "m")
    store = SqlAlchemyConversationStore(db_uri)
    # Members per tree, root included: under, at and past the limit of 4.
    for index, members in enumerate((1, 3, 4, 2, 7, 3)):
        root = store.create_conversation(title=f"tree {index}", agent_id=_AGENT_ID)
        store.set_session_usage(
            root.id, {"total_cost_usd": 0.1, "by_model": {"model-root": {"total_cost_usd": 0.1}}}
        )
        for child_index in range(members - 1):
            cost = (0.2, 0.3, 0.7, 0.1, 0.4, 0.6)[child_index]
            child = store.create_conversation(
                kind="sub_agent",
                parent_conversation_id=root.id,
                agent_id=_AGENT_ID,
                labels={"harness": "codex-native"} if child_index == 1 else None,
            )
            store.set_session_usage(
                child.id,
                {
                    "total_cost_usd": cost,
                    "by_model": {f"model-{(child_index + index) % 3}": {"total_cost_usd": cost}},
                },
            )
            if child_index == 0:
                store.update_conversation(child.id, archived=True)

    batched = _build_usage_report(store, None, include_page_details=include_page_details)
    one_by_one = _build_usage_report(
        _OneTreeAtATimeStore(db_uri), None, include_page_details=include_page_details
    )

    assert len(batched.sessions) == 6
    assert batched.model_dump_json() == one_by_one.model_dump_json()


def test_build_usage_report_reads_trees_in_a_fixed_number_of_statements(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    _seed_spawn_trees(store, 2)
    with recorded_statements(db_uri) as few:
        _build_usage_report(store, None)
    _seed_spawn_trees(store, 6)
    with recorded_statements(db_uri) as many:
        report = _build_usage_report(store, None)

    assert len(report.sessions) == 7
    # One listing page and one batched tree read, however many sessions it holds.
    assert len(many) == len(few)


def test_build_usage_report_reads_through_the_project_planes_guarded_store(db_uri: str) -> None:
    """The project plane mounts the usage route on its read-only conversation store."""
    from omnigent.planes.guards import CONVERSATION_READS, guard_store

    store = SqlAlchemyConversationStore(db_uri)
    _seed_spawn_trees(store, 4)
    guarded = guard_store(store, name="conversation", plane="project", reads=CONVERSATION_READS)

    assert _build_usage_report(guarded, None) == _build_usage_report(store, None)


class _PartialTreesStore(SqlAlchemyConversationStore):
    """Leaves every other root out of the batched read and serves one root without itself."""

    def list_spawn_tree_usage_for_roots(self, root_conversation_ids: Any) -> Any:
        trees = super().list_spawn_tree_usage_for_roots(root_conversation_ids)
        assert trees is not None
        served = {root: trees[root] for root in sorted(trees)[::2]}
        stale = next(iter(served))
        served[stale] = [member for member in served[stale] if member.id != stale]
        return served


@pytest.mark.parametrize("include_page_details", [False, True])
def test_build_usage_report_reads_trees_the_store_leaves_out_one_at_a_time(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, include_page_details: bool
) -> None:
    _seed_spawn_trees(SqlAlchemyConversationStore(db_uri), 6)
    monkeypatch.setattr(
        "omnigent.server.routes.usage._resolve_session_harness",
        lambda conv: conv.labels.get("harness", "claude-native"),
    )
    monkeypatch.setattr("omnigent.server.routes.usage._resolve_llm_model", lambda _conv: "m")

    partial = _build_usage_report(
        _PartialTreesStore(db_uri), None, include_page_details=include_page_details
    )
    one_by_one = _build_usage_report(
        _OneTreeAtATimeStore(db_uri), None, include_page_details=include_page_details
    )

    # A left-out root, and a served tree missing its own session, read the tree alone.
    assert partial == one_by_one
    assert len(partial.sessions) == 5

"""Tests for the ``GET /v1/usage`` report builder and its helpers."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, RESERVED_USER_LOCAL
from omnigent.server.routes.usage import (
    _build_usage_report,
    _day_offset,
    _forecast_cost,
    _session_cost,
    _session_models,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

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


# ── Server-side date range filtering ─────────────────────────────


def test_sum_daily_cost_with_until(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    store.add_daily_cost("alice", "2026-07-01", 1.0)
    store.add_daily_cost("alice", "2026-07-10", 2.0)
    store.add_daily_cost("alice", "2026-07-20", 4.0)

    assert store.sum_daily_cost("alice", "2026-07-01", "2026-07-10") == 3.0
    assert store.sum_daily_cost("alice", "2026-07-01", "2026-07-01") == 1.0
    assert store.sum_daily_cost("alice", "0000-00-00", "2026-07-15") == 3.0


def test_list_daily_costs_with_until(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    store.add_daily_cost("alice", "2026-07-01", 1.0)
    store.add_daily_cost("alice", "2026-07-10", 2.0)
    store.add_daily_cost("alice", "2026-07-20", 4.0)

    result = store.list_daily_costs("alice", "2026-07-01", "2026-07-15")
    assert result == [("2026-07-01", 1.0), ("2026-07-10", 2.0)]

    result_all = store.list_daily_costs("alice", "0000-00-00")
    assert len(result_all) == 3


def test_build_usage_report_with_date_filter(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    now = 1_784_678_400  # 2026-07-22

    # Old session (2026-07-01)
    _add_session(
        store,
        monkeypatch,
        ts=1_782_950_400,  # ~2026-07-02
        cost=5.0,
        by_model={},
        title="old session",
    )
    # Recent session (2026-07-20)
    _add_session(
        store,
        monkeypatch,
        ts=now - _DAY * 2,
        cost=2.0,
        by_model={},
        title="recent session",
    )

    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: now)

    # Filter to only recent days — should exclude the old session
    report = _build_usage_report(
        store,
        None,
        since="2026-07-19",
        until="2026-07-22",
    )
    assert all(s.title != "old session" for s in report.sessions)
    # Summary rollups remain unfiltered
    assert report.cost_today >= 0


# ── Cost alerts ──────────────────────────────────────────────────


_ALERT_ID = "abcdef0123456789abcdef0123456789"
_ALERT_ID_2 = "abcdef0123456789abcdef01234567aa"


def test_cost_alert_crud(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    user = "alice@example.com"

    # Create
    alert = store.create_cost_alert(_ALERT_ID, user, 5.0, "daily")
    assert alert["threshold_usd"] == 5.0
    assert alert["period"] == "daily"
    assert alert["enabled"] is True

    # List
    alerts = store.list_cost_alerts(user)
    assert len(alerts) == 1
    assert alerts[0]["id"] == _ALERT_ID

    # Update
    updated = store.update_cost_alert(_ALERT_ID, user, enabled=False)
    assert updated is not None
    assert updated["enabled"] is False

    updated2 = store.update_cost_alert(_ALERT_ID, user, threshold_usd=10.0)
    assert updated2 is not None
    assert updated2["threshold_usd"] == 10.0

    # Delete
    assert store.delete_cost_alert(_ALERT_ID, user) is True
    assert store.delete_cost_alert(_ALERT_ID, user) is False
    assert store.list_cost_alerts(user) == []


def test_cost_alert_update_not_found(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    assert store.update_cost_alert(_ALERT_ID_2, "alice", enabled=True) is None


def test_build_usage_report_alert_triggered(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    now = 1_784_678_400  # 2026-07-22
    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: now)

    store.add_daily_cost(RESERVED_USER_LOCAL, "2026-07-22", 10.0)
    store.create_cost_alert(_ALERT_ID, RESERVED_USER_LOCAL, 5.0, "daily")

    report = _build_usage_report(store, None)
    assert report.alert_triggered is True
    assert len(report.alerts) == 1


def test_build_usage_report_alert_not_triggered(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    now = 1_784_678_400
    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: now)

    store.add_daily_cost(RESERVED_USER_LOCAL, "2026-07-22", 1.0)
    store.create_cost_alert(_ALERT_ID, RESERVED_USER_LOCAL, 50.0, "daily")

    report = _build_usage_report(store, None)
    assert report.alert_triggered is False


# ── Forecasting ──────────────────────────────────────────────────


def test_forecast_cost_insufficient_data() -> None:
    assert _forecast_cost([]) is None
    assert _forecast_cost([("2026-07-01", 1.0)]) is None
    assert _forecast_cost([("2026-07-01", 1.0), ("2026-07-02", 2.0)]) is None


def test_forecast_cost_stable() -> None:
    data = [(f"2026-07-{i:02d}", 5.0) for i in range(1, 15)]
    result = _forecast_cost(data, days_ahead=10)
    assert result is not None
    assert result.trend == "stable"
    assert len(result.projected_daily) == 10
    assert result.projected_cost_30d > 0


def test_forecast_cost_increasing() -> None:
    data = [(f"2026-07-{i:02d}", float(i)) for i in range(1, 15)]
    result = _forecast_cost(data, days_ahead=30)
    assert result is not None
    assert result.trend == "increasing"


def test_forecast_cost_decreasing() -> None:
    data = [(f"2026-07-{i:02d}", float(15 - i)) for i in range(1, 15)]
    result = _forecast_cost(data, days_ahead=30)
    assert result is not None
    assert result.trend == "decreasing"


# ── Project breakdown ────────────────────────────────────────────


def test_build_usage_report_includes_projects_when_page_details(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    now = 1_700_000_000

    _add_session(
        store,
        monkeypatch,
        ts=now,
        cost=3.0,
        by_model={},
        title="project-session",
    )
    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: now)
    monkeypatch.setattr(
        "omnigent.server.routes.usage._resolve_session_harness",
        lambda _conv: "test-harness",
    )
    monkeypatch.setattr(
        "omnigent.server.routes.usage._resolve_llm_model",
        lambda _conv: "test-model",
    )

    report = _build_usage_report(store, None, include_page_details=True)
    # Sessions without a project_id get grouped under None
    assert len(report.projects) >= 1
    unfiled = next((p for p in report.projects if p.project_id is None), None)
    assert unfiled is not None
    assert unfiled.session_count >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_on", [True, False], ids=["caller-on", "caller-off"])
async def test_usage_applies_live_factory_access_before_loading_session_costs(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    caller_on: bool,
) -> None:
    from omnigent.server.feature_flags import Feature, FeatureFlags
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from tests._helpers.statements import recorded_statements
    from tests.server.test_factory_access import (
        AS_ALICE,
        AS_BOB,
        _app,
        _client,
        _file,
        _set_opt_in,
        _shares,
    )
    from tests.server.test_project_access_provider import AGENT_ID, ALICE, BOB, _seed_session

    admin = "admin@example.com"
    enabled = {ALICE, BOB} if caller_on else {ALICE}
    deployment_on = True

    class LiveFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id in enabled

        def may_be_enabled(self, feature: Feature) -> bool:
            return deployment_on

    app, _provider = _app(db_uri, tmp_path, LiveFlags())
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(admin, is_admin=True)

    async def seed_project_session(
        client: httpx.AsyncClient, *, name: str, cost: float, shared: bool
    ) -> tuple[str, str]:
        session_id = _seed_session(db_uri, ALICE)
        created = await client.post("/v1/projects", json={"name": name}, headers=AS_ALICE)
        assert created.status_code == 200, created.text
        project_id = created.json()["id"]
        await _file(client, session_id, project_id)
        _set_opt_in(db_uri, project_id, enabled=True)
        if shared:
            _shares(db_uri, project_id, LEVEL_READ)
        # Deliberately stale session grants: a live Factory project decides whether they count.
        for grantee in (BOB, admin):
            permissions.grant(grantee, session_id, LEVEL_READ)
        conversations.set_session_usage(session_id, {"total_cost_usd": cost})
        return session_id, project_id

    async def usage(headers: dict[str, str]) -> tuple[dict[str, float], list[str]]:
        with recorded_statements(db_uri) as statements:
            response = await client.get("/v1/usage", headers=headers)
        assert response.status_code == 200, response.text
        listed = {row["id"]: row["cost_usd"] for row in response.json()["sessions"]}
        return listed, list(statements)

    def project_reads(statements: list[str]) -> list[int]:
        return [
            i for i, sql in enumerate(statements) if sql.lstrip().startswith("SELECT projects.")
        ]

    try:
        async with _client(app) as client:
            unfiled = _seed_session(db_uri, BOB)
            conversations.set_session_usage(unfiled, {"total_cost_usd": 0.5})
            plain, plain_statements = await usage(AS_BOB)
            shared, _ = await seed_project_session(client, name="Shared", cost=1.25, shared=True)
            unshared, unshared_project = await seed_project_session(
                client, name="Unshared", cost=2.5, shared=False
            )
            # Bob's own session in a project he isn't shared on keeps its owner grant.
            mine = conversations.create_conversation(
                agent_id=AGENT_ID, project_id=unshared_project
            ).id
            permissions.grant(BOB, mine, LEVEL_OWNER)
            conversations.set_session_usage(mine, {"total_cost_usd": 3.0})
            orphaned, orphaned_project = await seed_project_session(
                client, name="Deleted", cost=4.0, shared=False
            )
            assert SqlAlchemyProjectStore(db_uri).delete(orphaned_project, user_id=ALICE)
            bob, bob_statements = await usage(AS_BOB)
            alice, _ = await usage(AS_ALICE)
            as_admin, admin_statements = await usage({"X-Forwarded-Email": admin})
            _set_opt_in(db_uri, unshared_project, enabled=False)
            after_opt_out, _ = await usage(AS_BOB)
            enabled.discard(ALICE)
            owner_off, owner_off_statements = await usage(AS_BOB)
            _set_opt_in(db_uri, unshared_project, enabled=True)
            enabled.add(ALICE)
            deployment_on = False
            gate_off, gate_off_statements = await usage(AS_BOB)
    finally:
        app.state.factory.close()

    # A page without filed sessions reads nothing more than main.
    assert plain == {unfiled: 0.5}
    assert not any("users.is_admin" in sql for sql in plain_statements)
    # Usage follows Alice's project ACL, whatever Bob's own flag; a deleted project's
    # session keeps its grant. The page's projects are read once for both decisions,
    # then the admin flag on the same connection.
    assert bob == {unfiled: 0.5, shared: 1.25, mine: 3.0, orphaned: 4.0}
    (projects_at,) = project_reads(bob_statements)
    assert "users.is_admin" in bob_statements[projects_at + 1]
    assert set(alice) == set(as_admin) == {shared, unshared, orphaned}
    assert set(after_opt_out) == {unfiled, shared, unshared, mine, orphaned}
    # An admin's stored grants still count, so the admin's page reads no grants.
    assert not any(
        sql.lstrip().startswith("SELECT session_permissions.") for sql in admin_statements
    )
    # With no project live, the page reads only its projects: no admin flag, no grants.
    assert set(owner_off) == {unfiled, shared, unshared, mine, orphaned}
    assert len(project_reads(owner_off_statements)) == 1
    assert not any("users.is_admin" in sql for sql in owner_off_statements)
    assert not any(
        sql.lstrip().startswith("SELECT session_permissions.") for sql in owner_off_statements
    )
    # With the deployment gate off, stored grants count again and nothing more is read.
    assert set(gate_off) == {unfiled, shared, unshared, mine, orphaned}
    assert not any("users.is_admin" in sql for sql in gate_off_statements)
    assert project_reads(gate_off_statements) == []

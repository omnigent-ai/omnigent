"""Engine routing of the per-user daily cost-budget ASK approval.

The daily cost-budget policy emits its approved-checkpoint write under
the reserved ``USER_DAILY_ASK_APPROVED_STATE_KEY``. The engine must
route that to the session owner's ``user_daily_cost.ask_approved_usd``
(per user+day) — NOT the per-conversation ``session_state`` — so an
approval persists across the user's sessions. These tests exercise the
public ``PolicyEngine.apply_state_updates`` against a real store.
"""

from __future__ import annotations

from datetime import date

import pytest

from omnigent.db.utils import now_epoch, utc_day
from omnigent.policies.builtins.cost import user_daily_cost_budget, user_period_cost_budget
from omnigent.policies.function import FunctionPolicy
from omnigent.policies.schema import USER_DAILY_ASK_APPROVED_STATE_KEY
from omnigent.policies.types import EvaluationContext
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.spec.types import (
    FunctionPolicySpec,
    FunctionRef,
    Phase,
    PhaseSelector,
    PolicyAction,
    StateUpdate,
    StateUpdateAction,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.utc_clock import freeze_utc_day


def _engine_with_owner(
    conversation_store: SqlAlchemyConversationStore, db_uri: str, owner: str
) -> tuple[PolicyEngine, str]:
    """
    Create a conversation owned by *owner* and a minimal engine on it.

    :param conversation_store: Store fixture.
    :param db_uri: DB URI (for the permission store).
    :param owner: The user to grant LEVEL_OWNER, e.g. ``"alice@example.com"``.
    :returns: ``(engine, conversation_id)``.
    """
    conv = conversation_store.create_conversation()
    perms = SqlAlchemyPermissionStore(db_uri)
    perms.ensure_user(owner)
    perms.grant(owner, conv.id, 4)  # LEVEL_OWNER
    engine = PolicyEngine(
        policies=[],
        label_defs={},
        ask_timeout=30,
        conversation_id=conv.id,
        initial_labels={},
        conversation_store=conversation_store,
    )
    return engine, conv.id


def test_daily_ask_key_routes_to_user_daily_store(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """The reserved daily key lands in user_daily_cost, not session_state."""
    owner = "alice@example.com"
    engine, _ = _engine_with_owner(conversation_store, db_uri, owner)

    engine.apply_state_updates(
        [
            StateUpdate(
                key=USER_DAILY_ASK_APPROVED_STATE_KEY, action=StateUpdateAction.SET, value=0.05
            )
        ],
        approved=True,
    )

    today = utc_day(now_epoch())
    state = conversation_store.get_daily_cost_state(owner, today)
    # Routed to the per-user+day store...
    assert state["ask_approved_usd"] == pytest.approx(0.05)
    # ...and NOT leaked into the per-conversation session_state (which
    # would make the approval session-scoped, defeating the daily intent).
    assert USER_DAILY_ASK_APPROVED_STATE_KEY not in engine.session_state


def test_non_daily_key_still_goes_to_session_state(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """A normal state key keeps landing in session_state (regression guard)."""
    owner = "bob@example.com"
    engine, _ = _engine_with_owner(conversation_store, db_uri, owner)

    engine.apply_state_updates(
        [StateUpdate(key="call_count", action=StateUpdateAction.SET, value=3)]
    )

    # Normal key in session_state; daily store untouched (no row written).
    assert engine.session_state.get("call_count") == 3
    state = conversation_store.get_daily_cost_state(owner, utc_day(now_epoch()))
    assert state == {"cost_usd": 0.0, "ask_approved_usd": 0.0}


@pytest.mark.asyncio
async def test_approval_updates_in_memory_so_same_engine_does_not_reask(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """After an approval, a 2nd evaluate on the SAME engine must not re-ASK.

    Regression guard for the in-memory snapshot update: the daily policy
    persists the approval to the store AND must refresh the engine's
    in-memory ``user_daily_cost`` (mirroring how the session policy keeps
    ``session_state`` current). Without that refresh, a second tool call
    evaluated by the same engine instance would inject the stale
    pre-approval snapshot and re-ASK the checkpoint just approved.
    """
    owner = "carol@example.com"
    conv = conversation_store.create_conversation()
    perms = SqlAlchemyPermissionStore(db_uri)
    perms.ensure_user(owner)
    perms.grant(owner, conv.id, 4)  # LEVEL_OWNER

    policy = FunctionPolicy(
        FunctionPolicySpec(
            name="daily",
            on=[PhaseSelector(phase=Phase.TOOL_CALL, tool_name=None)],
            function=FunctionRef(path="omnigent.policies.builtins.cost.user_daily_cost_budget"),
        ),
        user_daily_cost_budget(max_cost_usd=5.0, ask_thresholds_usd=[2.0]),
    )
    engine = PolicyEngine(
        policies=[policy],
        label_defs={},
        ask_timeout=30,
        conversation_id=conv.id,
        initial_labels={},
        # $3 today, nothing approved yet → first tool call crosses the $2 checkpoint.
        initial_user_daily_cost=[{"cost_usd": 3.0, "ask_approved_usd": 0.0}],
        conversation_store=conversation_store,
    )
    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={"name": "sys_os_shell", "arguments": {}},
        tool_name="sys_os_shell",
    )

    first = await engine.evaluate(ctx)
    assert first.action == PolicyAction.ASK  # crosses $2, not yet approved

    # Approve: applies the ASK's reserved daily state-update.
    engine.apply_state_updates(first.state_updates, approved=True)

    second = await engine.evaluate(ctx)
    # WITHOUT the in-memory refresh this would ASK again (stale snapshot);
    # WITH it, the $2 checkpoint is approved → ALLOW.
    assert second.action == PolicyAction.ALLOW


def _tool_call_policy(name: str, path: str, evaluate: object) -> FunctionPolicy:
    return FunctionPolicy(
        FunctionPolicySpec(
            name=name,
            on=[PhaseSelector(phase=Phase.TOOL_CALL, tool_name=None)],
            function=FunctionRef(path=path),
        ),
        evaluate,
    )


def _engine_over_two_days(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
    owner: str,
    policies: list[FunctionPolicy],
    daily_costs: dict[date, float],
) -> PolicyEngine:
    """Build an engine seeded, as the builder does, with the owner's days since the earliest."""
    conv = conversation_store.create_conversation()
    perms = SqlAlchemyPermissionStore(db_uri)
    perms.ensure_user(owner)
    perms.grant(owner, conv.id, 4)  # LEVEL_OWNER
    for day, cost in daily_costs.items():
        conversation_store.add_daily_cost(owner, day.isoformat(), cost)
    return PolicyEngine(
        policies=policies,
        label_defs={},
        ask_timeout=30,
        conversation_id=conv.id,
        initial_labels={},
        initial_user_daily_cost=conversation_store.list_daily_cost_states(
            owner, min(daily_costs).isoformat()
        ),
        conversation_store=conversation_store,
    )


_TOOL_CALL = EvaluationContext(
    phase=Phase.TOOL_CALL,
    content={"name": "sys_os_shell", "arguments": {}},
    tool_name="sys_os_shell",
)
_TODAY = date(2026, 8, 26)
_EARLIER_THIS_MONTH = date(2026, 8, 24)


@pytest.mark.asyncio
async def test_daily_approval_refreshes_todays_record_beside_earlier_day(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freeze_utc_day(monkeypatch, _TODAY)
    injected: list[list[dict]] = []

    def record_injected_days(event: dict) -> dict:
        injected.append(event["context"]["user_daily_cost"])
        return {"result": "ALLOW"}

    engine = _engine_over_two_days(
        conversation_store,
        db_uri,
        "dave@example.com",
        [
            _tool_call_policy(
                "daily",
                "omnigent.policies.builtins.cost.user_daily_cost_budget",
                user_daily_cost_budget(max_cost_usd=5.0, ask_thresholds_usd=[2.0]),
            ),
            _tool_call_policy(
                "period",
                "omnigent.policies.builtins.cost.user_period_cost_budget",
                user_period_cost_budget(period="month", max_cost_usd=100.0),
            ),
            _tool_call_policy("injected_days", "tests.record_injected_days", record_injected_days),
        ],
        {_EARLIER_THIS_MONTH: 3.0, _TODAY: 3.0},
    )

    first = await engine.evaluate(_TOOL_CALL)
    assert first.action == PolicyAction.ASK
    engine.apply_state_updates(first.state_updates, approved=True)
    assert (await engine.evaluate(_TOOL_CALL)).action == PolicyAction.ALLOW

    approved_by_day = {day["day_utc"]: day["ask_approved_usd"] for day in injected[-1]}
    assert approved_by_day == {_EARLIER_THIS_MONTH.isoformat(): 0.0, _TODAY.isoformat(): 2.0}


@pytest.mark.asyncio
async def test_period_approval_before_spend_today_does_not_reask_on_same_engine(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freeze_utc_day(monkeypatch, _TODAY)
    engine = _engine_over_two_days(
        conversation_store,
        db_uri,
        "erin@example.com",
        [
            _tool_call_policy(
                "period",
                "omnigent.policies.builtins.cost.user_period_cost_budget",
                user_period_cost_budget(
                    period="month", max_cost_usd=100.0, ask_thresholds_usd=[50.0]
                ),
            )
        ],
        {_EARLIER_THIS_MONTH: 60.0},
    )

    first = await engine.evaluate(_TOOL_CALL)
    assert first.action == PolicyAction.ASK
    engine.apply_state_updates(first.state_updates, approved=True)

    second = await engine.evaluate(_TOOL_CALL)
    assert second.action == PolicyAction.ALLOW

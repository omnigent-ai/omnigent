"""Durable launch ownership, late usage and interrupted artifact publication."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from omnigent.db.db_models import (
    SqlConversationMetadata,
    SqlLaunchPricingContext,
    current_workspace_id,
    workspace_scope,
)
from omnigent.launch_pricing import LaunchPricingIdentity, LaunchPricingRates
from omnigent.server.launch_pricing import LaunchPricingService, LaunchReport, LaunchWritePending
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.launch_pricing import READY, RETIRING, StaleLaunchReport
from omnigent.stores.conversation_store.launch_usage import LaunchUsage
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@dataclass(frozen=True)
class PricingSession:
    store: SqlAlchemyConversationStore
    service: LaunchPricingService
    session_id: str
    admission_id: str


@pytest.fixture
def pricing_session(
    conversation_store: SqlAlchemyConversationStore, artifact_store: LocalArtifactStore
) -> PricingSession:
    conversation = conversation_store.create_conversation(runner_id="runner-pricing")
    ledger = conversation_store.launch_pricing
    assert ledger is not None
    return PricingSession(
        conversation_store,
        LaunchPricingService(ledger, artifact_store),
        conversation.id,
        ledger.begin_admission(conversation.id, "runner-pricing"),
    )


def _report(
    session: PricingSession,
    *,
    sequence: int = 1,
    provider_name: str | None = "selected-provider",
    input_rate: float = 10.0,
    admission_id: str | None = None,
    baseline: dict[str, int | float] | None = None,
    historical: bool = False,
) -> LaunchReport:
    return LaunchReport(
        admission_id=UUID(admission_id or session.admission_id),
        invocation_id=uuid4(),
        sequence=sequence,
        identity=LaunchPricingIdentity(
            harness="claude-sdk",
            provider_name=provider_name,
            rates=(
                LaunchPricingRates(input_per_million=input_rate, output_per_million=20)
                if provider_name is not None
                else None
            ),
        ),
        baseline=baseline or {},
        historical=historical,
    )


def _current_reference(session: PricingSession, session_id: str | None = None) -> str | None:
    with session.store._session("test_current_launch_reference") as database:
        return database.scalar(
            select(SqlConversationMetadata.launch_pricing_context_id).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == (session_id or session.session_id),
            )
        )


@pytest.mark.parametrize("historical", [False, True])
def test_lost_acknowledgement_cannot_reactivate_a_retired_launch(
    pricing_session: PricingSession,
    historical: bool,
) -> None:
    session = pricing_session
    first_report = _report(session)
    first = session.service.publish(session.session_id, "runner-pricing", first_report)
    second = session.service.publish(
        session.session_id, "runner-pricing", _report(session, sequence=2)
    )
    assert first != second
    assert _current_reference(session) == second
    assert (
        session.service.store.history_before(
            session.session_id, runner_id="runner-pricing", admission_id=session.admission_id
        )
        == 2
    )

    new_admission = session.service.store.begin_admission(session.session_id, "runner-pricing")
    assert new_admission != session.admission_id
    assert (
        session.service.store.history_before(
            session.session_id, runner_id="runner-pricing", admission_id=session.admission_id
        )
        is None
    )
    assert session.service.publish(session.session_id, "runner-pricing", first_report) == first
    assert _current_reference(session) == second
    assert (
        session.service.store.history_before(
            session.session_id, runner_id="runner-pricing", admission_id=new_admission
        )
        == 0
    )
    unseen_report = _report(session, sequence=1 if historical else 3, historical=historical)
    with pytest.raises(StaleLaunchReport, match="superseded"):
        session.service.publish(
            session.session_id,
            "runner-pricing",
            unseen_report,
        )
    if historical:
        newest = session.service.publish(
            session.session_id,
            "runner-pricing",
            _report(session, sequence=4, admission_id=new_admission),
        )
        reauthorized = unseen_report.model_copy(update={"admission_id": UUID(new_admission)})
        late = session.service.publish(session.session_id, "runner-pricing", reauthorized)
        assert late not in {first, second, newest}
        assert _current_reference(session) == newest
        assert (
            session.service.store.history_before(
                session.session_id, runner_id="runner-pricing", admission_id=new_admission
            )
            == 4
        )


def test_reused_admission_preserves_accepted_frontier(pricing_session: PricingSession) -> None:
    session = pricing_session
    report = _report(session, sequence=5)
    context = session.service.publish(session.session_id, "runner-pricing", report)
    for _ in range(2):
        assert (
            session.service.store.begin_admission(
                session.session_id, "runner-pricing", reuse_current=True
            )
            == session.admission_id
        )
        assert _current_reference(session) == context
        assert (
            session.service.store.history_before(
                session.session_id, runner_id="runner-pricing", admission_id=session.admission_id
            )
            == 5
        )
    with pytest.raises(StaleLaunchReport):
        session.service.publish(session.session_id, "runner-pricing", _report(session, sequence=4))
    with pytest.raises(StaleLaunchReport):
        session.service.store.begin_admission(
            session.session_id, "foreign-runner", reuse_current=True
        )
    assert session.service.publish(session.session_id, "runner-pricing", report) == context
    next_context = session.service.publish(
        session.session_id, "runner-pricing", _report(session, sequence=6)
    )
    assert next_context != context and _current_reference(session) == next_context
    session.service.store.close_session(session.session_id)
    with pytest.raises(StaleLaunchReport, match="closed"):
        session.service.store.begin_admission(
            session.session_id, "runner-pricing", reuse_current=True
        )


@pytest.mark.parametrize("historical", [False, True])
def test_out_of_order_launch_report_cannot_replace_newer_identity(
    pricing_session: PricingSession,
    historical: bool,
) -> None:
    session = pricing_session
    latest = session.service.publish(
        session.session_id, "runner-pricing", _report(session, sequence=2, input_rate=20)
    )
    report = _report(session, historical=historical)
    if historical:
        late = session.service.publish(session.session_id, "runner-pricing", report)
        assert late != latest
        assert session.service.publish(session.session_id, "runner-pricing", report) == late
        for context, response in [(late, "late-response"), (latest, "current-response")]:
            result = session.service.account_usage(
                session.session_id,
                context,
                LaunchUsage(
                    mode="delta",
                    report_id=response,
                    counts={"input_tokens": 1_000_000},
                ),
            )
        assert result is not None
        assert result.usage["input_tokens"] == 2_000_000
        assert result.usage["total_cost_usd"] == 30
        assert (
            session.service.store.history_before(
                session.session_id, runner_id="runner-pricing", admission_id=session.admission_id
            )
            == 2
        )
        for sequence in (2, 3):
            with pytest.raises(StaleLaunchReport, match="must precede"):
                session.service.publish(
                    session.session_id,
                    "runner-pricing",
                    _report(session, sequence=sequence, historical=True),
                )
        with pytest.raises(StaleLaunchReport, match="newer invocation"):
            session.service.publish(
                session.session_id,
                "runner-pricing",
                _report(session, sequence=2),
            )
        with pytest.raises(StaleLaunchReport, match="runner binding"):
            session.service.publish(
                session.session_id, "another-runner", _report(session, historical=True)
            )
        assert (
            session.service.store.history_before(
                session.session_id, runner_id="another-runner", admission_id=session.admission_id
            )
            is None
        )
        session.service.store.close_session(session.session_id)
        assert (
            session.service.store.history_before(
                session.session_id, runner_id="runner-pricing", admission_id=session.admission_id
            )
            is None
        )
        with pytest.raises(StaleLaunchReport, match="closed"):
            session.service.publish(
                session.session_id, "runner-pricing", _report(session, historical=True)
            )
    else:
        with pytest.raises(StaleLaunchReport, match="newer invocation"):
            session.service.publish(session.session_id, "runner-pricing", report)
    assert _current_reference(session) == latest


def test_launch_ownership_and_usage_are_workspace_and_session_scoped(
    pricing_session: PricingSession,
) -> None:
    session = pricing_session
    report = _report(session)
    context_id = session.service.publish(session.session_id, "runner-pricing", report)
    other = session.store.create_conversation(runner_id="runner-pricing")
    assert session.service.store.get(other.id, context_id) is None
    assert (
        session.service.store.history_before(
            other.id, runner_id="runner-pricing", admission_id=session.admission_id
        )
        is None
    )
    with workspace_scope(42):
        assert session.service.store.get(session.session_id, context_id) is None
        assert (
            session.service.store.history_before(
                session.session_id, runner_id="runner-pricing", admission_id=session.admission_id
            )
            is None
        )
        assert (
            session.service.store.account_usage(
                session.session_id,
                context_id,
                LaunchUsage(mode="delta", report_id="response", counts={}, reported_cost_usd=2),
                None,
            )
            is None
        )
        with pytest.raises(StaleLaunchReport, match="runner binding"):
            session.service.publish(session.session_id, "runner-pricing", report)
    assert _current_reference(session) == context_id


def test_unknown_native_provider_never_uses_a_configured_default(
    pricing_session: PricingSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = pricing_session
    context_id = session.service.publish(
        session.session_id, "runner-pricing", _report(session, provider_name=None)
    )
    monkeypatch.setattr("omnigent.llms.context_window.fetch_model_pricing", lambda _: None)
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.load_config",
        lambda: pytest.fail("an unknown launch must not invent a provider from current config"),
    )
    result = session.service.account_usage(
        session.session_id,
        context_id,
        LaunchUsage(
            mode="delta", report_id="response", model="custom-model", counts={"input_tokens": 100}
        ),
    )
    assert result is not None and result.applied
    assert result.usage["input_tokens"] == 100
    assert "total_cost_usd" not in result.usage


@pytest.mark.parametrize("failure", ["catalog", "artifact"])
def test_authoritative_usd_survives_estimation_failure(
    pricing_session: PricingSession, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    session = pricing_session
    context_id = session.service.publish(
        session.session_id, "runner-pricing", _report(session, provider_name=None)
    )

    def unavailable(*_args: object) -> None:
        raise RuntimeError("pricing unavailable")

    if failure == "artifact":
        monkeypatch.setattr(session.service.artifacts, "get", unavailable)
    else:
        monkeypatch.setattr("omnigent.llms.context_window.fetch_model_pricing", unavailable)
    result = session.service.account_usage(
        session.session_id,
        context_id,
        LaunchUsage(
            mode="delta",
            report_id="response",
            model="custom-model",
            counts={"input_tokens": 100},
            reported_cost_usd=3.25,
        ),
    )
    assert result is not None
    assert result.usage["total_cost_usd"] == 3.25
    assert result.usage["reported_cost_usd"] == 3.25
    assert result.usage["input_tokens"] == 100


def test_duplicate_relay_completions_are_atomic(pricing_session: PricingSession) -> None:
    session = pricing_session
    context_id = session.service.publish(session.session_id, "runner-pricing", _report(session))
    report = LaunchUsage(
        mode="delta",
        report_id="same-response",
        model="custom-model",
        counts={"input_tokens": 1_000_000, "total_tokens": 1_000_000},
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: session.service.account_usage(session.session_id, context_id, report),
                range(2),
            )
        )
    assert sum(result.applied for result in results if result is not None) == 1
    usage = session.store.get_conversation(session.session_id).session_usage
    assert usage["input_tokens"] == 1_000_000
    assert usage["total_cost_usd"] == 10


@pytest.mark.parametrize("resume", [False, True])
def test_provider_replacement_prices_only_its_growth_and_accepts_late_old_usage(
    pricing_session: PricingSession, resume: bool
) -> None:
    session = pricing_session
    first = session.service.publish(session.session_id, "runner-pricing", _report(session))
    session.service.account_usage(
        session.session_id,
        first,
        LaunchUsage(mode="cumulative", model="custom-model", counts={"input_tokens": 1_000_000}),
    )
    second = session.service.publish(
        session.session_id,
        "runner-pricing",
        _report(
            session,
            sequence=2,
            input_rate=20,
            baseline={"input_tokens": 1_000_000} if resume else {},
        ),
    )
    second_report = LaunchUsage(
        mode="cumulative",
        model="custom-model",
        counts={"input_tokens": 1_250_000 if resume else 250_000},
    )
    session.service.account_usage(session.session_id, second, second_report)
    session.service.account_usage(
        session.session_id,
        first,
        LaunchUsage(mode="cumulative", model="custom-model", counts={"input_tokens": 1_100_000}),
    )
    replay = session.service.account_usage(session.session_id, second, second_report)
    assert replay is not None
    assert replay.cost_delta_usd == 0
    assert replay.usage["input_tokens"] == 1_350_000
    assert replay.usage["total_cost_usd"] == 16
    assert _current_reference(session) == second


def test_late_lower_cumulative_report_does_not_rebill_tokens(
    pricing_session: PricingSession,
) -> None:
    session = pricing_session
    context_id = session.service.publish(session.session_id, "runner-pricing", _report(session))
    for count in (200_000, 150_000, 250_000):
        result = session.service.account_usage(
            session.session_id,
            context_id,
            LaunchUsage(mode="cumulative", model="custom-model", counts={"input_tokens": count}),
        )
    assert result is not None
    assert result.usage["input_tokens"] == 250_000
    assert result.usage["total_cost_usd"] == 2.5


@pytest.mark.parametrize("committed_before_failure", [False, True])
def test_interrupted_artifact_write_is_never_overwritten_and_cleanup_retains_late_write_intent(
    pricing_session: PricingSession,
    monkeypatch: pytest.MonkeyPatch,
    committed_before_failure: bool,
) -> None:
    from omnigent.stores.conversation_store import launch_pricing as ledger_module

    session = pricing_session
    clock = [1000]
    monkeypatch.setattr(ledger_module, "now_epoch", lambda: clock[0])
    original_put = session.service.artifacts.put
    report = _report(session)
    writes: list[str] = []

    def interrupted_put(key: str, data: bytes) -> None:
        writes.append(key)
        if committed_before_failure:
            original_put(key, data)
        raise RuntimeError("writer interrupted")

    monkeypatch.setattr(session.service.artifacts, "put", interrupted_put)
    with pytest.raises(RuntimeError, match="writer interrupted"):
        session.service.publish(session.session_id, "runner-pricing", report)
    with session.store._session("test_interrupted_launch_owner") as database:
        context_id = database.scalar(
            select(SqlLaunchPricingContext.id).where(
                SqlLaunchPricingContext.workspace_id == current_workspace_id(),
                SqlLaunchPricingContext.conversation_id == session.session_id,
                SqlLaunchPricingContext.invocation_id == report.invocation_id.hex,
            )
        )
    assert context_id is not None
    if committed_before_failure:
        assert session.service.publish(session.session_id, "runner-pricing", report) == context_id
    else:
        with pytest.raises(LaunchWritePending):
            session.service.publish(session.session_id, "runner-pricing", report)
    assert len(writes) == 1

    session.service.store.close_session(session.session_id)
    assert session.service.store.retire_session_page(session.session_id) is None
    session.service.cleanup_page()
    record = session.service.store.get(session.session_id, context_id)
    assert record is not None and record.state == RETIRING and not record.write_finished
    assert not session.service.artifacts.exists(record.artifact_key)

    original_put(record.artifact_key, b"late write from the original worker")
    clock[0] += 61
    session.service.cleanup_page()
    assert not session.service.artifacts.exists(record.artifact_key)
    assert session.service.store.get(session.session_id, context_id) is not None
    session.service.store.finish_write(session.session_id, context_id, write_finished=True)
    session.service.cleanup_page()
    assert session.service.store.get(session.session_id, context_id) is None


def test_long_provider_identity_lives_only_in_its_owned_artifact(
    pricing_session: PricingSession,
) -> None:
    session = pricing_session
    name = "provider-" + "界" * 20_000
    report = _report(session, provider_name=name)
    context_id = session.service.publish(session.session_id, "runner-pricing", report)
    record = session.service.store.get(session.session_id, context_id)
    assert record is not None and record.state == READY
    identity = session.service.read_identity(record)
    assert identity.provider_name == name
    blob = json.loads(session.service.artifacts.get(record.artifact_key))
    assert set(blob["identity"]) == {"version", "harness", "provider_name", "rates"}
    blob["workspace_id"] = 100
    session.service.artifacts.put(record.artifact_key, json.dumps(blob).encode())
    with pytest.raises(ValueError, match="ownership mismatch"):
        session.service.read_identity(record)


async def test_session_deletion_fences_late_publication_and_retires_history(
    pricing_session: PricingSession,
) -> None:
    session = pricing_session
    report = _report(session)
    context_id = session.service.publish(session.session_id, "runner-pricing", report)
    assert await session.store.delete_conversation(session.session_id)
    with pytest.raises(StaleLaunchReport, match="runner binding"):
        session.service.publish(session.session_id, "runner-pricing", report)
    session.service.cleanup_page()
    assert session.service.store.get(session.session_id, context_id) is None


def test_fork_gets_a_fresh_launch_and_preserves_the_sources_usage(
    pricing_session: PricingSession,
) -> None:
    session = pricing_session
    context_id = session.service.publish(session.session_id, "runner-pricing", _report(session))
    session.service.account_usage(
        session.session_id,
        context_id,
        LaunchUsage(
            mode="delta",
            report_id="parent-response",
            counts={"input_tokens": 100},
            reported_cost_usd=2,
        ),
    )
    fork = session.store.fork_conversation(session.session_id)
    assert _current_reference(session, fork.id) is None
    assert session.service.store.get(fork.id, context_id) is None
    assert session.store.get_conversation(session.session_id).session_usage["total_cost_usd"] == 2
    assert not fork.session_usage


def test_failed_artifact_delete_keeps_intent_without_starving_other_cleanup(
    pricing_session: PricingSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = pricing_session
    first = session.service.publish(session.session_id, "runner-pricing", _report(session))
    second = session.service.publish(
        session.session_id, "runner-pricing", _report(session, sequence=2)
    )
    first_record = session.service.store.get(session.session_id, first)
    second_record = session.service.store.get(session.session_id, second)
    assert first_record is not None and second_record is not None
    session.service.store.close_session(session.session_id)
    session.service.store.retire_session_page(session.session_id)
    original_delete = session.service.artifacts.delete

    def fail_one(key: str) -> None:
        if key == first_record.artifact_key:
            raise RuntimeError("temporary storage error")
        original_delete(key)

    monkeypatch.setattr(session.service.artifacts, "delete", fail_one)
    session.service.cleanup_page()
    assert session.service.store.get(session.session_id, first) is not None
    assert session.service.artifacts.exists(first_record.artifact_key)
    assert session.service.store.get(session.session_id, second) is None
    assert not session.service.artifacts.exists(second_record.artifact_key)

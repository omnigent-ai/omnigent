"""Transactional page acceptance with real rule, receipt and checkpoint storage."""

from __future__ import annotations

import uuid
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import Any

import pytest
from sqlalchemy import event, func, insert, select
from sqlalchemy.exc import OperationalError, StatementError

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.factory.beta.acceptance import (
    AUTHORITY_FIELDS,
    CONNECTION_BACKLOG_LIMIT,
    OVERLAP_SECONDS,
    PROJECT_BACKLOG_LIMIT,
    DeliveryBacklog,
    DeliveryReason,
    PendingDelivery,
    WatcherCheckpoint,
    checkpoint_reason,
    delivery_key,
    rule_authority_digest,
)
from omnigent.factory.beta.connection_rules import ConnectionRule, ConnectionRuleStore
from omnigent.factory.beta.kinds import COUNTER_KIND_CODE, DOC_KINDS
from omnigent.factory.beta.store import BetaStoreError, SqlAlchemyBetaFactoryStore
from omnigent.factory.connectors.types import (
    CheckpointState,
    PageResult,
    SourceOccurrence,
    interrupted_page,
)
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import _damage, _docs
from tests.server.test_factory_connection_rule_ownership import _rule, _task
from tests.server.test_factory_connection_rule_ownership import connections as connections

TIME = datetime(2026, 1, 1, tzinfo=UTC)
RESTRICTED = "<restricted>雪" * 100


def occurrence(item: str = "item", *, when: datetime | None = TIME) -> SourceOccurrence:
    return SourceOccurrence(
        "jira",
        RESTRICTED,
        "source",
        item,
        RESTRICTED + item,
        RESTRICTED + "<event>",
        when,
        "Private title",
        "https://example.test/private",
        {"private": ("value",)},
    )


@pytest.fixture
def ready(request: pytest.FixtureRequest) -> tuple[Any, Any, Any]:
    _, project, beta, tasks, _ = request.getfixturevalue("connections")
    # The rule watches the provider instance its occurrences come from.
    rule = replace(_rule(project, _task(tasks), "jira", "current"), provider_instance=RESTRICTED)
    rules = ConnectionRuleStore(beta)
    assert rules.put(rule, expected_revision=None)
    return beta, rules, rule


def checkpoint(beta: Any, rule: Any) -> Any:
    return beta.get_doc(rule.project_id, "watcher_checkpoint", rule.id)


def receipts(beta: Any, rule: Any) -> list[Any]:
    result = []
    cursor = None
    while True:
        page = beta.list_docs(
            rule.destination_project_id, "pending_delivery", after=cursor, limit=100
        )
        result.extend(page.items)
        cursor = page.next_cursor
        if cursor is None:
            return result


def project_rows(beta: Any, project: str) -> list[Any]:
    """Every row *project* stores, counters included."""
    docs = SqlBetaFactoryDoc
    with beta._engine.connect() as connection:
        return connection.execute(
            select(docs.kind, docs.doc_key, docs.payload, docs.expires_day)
            .where(docs.workspace_id == current_workspace_id(), docs.project_id == project)
            .order_by(docs.kind, docs.doc_key)
        ).all()


def assert_backlog_matches_receipts(beta: Any, rule: Any) -> None:
    counts: dict[str, int] = {}
    for doc in receipts(beta, rule):
        record = PendingDelivery.from_payload(doc.payload)
        if record.state in {"pending", "held"}:
            counts[record.connection_id] = counts.get(record.connection_id, 0) + 1
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    if backlog is None:
        assert not counts
    else:
        assert backlog.payload["by_connection"] == counts
        assert backlog.payload["open"] == sum(counts.values())


def test_replay_and_restricted_payload(ready: Any) -> None:
    beta, rules, rule = ready
    item = occurrence(RESTRICTED)
    page = PageResult((item, item), next_cursor=RESTRICTED)
    result = beta.accept_page(rule, rule.manager_task_id, page)
    assert (result.accepted, result.duplicate, result.dropped) == (1, 1, 0)
    assert result.new_cursor == RESTRICTED
    assert RESTRICTED not in repr(result)
    assert beta.accept_page(rule, rule.manager_task_id, page).duplicate == 2
    docs = receipts(beta, rule)
    assert len(docs) == 1
    payload = docs[0].payload
    assert payload["item_id"] == RESTRICTED
    assert payload["occurrence_id"] == item.occurrence_id
    assert payload["provider_instance"] == RESTRICTED
    assert payload["principal_user_id"] == rule.account_ref.principal_user_id
    assert not {"title", "url", "attributes", "credential"} & payload.keys()
    assert RESTRICTED not in repr(PendingDelivery.from_payload(payload))
    assert payload["authority_digest"] not in repr(PendingDelivery.from_payload(payload))
    legacy = {key: value for key, value in payload.items() if key != "authority_digest"}
    assert PendingDelivery.from_payload(legacy).authority_digest == ""
    assert rules.get(rule.project_id, rule.id) == rule
    assert rules.get(rule.project_id, rule.id).revision == 1
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    assert backlog.payload == {
        "v": 1,
        "open": 1,
        "by_connection": {rule.id: 1},
        "project_by_connection": {rule.id: rule.project_id},
    }


@pytest.mark.parametrize("fence", ["task", "missing", "source_scope", "account_ref"])
def test_stale_watcher_writes_nothing(ready: Any, fence: str) -> None:
    beta, rules, rule = ready
    if fence == "missing":
        rule = replace(rule, id=uuid.uuid4().hex)
    # The source authority changes under the same task after the page was fetched.
    elif fence == "source_scope":
        changed = replace(rule, revision=2, source_scope={"project": "OTHER"})
        assert rules.put(changed, expected_revision=1)
    elif fence == "account_ref":
        account = replace(rule.account_ref, connection_ref="other")
        assert rules.put(replace(rule, revision=2, account_ref=account), expected_revision=1)
    task = "stale" if fence == "task" else rule.manager_task_id
    with recorded_statements(engines=[beta._engine]) as statements:
        result = beta.accept_page(rule, task, PageResult((occurrence(),)))
    assert result.stale
    assert result.accepted == result.duplicate == result.dropped == 0
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements
    )
    assert checkpoint(beta, rule) is None
    assert receipts(beta, rule) == []
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") is None


@pytest.mark.parametrize("database_error", [OperationalError, StatementError])
def test_atomicity_and_restricted_database_error(ready: Any, database_error: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult(next_cursor="before"))
    before = checkpoint(beta, rule)
    before_backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    inserted = 0

    def fail_second_receipt(
        connection: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool
    ) -> None:
        nonlocal inserted
        if statement.lstrip().upper().startswith("INSERT INTO BETA_FACTORY_DOCS"):
            for values in context.compiled_parameters:
                if values.get("kind") == DOC_KINDS["pending_delivery"].code:
                    inserted += 1
                    if inserted == 2:
                        if database_error is StatementError:
                            raise StatementError(
                                "Boundary failure", statement, parameters, ValueError(RESTRICTED)
                            )
                        raise OperationalError(statement, parameters, ValueError(RESTRICTED))

    event.listen(beta._engine, "before_cursor_execute", fail_second_receipt)
    try:
        with pytest.raises(BetaStoreError) as error:
            beta.accept_page(
                rule, rule.manager_task_id, PageResult((occurrence("one"), occurrence("two")))
            )
    finally:
        event.remove(beta._engine, "before_cursor_execute", fail_second_receipt)
    assert inserted == 2
    assert RESTRICTED not in str(error.value)
    assert RESTRICTED not in repr(error.value)
    assert receipts(beta, rule) == []
    assert checkpoint(beta, rule) == before
    assert (
        beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") == before_backlog
    )


@pytest.mark.parametrize(
    "page",
    [
        PageResult(coverage_gap="cursor_expired", next_cursor="after"),
        PageResult(retry_reason="provider_unavailable", next_cursor="after"),
        interrupted_page("cursor_expired"),
        interrupted_page("delayed_indexing"),
        interrupted_page("rate_limited"),
        PageResult(coverage_gap=RESTRICTED, retry_reason=RESTRICTED),
    ],
)
def test_gap_retry_and_interruption(ready: Any, page: PageResult) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult(next_cursor="before"))
    page = replace(page, occurrences=(occurrence(),))
    result = beta.accept_page(rule, rule.manager_task_id, page)
    assert result.accepted == 1
    assert result.new_cursor == "before"
    saved = checkpoint(beta, rule).payload
    assert saved["cursor"] == "before"
    assert saved["low_water"] is None
    assert saved["coverage_gap"] == checkpoint_reason(page.coverage_gap, gap=True)
    assert saved["retry_reason"] == checkpoint_reason(page.retry_reason)
    assert RESTRICTED not in repr(result)
    assert RESTRICTED not in repr(saved)


def test_low_water_only_advances_on_complete_and_untimed_dedup(ready: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(
        rule, rule.manager_task_id, PageResult((occurrence("new"),), next_cursor="next")
    )
    assert checkpoint(beta, rule).payload["low_water"] is None
    complete = beta.accept_page(rule, rule.manager_task_id, PageResult())
    assert complete.new_cursor is CheckpointState.COMPLETE
    assert checkpoint(beta, rule).payload["low_water"] == TIME.timestamp()
    boundary = TIME - timedelta(seconds=OVERLAP_SECONDS)
    page = PageResult(
        (
            occurrence("old", when=boundary - timedelta(seconds=1)),
            occurrence("boundary", when=boundary),
            occurrence("untimed", when=None),
        )
    )
    result = beta.accept_page(rule, rule.manager_task_id, page)
    assert (result.accepted, result.duplicate, result.dropped) == (2, 0, 1)
    replay = beta.accept_page(rule, rule.manager_task_id, page)
    assert (replay.accepted, replay.duplicate, replay.dropped) == (0, 2, 1)
    assert checkpoint(beta, rule).payload["low_water"] == TIME.timestamp()


@pytest.mark.parametrize("limit", ["connection", "project"])
def test_backlog_refusal_rolls_back_entire_page(ready: Any, limit: str) -> None:
    beta, _, rule = ready
    if limit == "connection":
        # A page over the connection limit is refused before any database work.
        rows = project_rows(beta, rule.destination_project_id)
        first = PageResult(
            tuple(occurrence(str(index)) for index in range(CONNECTION_BACKLOG_LIMIT + 1))
        )
        with recorded_statements(engines=[beta._engine]) as statements:
            with pytest.raises(ValueError, match="at most"):
                beta.accept_page(rule, rule.manager_task_id, first)
        assert not statements
        assert project_rows(beta, rule.destination_project_id) == rows
    beta.accept_page(rule, rule.manager_task_id, PageResult(next_cursor="before"))
    count = CONNECTION_BACKLOG_LIMIT - 1 if limit == "connection" else PROJECT_BACKLOG_LIMIT - 1
    owner = rule.id if limit == "connection" else uuid.uuid4().hex
    beta.put_doc(
        rule.destination_project_id,
        "delivery_backlog",
        "backlog",
        {
            **beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload,
            "open": count,
            "by_connection": {owner: count},
        },
    )
    before = checkpoint(beta, rule)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    result = beta.accept_page(
        rule,
        rule.manager_task_id,
        PageResult((occurrence("one"), occurrence("two")), next_cursor="after"),
    )
    assert result.backlog_full and not result.stale
    assert result.accepted == result.duplicate == result.dropped == 0
    assert checkpoint(beta, rule) == before
    assert receipts(beta, rule) == []
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") == backlog
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),))).accepted == 1
    full = beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("extra"),)))
    assert full.backlog_full
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),))).duplicate == 1


@pytest.mark.parametrize("state", ["held", "invalidated"])
def test_delivery_codec_reason_roundtrip(ready: Any, state: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),)))
    record = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    changed = replace(record, state=state, reason=DeliveryReason.CONNECTION_CHANGED)
    assert PendingDelivery.from_payload(changed.to_payload()) == changed
    with pytest.raises(ValueError, match="Unreadable delivery record") as error:
        PendingDelivery.from_payload({**changed.to_payload(), "reason": RESTRICTED})
    assert RESTRICTED not in str(error.value)
    with pytest.raises(ValueError, match="Invalid delivery state"):
        replace(record, state=state)


def test_destination_project_and_authoritative_rule(ready: Any) -> None:
    beta, rules, rule = ready
    destination = uuid.uuid4().hex
    current = replace(
        rule, revision=2, destination_project_id=destination, extra={"future_field": "retained"}
    )
    assert rules.put(current, expected_revision=1)
    # A page fetched before the destination changed is stale.
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),))).stale
    result = beta.accept_page(current, current.manager_task_id, PageResult((occurrence(),)))
    assert result.accepted == 1
    assert receipts(beta, rule) == []
    payload = receipts(beta, current)[0].payload
    assert payload["destination_project_id"] == destination
    assert checkpoint(beta, current) is not None
    assert rules.get(rule.project_id, rule.id) == current
    assert beta.get_doc(destination, "delivery_backlog", "backlog").payload["open"] == 1


def test_gate_performs_no_database_work(ready: Any, db_uri: str) -> None:
    beta, rules, rule = ready
    closed = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _: False)
    with recorded_statements(engines=[beta._engine]) as statements:
        result = closed.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),)))
    assert result.gated
    with recorded_statements(engines=[beta._engine]) as extra_statements:
        assert closed.transition_delivery(
            rule.destination_project_id, "0" * 64, "pending", "delivered", None
        ).gated
        assert closed.recount_delivery_backlog(rule.destination_project_id).gated
    assert not extra_statements
    assert not statements
    # A closed destination refuses the page after its rule is read, and writes nothing.
    destination = uuid.uuid4().hex
    moved = replace(rule, revision=2, destination_project_id=destination)
    assert rules.put(moved, expected_revision=1)
    open_source = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda project: project != destination)
    with recorded_statements(engines=[beta._engine]) as statements:
        assert open_source.accept_page(
            moved, moved.manager_task_id, PageResult((occurrence(),))
        ).gated
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements
    )
    assert checkpoint(beta, rule) is None
    # A closed source refuses holding or delivering before its rule is read.
    assert beta.accept_page(moved, moved.manager_task_id, PageResult((occurrence(),))).accepted
    key = delivery_key(moved, occurrence())
    closed_source = SqlAlchemyBetaFactoryStore(
        db_uri, gate=lambda project: project != rule.project_id
    )
    with recorded_statements(engines=[beta._engine]) as statements:
        assert closed_source.transition_delivery(destination, key, "pending", "delivered").gated
    # Only the receipt and the backlog are read; the source's rule never is.
    assert sum(sql.startswith("SELECT") for sql in statements) == 2
    assert beta.get_doc(destination, "pending_delivery", key).payload["state"] == "pending"


def test_workspace_isolation(ready: Any) -> None:
    beta, rules, rule = ready
    page = PageResult((occurrence(),))
    assert beta.accept_page(rule, rule.manager_task_id, page).accepted == 1
    with workspace_scope(7):
        assert beta.accept_page(rule, rule.manager_task_id, page).stale
        assert checkpoint(beta, rule) is None
        assert receipts(beta, rule) == []
        assert rules.put(rule, expected_revision=None)
        assert beta.accept_page(rule, rule.manager_task_id, page).accepted == 1
        assert len(receipts(beta, rule)) == 1
    assert len(receipts(beta, rule)) == 1
    assert beta.accept_page(rule, rule.manager_task_id, page).duplicate == 1


def test_delivery_identity_includes_destination(ready: Any) -> None:
    _, _, rule = ready
    item = occurrence()
    key = delivery_key(rule, item)
    assert len(key) == 64
    assert delivery_key(replace(rule, id=uuid.uuid4().hex), item) == key
    assert delivery_key(replace(rule, destination_project_id=uuid.uuid4().hex), item) != key


def test_counter_invariant_after_accept_replay_stale_and_full(ready: Any) -> None:
    beta, rules, rule = ready
    page = PageResult(tuple(occurrence(str(index)) for index in range(CONNECTION_BACKLOG_LIMIT)))
    assert beta.accept_page(rule, rule.manager_task_id, page).accepted == CONNECTION_BACKLOG_LIMIT
    assert_backlog_matches_receipts(beta, rule)
    with recorded_statements(engines=[beta._engine]) as statements:
        replay = beta.accept_page(rule, rule.manager_task_id, page)
    assert replay.duplicate == CONNECTION_BACKLOG_LIMIT
    # The dedupe lookup reads keys only, at most 500 per statement.
    lookups = [sql for sql in statements if " IN (" in sql and "doc_key" in sql]
    assert [sql.split(" IN (", 1)[1].split(")", 1)[0].count(",") + 1 for sql in lookups] == [
        500,
        500,
    ]
    assert not any("payload" in sql.split("FROM")[0] for sql in lookups)
    assert_backlog_matches_receipts(beta, rule)
    assert beta.accept_page(rule, uuid.uuid4().hex, page).stale
    assert_backlog_matches_receipts(beta, rule)
    assert beta.accept_page(
        rule, rule.manager_task_id, PageResult((occurrence("extra"),))
    ).backlog_full
    assert_backlog_matches_receipts(beta, rule)
    other = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(other, expected_revision=None)
    assert (
        beta.accept_page(other, other.manager_task_id, PageResult((occurrence("other"),))).accepted
        == 1
    )
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    result = beta.recount_delivery_backlog(rule.destination_project_id)
    assert result.recounted and not result.incomplete
    assert (
        beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload
        == backlog.payload
    )
    assert_backlog_matches_receipts(beta, rule)


def test_transitions_update_counts_and_keep_terminal_receipts(ready: Any) -> None:
    beta, _, rule = ready
    page = PageResult((occurrence("held"), occurrence("delivered")))
    assert beta.accept_page(rule, rule.manager_task_id, page).accepted == 2
    held_key = delivery_key(rule, occurrence("held"))
    delivered_key = delivery_key(rule, occurrence("delivered"))
    original = beta.get_doc(rule.destination_project_id, "pending_delivery", held_key).payload
    result = beta.transition_delivery(
        rule.destination_project_id, held_key, "pending", "held", DeliveryReason.ACCESS_UNAVAILABLE
    )
    assert result.changed and not result.mismatch
    assert_backlog_matches_receipts(beta, rule)
    assert (
        beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload["open"]
        == 2
    )
    assert beta.transition_delivery(
        rule.destination_project_id,
        held_key,
        "held",
        "invalidated",
        DeliveryReason.CONNECTION_CHANGED,
    ).changed
    saved = beta.get_doc(rule.destination_project_id, "pending_delivery", held_key).payload
    assert saved == {**original, "state": "invalidated", "reason": "connection_changed"}
    assert_backlog_matches_receipts(beta, rule)
    assert beta.transition_delivery(
        rule.destination_project_id, delivered_key, "pending", "delivered", None
    ).changed
    assert_backlog_matches_receipts(beta, rule)
    assert (
        beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload["open"]
        == 0
    )
    assert (
        beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload[
            "by_connection"
        ]
        == {}
    )
    before = receipts(beta, rule)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    assert beta.transition_delivery(
        rule.destination_project_id, delivered_key, "pending", "delivered", None
    ).mismatch
    assert beta.transition_delivery(
        rule.destination_project_id, "0" * 64, "pending", "delivered", None
    ).mismatch
    assert receipts(beta, rule) == before
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") == backlog
    assert beta.accept_page(rule, rule.manager_task_id, page).duplicate == 2
    assert_backlog_matches_receipts(beta, rule)


def test_transition_missing_does_not_initialize_counters(ready: Any) -> None:
    beta, _, rule = ready
    before = _docs(str(beta._engine.url), rule.destination_project_id, 0)
    assert beta.transition_delivery(
        rule.destination_project_id, "0" * 64, "pending", "delivered", None
    ).mismatch
    assert _docs(str(beta._engine.url), rule.destination_project_id, 0) == before
    assert_backlog_matches_receipts(beta, rule)


def test_recount_repairs_drift_and_removes_zero_connection(ready: Any) -> None:
    beta, rules, rule = ready
    other = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(other, expected_revision=None)
    beta.accept_page(
        rule, rule.manager_task_id, PageResult((occurrence("one"), occurrence("two")))
    )
    beta.accept_page(other, other.manager_task_id, PageResult((occurrence("other"),)))
    beta.transition_delivery(
        rule.destination_project_id,
        delivery_key(rule, occurrence("one")),
        "pending",
        "held",
        DeliveryReason.ACCESS_UNAVAILABLE,
    )
    beta.transition_delivery(
        rule.destination_project_id,
        delivery_key(rule, occurrence("two")),
        "pending",
        "delivered",
        None,
    )
    beta.put_doc(
        rule.destination_project_id,
        "delivery_backlog",
        "backlog",
        {
            "v": 1,
            "open": 90,
            "by_connection": {rule.id: 7, other.id: 8, uuid.uuid4().hex: 3, uuid.uuid4().hex: 0},
        },
    )
    assert beta.recount_delivery_backlog(rule.destination_project_id).recounted
    assert_backlog_matches_receipts(beta, rule)
    beta.transition_delivery(
        rule.destination_project_id,
        delivery_key(rule, occurrence("one")),
        "held",
        "invalidated",
        DeliveryReason.CONNECTION_CHANGED,
    )
    assert beta.recount_delivery_backlog(rule.destination_project_id).recounted
    assert_backlog_matches_receipts(beta, rule)


def test_unknown_payload_keys_survive_all_writes(ready: Any) -> None:
    beta, _, rule = ready
    page = PageResult((occurrence(),))
    beta.accept_page(rule, rule.manager_task_id, page)
    key = delivery_key(rule, occurrence())
    for project, kind, doc_key in (
        (rule.project_id, "watcher_checkpoint", rule.id),
        (rule.destination_project_id, "delivery_backlog", "backlog"),
        (rule.destination_project_id, "pending_delivery", key),
    ):
        payload = beta.get_doc(project, kind, doc_key).payload
        beta.put_doc(project, kind, doc_key, {**payload, "future_field": {"enabled": True}})
    record = PendingDelivery.from_payload(
        beta.get_doc(rule.destination_project_id, "pending_delivery", key).payload
    )
    assert record.extra == {"future_field": {"enabled": True}}
    assert record.to_payload()["future_field"] == {"enabled": True}
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("new"),)))
    assert checkpoint(beta, rule).payload["future_field"] == {"enabled": True}
    beta.transition_delivery(
        rule.destination_project_id, key, "pending", "held", DeliveryReason.ACCESS_UNAVAILABLE
    )
    beta.transition_delivery(
        rule.destination_project_id, key, "held", "invalidated", DeliveryReason.CONNECTION_CHANGED
    )
    beta.recount_delivery_backlog(rule.destination_project_id)
    assert beta.get_doc(rule.destination_project_id, "pending_delivery", key).payload[
        "future_field"
    ] == {"enabled": True}
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload[
        "future_field"
    ] == {"enabled": True}
    assert_backlog_matches_receipts(beta, rule)


def test_receipt_cap_refuses_whole_page(ready: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    beta, rules, rule = ready
    assert DOC_KINDS["pending_delivery"].cap == 10_000
    monkeypatch.setitem(
        DOC_KINDS, "pending_delivery", replace(DOC_KINDS["pending_delivery"], cap=3)
    )
    page = PageResult((occurrence("one"), occurrence("two")))
    beta.accept_page(rule, rule.manager_task_id, page)
    for item in page.occurrences:
        beta.transition_delivery(
            rule.destination_project_id, delivery_key(rule, item), "pending", "delivered", None
        )
    before = receipts(beta, rule)
    saved_checkpoint = checkpoint(beta, rule)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    fresh = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(fresh, expected_revision=None)
    assert fresh.id not in backlog.payload["project_by_connection"]
    result = beta.accept_page(
        fresh,
        fresh.manager_task_id,
        PageResult((occurrence("three"), occurrence("four")), next_cursor="after"),
    )
    assert result.backlog_full
    assert result.accepted == result.duplicate == result.dropped == 0
    assert receipts(beta, rule) == before
    assert checkpoint(beta, rule) == saved_checkpoint
    assert checkpoint(beta, fresh) is None
    # Nothing was written: not the counts, and not the new rule's registry entries.
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") == backlog
    assert_backlog_matches_receipts(beta, rule)
    assert (
        beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("three"),))).accepted
        == 1
    )
    assert beta.accept_page(
        rule, rule.manager_task_id, PageResult((occurrence("four"),))
    ).backlog_full
    assert_backlog_matches_receipts(beta, rule)


@pytest.mark.parametrize(
    "target,reason",
    [("held", None), ("invalidated", None), ("delivered", DeliveryReason.CONNECTION_CHANGED)],
)
def test_transition_rejects_invalid_reason(ready: Any, target: Any, reason: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),)))
    before = receipts(beta, rule)
    with pytest.raises(BetaStoreError, match="Invalid delivery transition reason"):
        beta.transition_delivery(
            rule.destination_project_id,
            delivery_key(rule, occurrence()),
            "pending",
            target,
            reason,
        )
    assert receipts(beta, rule) == before
    assert_backlog_matches_receipts(beta, rule)


def test_transition_rolls_back_counter_on_receipt_write_failure(ready: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),)))
    key = delivery_key(rule, occurrence())
    before = receipts(beta, rule)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    failed = False

    def fail_receipt_update(
        connection: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool
    ) -> None:
        nonlocal failed
        if statement.lstrip().upper().startswith("UPDATE BETA_FACTORY_DOCS") and any(
            values.get("kind_1") == DOC_KINDS["pending_delivery"].code
            for values in context.compiled_parameters
        ):
            failed = True
            raise OperationalError(statement, parameters, ValueError(RESTRICTED))

    event.listen(beta._engine, "before_cursor_execute", fail_receipt_update)
    try:
        with pytest.raises(BetaStoreError) as error:
            beta.transition_delivery(
                rule.destination_project_id, key, "pending", "delivered", None
            )
    finally:
        event.remove(beta._engine, "before_cursor_execute", fail_receipt_update)
    assert failed
    assert RESTRICTED not in str(error.value)
    assert receipts(beta, rule) == before
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") == backlog
    assert_backlog_matches_receipts(beta, rule)


@pytest.mark.parametrize("state", ["delivered", "invalidated"])
def test_terminal_delivery_cannot_be_held(ready: Any, state: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),)))
    key = delivery_key(rule, occurrence())
    reason = DeliveryReason.CONNECTION_CHANGED if state == "invalidated" else None
    assert beta.transition_delivery(
        rule.destination_project_id, key, "pending", state, reason
    ).changed
    before = receipts(beta, rule)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    with recorded_statements(engines=[beta._engine]) as statements:
        result = beta.transition_delivery(
            rule.destination_project_id, key, state, "held", DeliveryReason.ACCESS_UNAVAILABLE
        )
    assert result.invalid_transition and not result.changed and not result.mismatch
    assert not statements
    assert receipts(beta, rule) == before
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") == backlog
    assert_backlog_matches_receipts(beta, rule)


@pytest.mark.parametrize(
    "source,target",
    [
        ("delivered", "held"),
        ("invalidated", "held"),
        ("held", "held"),
        ("held", "pending"),
        ("pending", "pending"),
        ("delivered", "delivered"),
        ("delivered", "invalidated"),
        ("invalidated", "delivered"),
        ("invalidated", "invalidated"),
    ],
)
def test_invalid_transition_graph_writes_nothing(ready: Any, source: Any, target: Any) -> None:
    beta, _, rule = ready
    with recorded_statements(engines=[beta._engine]) as statements:
        result = beta.transition_delivery(
            rule.destination_project_id, "0" * 64, source, target, None
        )
    assert result.invalid_transition
    assert not statements
    assert_backlog_matches_receipts(beta, rule)


def test_recount_uses_receipt_cap_with_overflow_probe(
    ready: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    beta, _, rule = ready
    page = PageResult((occurrence("one"), occurrence("two")))
    beta.accept_page(rule, rule.manager_task_id, page)
    for item in page.occurrences:
        beta.transition_delivery(
            rule.destination_project_id, delivery_key(rule, item), "pending", "delivered", None
        )
    beta.put_doc(
        rule.destination_project_id,
        "delivery_backlog",
        "backlog",
        {"v": 1, "open": 7, "by_connection": {rule.id: 7}},
    )
    spec = DOC_KINDS["pending_delivery"]
    monkeypatch.setitem(DOC_KINDS, "pending_delivery", replace(spec, cap=1))
    before = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    assert beta.recount_delivery_backlog(rule.destination_project_id).incomplete
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") == before
    monkeypatch.setitem(DOC_KINDS, "pending_delivery", replace(spec, cap=2))
    result = beta.recount_delivery_backlog(rule.destination_project_id)
    assert result.recounted and not result.incomplete
    assert_backlog_matches_receipts(beta, rule)


def bulk_seed_receipt_rows(beta: Any, rule: Any, rows: list[dict[str, Any]]) -> None:
    def seed(session: Any) -> None:
        beta._count(
            session,
            current_workspace_id(),
            rule.destination_project_id,
            DOC_KINDS["pending_delivery"],
            len(rows),
            int(beta.now()),
        )
        session.execute(insert(SqlBetaFactoryDoc), rows)

    beta._write("seed_delivery_receipts", seed)


def receipt_count(beta: Any, rule: Any) -> int:
    with beta._engine.connect() as connection:
        return connection.scalar(
            select(func.count())
            .select_from(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.workspace_id == current_workspace_id(),
                SqlBetaFactoryDoc.project_id == rule.destination_project_id,
                SqlBetaFactoryDoc.kind == DOC_KINDS["pending_delivery"].code,
            )
        )


def test_recount_actual_receipt_cap_within_time_budget(ready: Any) -> None:
    beta, _, rule = ready
    assert beta._engine.dialect.name == "sqlite"
    cap = DOC_KINDS["pending_delivery"].cap
    assert cap == 10_000
    seed_started = perf_counter()
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("first"),)))
    base = receipts(beta, rule)[0].payload
    batch = []
    for index in range(1, cap):
        item = occurrence(str(index))
        key = delivery_key(rule, item)
        state = "pending" if index % 10 == 0 else "delivered"
        batch.append(
            {
                "workspace_id": current_workspace_id(),
                "project_id": rule.destination_project_id,
                "kind": DOC_KINDS["pending_delivery"].code,
                "doc_key": key.encode(),
                "payload": {
                    **base,
                    "dedup_key": key,
                    "item_id": item.item_id,
                    "occurrence_id": item.occurrence_id,
                    "state": state,
                },
                "updated_at": int(beta.now()),
                "expires_day": None,
            }
        )
    bulk_seed_receipt_rows(beta, rule, batch)
    seed_seconds = perf_counter() - seed_started
    started = perf_counter()
    result = beta.recount_delivery_backlog(rule.destination_project_id)
    recount_seconds = perf_counter() - started
    print(
        f"delivery backlog benchmark: receipts={cap}, "
        f"seed_seconds={seed_seconds:.6f}, recount_seconds={recount_seconds:.6f}"
    )
    assert result.recounted and not result.incomplete
    assert len(receipts(beta, rule)) == cap
    assert_backlog_matches_receipts(beta, rule)
    assert recount_seconds < 2.0, f"Recount exceeded 2 seconds: {recount_seconds:.6f}"


LIFECYCLE_FIELDS = {
    "id",
    "revision",
    "watcher_generation",
    "created_by",
    "created_at",
    "request_key",
    "manager_task_id",
    "retiring_manager_task_id",
    "manager_operation",
    "desired_state",
    # What delivery does with an item, not which items a receipt may carry.
    "post_ticket_link",
    # Every connection delivers to its destination project's Lead.
    "destination",
    "extra",
}


def test_rule_fields_classify_authority_and_lifecycle() -> None:
    assert AUTHORITY_FIELDS.isdisjoint(LIFECYCLE_FIELDS)
    assert {field.name for field in fields(ConnectionRule)} == AUTHORITY_FIELDS | LIFECYCLE_FIELDS


def test_authority_digest_events_are_a_set(ready: Any) -> None:
    _, _, rule = ready
    digest = rule_authority_digest(replace(rule, events=["updated", "created"]))
    assert digest.startswith("v1:") and len(digest) == 67
    assert rule_authority_digest(replace(rule, events=["created", "updated", "created"])) == digest


def test_connection_change_cannot_hold_delivery(ready: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),)))
    key = delivery_key(rule, occurrence())
    before = receipts(beta, rule)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    with recorded_statements(engines=[beta._engine]) as statements:
        result = beta.transition_delivery(
            rule.destination_project_id, key, "pending", "held", DeliveryReason.CONNECTION_CHANGED
        )
    assert result.invalid_transition and not result.changed
    assert not statements
    assert receipts(beta, rule) == before
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") == backlog
    assert beta.transition_delivery(
        rule.destination_project_id,
        key,
        "pending",
        "invalidated",
        DeliveryReason.CONNECTION_CHANGED,
    ).changed
    assert_backlog_matches_receipts(beta, rule)


@pytest.mark.parametrize("field_name", sorted(AUTHORITY_FIELDS))
def test_each_authority_field_changes_digest(ready: Any, field_name: str) -> None:
    _, _, rule = ready
    changes = {
        "project_id": uuid.uuid4().hex,
        "provider": "linear",
        "provider_instance": "other",
        "source_scope": {"project": ["first", "second"]},
        "scope_key": "other",
        "account_ref": replace(rule.account_ref, connection_ref="other"),
        "events": [*rule.events, "created"],
        "filters": {"labels": ["first", "second"]},
        "destination_project_id": uuid.uuid4().hex,
    }
    assert rule_authority_digest(
        replace(rule, **{field_name: changes[field_name]})
    ) != rule_authority_digest(rule)


@pytest.mark.parametrize("field_name", ["source_scope", "filters"])
def test_authority_list_order_changes_digest(ready: Any, field_name: str) -> None:
    _, _, rule = ready
    before = replace(rule, **{field_name: {"items": ["first", "second"]}})
    after = replace(rule, **{field_name: {"items": ["second", "first"]}})
    assert rule_authority_digest(before) != rule_authority_digest(after)


def test_lifecycle_fields_do_not_change_digest(ready: Any) -> None:
    _, _, rule = ready
    changed = replace(
        rule,
        id=uuid.uuid4().hex,
        revision=2,
        watcher_generation=2,
        created_by="other@example.test",
        created_at=2,
        request_key=uuid.uuid4().hex,
        manager_task_id="other",
        retiring_manager_task_id="retiring",
        manager_operation={"state": "pending"},
        desired_state="paused",
        post_ticket_link=True,
        destination=replace(rule.destination, extra={"future": True}),
        extra={"future": True},
    )
    assert rule_authority_digest(changed) == rule_authority_digest(rule)


def test_source_item_unavailable_roundtrip_and_writer(ready: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),)))
    assert beta.transition_delivery(
        rule.destination_project_id,
        delivery_key(rule, occurrence()),
        "pending",
        "invalidated",
        DeliveryReason.SOURCE_ITEM_UNAVAILABLE,
    ).changed
    saved = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    assert saved.reason is DeliveryReason.SOURCE_ITEM_UNAVAILABLE


def test_real_receipt_cap_refuses_page_and_changes_nothing(ready: Any) -> None:
    beta, rules, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("old"),)))
    old_key = delivery_key(rule, occurrence("old"))
    beta.transition_delivery(rule.destination_project_id, old_key, "pending", "delivered", None)
    base = beta.get_doc(rule.destination_project_id, "pending_delivery", old_key).payload
    cap = DOC_KINDS["pending_delivery"].cap
    assert cap == 10_000
    rows = []
    for index in range(cap - 1):
        item = occurrence(f"seed-{index}", when=None)
        key = delivery_key(rule, item)
        rows.append(
            {
                "workspace_id": current_workspace_id(),
                "project_id": rule.destination_project_id,
                "kind": DOC_KINDS["pending_delivery"].code,
                "doc_key": key.encode(),
                "payload": {
                    **base,
                    "dedup_key": key,
                    "item_id": item.item_id,
                    "occurrence_id": item.occurrence_id,
                    "occurred_at": None,
                },
                "updated_at": int(beta.now()),
                "expires_day": None,
            }
        )
    bulk_seed_receipt_rows(beta, rule, rows)
    assert receipt_count(beta, rule) == cap
    before = checkpoint(beta, rule)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    fresh = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(fresh, expected_revision=None)
    assert fresh.id not in backlog.payload["project_by_connection"]
    page = PageResult((occurrence("next"),), next_cursor="after")
    result = beta.accept_page(fresh, fresh.manager_task_id, page)
    assert result.backlog_full and result.accepted == 0
    assert receipt_count(beta, rule) == cap
    assert beta.get_doc(rule.destination_project_id, "pending_delivery", old_key) is not None
    assert checkpoint(beta, rule) == before
    assert checkpoint(beta, fresh) is None
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") == backlog


def test_disconnect_last_connection_keeps_dedupe_history_for_reconnect(ready: Any) -> None:
    beta, rules, rule = ready
    page = PageResult(
        (occurrence("timed"), occurrence("untimed", when=None), occurrence("open", when=None))
    )
    beta.accept_page(rule, rule.manager_task_id, page)
    for item in page.occurrences[:2]:
        beta.transition_delivery(
            rule.destination_project_id, delivery_key(rule, item), "pending", "delivered", None
        )
    keys = {doc.key for doc in receipts(beta, rule)}
    result = beta.disconnect_connection_deliveries(rule.destination_project_id, rule.id)
    assert result.disconnected and result.invalidated == 1
    kept = receipts(beta, rule)
    assert {doc.key for doc in kept} == keys
    assert sorted(doc.payload["state"] for doc in kept) == [
        "delivered",
        "delivered",
        "invalidated",
    ]
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload
    assert backlog["project_by_connection"] == {}
    assert backlog["open"] == 0 and backlog["by_connection"] == {}
    # Remove the rule, then connect a new one for the same source and destination.
    assert beta.delete_doc(rule.project_id, "connection_rule", rule.id)
    again = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(again, expected_revision=None)
    replay = beta.accept_page(again, again.manager_task_id, page)
    assert (replay.accepted, replay.duplicate, replay.dropped) == (0, 3, 0)
    assert {doc.key for doc in receipts(beta, rule)} == keys
    assert_backlog_matches_receipts(beta, rule)


def test_kept_history_cannot_be_reobserved_by_new_rule(ready: Any) -> None:
    beta, rules, rule = ready
    old = occurrence("old")
    beta.accept_page(rule, rule.manager_task_id, PageResult((old,)))
    beta.transition_delivery(
        rule.destination_project_id, delivery_key(rule, old), "pending", "delivered", None
    )
    future = TIME + timedelta(seconds=OVERLAP_SECONDS * 2)
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("future", when=future),)))
    beta.accept_page(rule, rule.manager_task_id, PageResult())
    assert beta.delete_doc(rule.project_id, "connection_rule", rule.id)
    other = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(other, expected_revision=None)
    older = occurrence("even-older", when=TIME - timedelta(seconds=1))
    result = beta.accept_page(other, other.manager_task_id, PageResult((older, old)))
    # The new rule has no low water yet, so only the kept receipt for "old" dedupes it.
    assert (result.accepted, result.duplicate, result.dropped) == (1, 1, 0)


def test_recount_removes_deleted_cross_project_rule_from_registry(ready: Any) -> None:
    beta, rules, rule = ready
    other = replace(rule, id=uuid.uuid4().hex, project_id=uuid.uuid4().hex)
    assert rules.put(other, expected_revision=None)
    beta.accept_page(rule, rule.manager_task_id, PageResult())
    beta.accept_page(other, other.manager_task_id, PageResult())
    assert beta.recount_delivery_backlog(rule.destination_project_id).recounted
    assert (
        other.id
        in beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload[
            "project_by_connection"
        ]
    )
    assert beta.delete_doc(other.project_id, "connection_rule", other.id)
    beta.recount_delivery_backlog(rule.destination_project_id)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload
    assert backlog["project_by_connection"] == {rule.id: rule.project_id}


def test_disconnect_capped_scan_and_gate_write_nothing(
    ready: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    beta, _, rule = ready
    beta.accept_page(
        rule, rule.manager_task_id, PageResult((occurrence("one"), occurrence("two")))
    )
    before = receipts(beta, rule)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    monkeypatch.setitem(
        DOC_KINDS, "pending_delivery", replace(DOC_KINDS["pending_delivery"], cap=1)
    )
    assert beta.disconnect_connection_deliveries(rule.destination_project_id, rule.id).incomplete
    assert receipts(beta, rule) == before
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") == backlog
    closed = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _: False)
    with recorded_statements(engines=[beta._engine]) as statements:
        assert closed.disconnect_connection_deliveries(rule.destination_project_id, rule.id).gated
    assert not statements


@pytest.mark.parametrize("target", ["held", "delivered"])
@pytest.mark.parametrize("cross_project", [False, True])
def test_stored_authority_matches_under_both_locks(
    ready: Any, target: Any, cross_project: bool
) -> None:
    beta, rules, rule = ready
    if cross_project:
        rule = replace(rule, id=uuid.uuid4().hex, project_id=uuid.uuid4().hex)
        assert rules.put(rule, expected_revision=None)
    item = replace(occurrence(), provider_instance=rule.provider_instance)
    beta.accept_page(rule, rule.manager_task_id, PageResult((item,)))
    key = delivery_key(rule, item)
    locks = []

    def record_lock(
        connection: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool
    ) -> None:
        compiled = context.compiled
        if (
            compiled is not None
            and getattr(compiled.statement, "_for_update_arg", None) is not None
        ):
            rule_code = DOC_KINDS["connection_rule"].code
            for values in context.compiled_parameters:
                if values.get("kind_1") in {COUNTER_KIND_CODE, rule_code}:
                    locks.append("rule" if values["kind_1"] == rule_code else "destination")

    event.listen(beta._engine, "before_cursor_execute", record_lock)
    try:
        result = beta.transition_delivery(
            rule.destination_project_id,
            key,
            "pending",
            target,
            DeliveryReason.ACCESS_UNAVAILABLE if target == "held" else None,
        )
    finally:
        event.remove(beta._engine, "before_cursor_execute", record_lock)
    assert result.changed and not result.mismatch
    assert locks[0] == "rule"
    destination_lock = locks.index("destination")
    assert "rule" in locks[destination_lock + 1 :]
    assert (
        beta.get_doc(rule.destination_project_id, "pending_delivery", key).payload["state"]
        == target
    )
    assert_backlog_matches_receipts(beta, rule)


@pytest.mark.parametrize("target", ["held", "delivered"])
@pytest.mark.parametrize(
    "change", ["authority", "paused", "provider_instance", "provider", "deleted", "legacy"]
)
def test_stored_authority_rejects_stale_decision(ready: Any, target: Any, change: str) -> None:
    beta, rules, rule = ready
    item = replace(occurrence(), provider_instance=rule.provider_instance)
    if change == "provider_instance":
        item = replace(item, provider_instance="other")
    elif change == "provider":
        item = replace(item, provider="linear")
    beta.accept_page(rule, rule.manager_task_id, PageResult((item,)))
    if change == "authority":
        assert rules.put(
            replace(rule, revision=2, source_scope={"project": "OTHER"}), expected_revision=1
        )
    elif change == "paused":
        assert rules.put(replace(rule, revision=2, desired_state="paused"), expected_revision=1)
    elif change == "deleted":
        assert beta.delete_doc(rule.project_id, "connection_rule", rule.id)
    elif change == "legacy":
        # A receipt stored without an authority digest can't be held or delivered.
        key = delivery_key(rule, item)
        stored = dict(beta.get_doc(rule.destination_project_id, "pending_delivery", key).payload)
        del stored["authority_digest"]
        beta.put_doc(rule.destination_project_id, "pending_delivery", key, stored)
    before = receipts(beta, rule)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    counters = _docs(str(beta._engine.url), rule.destination_project_id, 0)
    with recorded_statements(engines=[beta._engine]) as statements:
        result = beta.transition_delivery(
            rule.destination_project_id,
            delivery_key(rule, item),
            "pending",
            target,
            DeliveryReason.ACCESS_UNAVAILABLE if target == "held" else None,
        )
    assert result.mismatch and not result.changed
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements
    )
    assert receipts(beta, rule) == before
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") == backlog
    assert _docs(str(beta._engine.url), rule.destination_project_id, 0) == counters
    assert_backlog_matches_receipts(beta, rule)


def test_invalidation_skips_the_authority_recheck(ready: Any) -> None:
    beta, rules, rule = ready
    item = occurrence()
    beta.accept_page(rule, rule.manager_task_id, PageResult((item,)))
    assert rules.put(
        replace(rule, revision=2, source_scope={"project": "OTHER"}), expected_revision=1
    )
    assert beta.delete_doc(rule.project_id, "connection_rule", rule.id)
    result = beta.transition_delivery(
        rule.destination_project_id,
        delivery_key(rule, item),
        "pending",
        "invalidated",
        DeliveryReason.CONNECTION_CHANGED,
    )
    assert (result.changed, result.mismatch) == (True, False)
    assert_backlog_matches_receipts(beta, rule)


def assignment(changelog_id: str, when: datetime) -> SourceOccurrence:
    """A Jira issue's assignee change; each change has its own changelog entry."""
    return SourceOccurrence(
        "jira",
        "example.test",
        "EXAMPLE",
        "EXAMPLE-1",
        changelog_id,
        "assignee_changed",
        when,
        "Private title",
        "https://example.test/browse/EXAMPLE-1",
        {"assignee_id": ("person",)},
    )


@pytest.mark.parametrize("repaired", [False, True])
def test_lost_acknowledgment_and_reassignment_around_watcher_repair(
    ready: Any, request: pytest.FixtureRequest, repaired: bool
) -> None:
    beta, rules, rule = ready
    first = PageResult((assignment("10001", TIME),), next_cursor="after-10001")
    assert beta.accept_page(rule, rule.manager_task_id, first).accepted == 1
    if repaired:
        # Repair gives the watcher a new manager task; only that task may accept pages.
        _, _, _, tasks, _ = request.getfixturevalue("connections")
        repaired_rule = replace(
            rule,
            manager_task_id=_task(tasks).id,
            watcher_generation=rule.watcher_generation + 1,
            revision=rule.revision + 1,
        )
        assert rules.put(repaired_rule, expected_revision=rule.revision)
        assert beta.accept_page(rule, rule.manager_task_id, first).stale
        rule = repaired_rule
    before = receipts(beta, rule)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload
    # The acknowledgment was lost, so the same page comes back.
    with recorded_statements(engines=[beta._engine]) as statements:
        retry = beta.accept_page(rule, rule.manager_task_id, first)
    assert (retry.accepted, retry.duplicate, retry.dropped) == (0, 1, 0)
    assert not any(sql.lstrip().upper().startswith("INSERT") for sql in statements)
    assert receipts(beta, rule) == before
    after = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload
    assert (after["open"], after["by_connection"]) == (backlog["open"], backlog["by_connection"])
    # A later reassignment to the same person is a new change to the same issue.
    later = PageResult((assignment("10002", TIME + timedelta(hours=1)),))
    assert beta.accept_page(rule, rule.manager_task_id, later).accepted == 1
    added = [doc.payload for doc in receipts(beta, rule) if doc not in before]
    assert len(added) == 1
    assert added[0]["item_id"] == "EXAMPLE-1" and added[0]["occurrence_id"] == "10002"
    assert added[0]["connection_id"] == rule.id
    assert_backlog_matches_receipts(beta, rule)


@pytest.mark.parametrize("edit", ["source", "lifecycle"])
def test_checkpoint_progress_is_bound_to_its_source_authority(
    ready: Any, request: pytest.FixtureRequest, edit: str
) -> None:
    beta, rules, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("a"),)))
    beta.accept_page(rule, rule.manager_task_id, PageResult(next_cursor="a-cursor"))
    assert checkpoint(beta, rule).payload["low_water"] == TIME.timestamp()
    if edit == "source":
        edited = replace(rule, revision=2, source_scope={"project": "OTHER"})
    else:
        _, _, _, tasks, _ = request.getfixturevalue("connections")
        edited = replace(
            rule,
            revision=2,
            manager_task_id=_task(tasks).id,
            watcher_generation=rule.watcher_generation + 1,
        )
    assert rules.put(edited, expected_revision=1)
    task = edited.manager_task_id
    retry = beta.accept_page(edited, task, PageResult(retry_reason="provider_unavailable"))
    late = occurrence("b", when=TIME - timedelta(seconds=OVERLAP_SECONDS + 1))
    result = beta.accept_page(edited, task, PageResult((late,)))
    if edit == "source":
        assert retry.new_cursor is None
        assert (result.accepted, result.dropped, result.coverage_gap) == (1, 0, None)
    else:
        assert retry.new_cursor == "a-cursor"
        assert (result.accepted, result.dropped, result.coverage_gap) == (0, 1, "late_occurrence")


def test_distinct_occurrence_at_low_water_floor_is_accepted(ready: Any) -> None:
    beta, _, rule = ready
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("first"),)))
    assert checkpoint(beta, rule).payload["low_water"] == TIME.timestamp()
    floor = TIME - timedelta(seconds=OVERLAP_SECONDS)
    page = PageResult(
        (
            occurrence("at-floor", when=floor),
            occurrence("below-floor", when=floor - timedelta(microseconds=1)),
        )
    )
    result = beta.accept_page(rule, rule.manager_task_id, page)
    assert (result.accepted, result.duplicate, result.dropped) == (1, 0, 1)
    assert (
        result.coverage_gap == checkpoint(beta, rule).payload["coverage_gap"] == "late_occurrence"
    )
    assert beta.get_doc(
        rule.destination_project_id,
        "pending_delivery",
        delivery_key(rule, occurrence("at-floor", when=floor)),
    )


def test_oversized_receipt_refuses_page_and_writes_nothing(ready: Any) -> None:
    beta, _, rule = ready
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("first"),)))
    before = receipts(beta, rule)
    saved = checkpoint(beta, rule)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload
    long_item = occurrence(RESTRICTED * 12, when=TIME + timedelta(seconds=1))
    with pytest.raises(BetaStoreError) as refused:
        beta.accept_page(rule, rule.manager_task_id, PageResult((long_item,), next_cursor="next"))
    assert RESTRICTED not in str(refused.value)
    assert receipts(beta, rule) == before
    assert checkpoint(beta, rule) == saved
    after = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog").payload
    assert after == backlog


def test_damaged_backlog_is_unreadable_on_the_unlocked_path(ready: Any, db_uri: str) -> None:
    beta, rules, rule = ready
    # A rule in another project, so an empty backlog would point the check at the wrong one.
    rule = replace(rule, id=uuid.uuid4().hex, project_id=uuid.uuid4().hex)
    assert rules.put(rule, expected_revision=None)
    item = replace(occurrence(), provider_instance=rule.provider_instance)
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((item,))).accepted == 1
    before = receipts(beta, rule)
    _damage(db_uri, rule.destination_project_id, "delivery_backlog")
    with pytest.raises(BetaStoreError, match="Unreadable delivery backlog"):
        beta.transition_delivery(
            rule.destination_project_id,
            delivery_key(rule, item),
            "pending",
            "delivered",
            None,
        )
    assert receipts(beta, rule) == before


def test_delivery_records_drop_a_field_named_extra_on_write(ready: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),)))
    record = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    unknown = {"future": 1, "extra": "dropped"}
    assert replace(record, extra=unknown).to_payload() == {**record.to_payload(), "future": 1}
    for empty in (DeliveryBacklog(), WatcherCheckpoint()):
        assert replace(empty, extra=unknown).to_payload() == {**empty.to_payload(), "future": 1}

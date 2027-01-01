"""Transactional page acceptance with real rule, receipt and checkpoint storage."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, event, func, insert, select, update
from sqlalchemy.exc import OperationalError, StatementError

from omnigent.db.account_authority import account_generation, current_account_user
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import SqlProject, SqlUser, current_workspace_id, workspace_scope
from omnigent.factory.beta import store as store_module
from omnigent.factory.beta.acceptance import (
    AUTHORITY_FIELDS,
    CONNECTION_BACKLOG_LIMIT,
    DELIVERY_RETENTION_DAYS,
    OVERLAP_SECONDS,
    PAGE_OCCURRENCE_LIMIT,
    PROJECT_BACKLOG_LIMIT,
    AcceptForwardedResult,
    DeliveryBacklog,
    DeliveryReason,
    PendingDelivery,
    WatcherCheckpoint,
    checkpoint_reason,
    delivery_key,
    rule_authority_digest,
)
from omnigent.factory.beta.connection_rules import (
    ConnectionRule,
    ConnectionRuleStore,
    parse_first_line,
)
from omnigent.factory.beta.kinds import COUNTER_KIND_CODE, DOC_KINDS
from omnigent.factory.beta.receipt_delivery import ReceiptDelivery, deliver_receipt
from omnigent.factory.beta.slack_forwarding import RuleForward, forward_occurrence
from omnigent.factory.beta.store import BetaStoreError, SqlAlchemyBetaFactoryStore, day_of
from omnigent.factory.connection_ids import browse_url
from omnigent.factory.connectors.types import (
    CheckpointState,
    PageResult,
    SourceOccurrence,
    interrupted_page,
)
from omnigent.factory.managed_tasks import PROVIDERS, first_line_text
from omnigent.planes.api import PLANE_API_HEADER, PLANE_API_VERSION, delivery_keeps_level_cap
from omnigent.planes.http_client import HttpTurnDelivery
from omnigent.server.auth import LEVEL_EDIT
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import _damage, _docs
from tests.factory.test_connection_first_line import SITE
from tests.factory.test_mysql_index_hints import _query_hints
from tests.server.test_factory_connection_rule_ownership import _rule, _task
from tests.server.test_factory_connection_rule_ownership import connections as connections
from tests.server.test_server_plane import ALICE, _project_with_lead_session
from tests.server.test_server_plane import plane_app as plane_app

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
    assert rules.put(rule)
    return beta, rules, rule


def checkpoint(beta: Any, rule: Any) -> Any:
    return beta.get_doc(rule.project_id, "watcher_checkpoint", rule.id)


def receipts(beta: Any, rule: Any) -> list[Any]:
    result = []
    cursor = None
    while True:
        page = beta.list_docs(rule.project_id, "pending_delivery", after=cursor, limit=100)
        result.extend(page.items)
        cursor = page.next_cursor
        if cursor is None:
            return result


def work_statements(statements: list[str]) -> list[str]:
    """The statements every dialect runs: only SQLite adds PRAGMAs and BEGIN."""
    return [sql for sql in statements if not sql.lstrip().upper().startswith(("PRAGMA", "BEGIN"))]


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
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog")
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
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog")
    assert backlog.payload == {
        "v": 1,
        "open": 1,
        "by_connection": {rule.id: 1},
        "project_by_connection": {rule.id: rule.project_id},
    }


@pytest.mark.parametrize(
    ("fence", "entry"),
    [
        *[
            (fence, "page")
            for fence in ("task", "missing", "paused", "source_scope", "account_ref")
        ],
        # A forward shares the page's fences; the task fence shows it maps a stale watcher.
        ("task", "forwarded"),
    ],
)
def test_stale_watcher_writes_nothing(ready: Any, fence: str, entry: str) -> None:
    beta, _, rule = ready
    if fence == "missing":
        rule = replace(rule, id=uuid.uuid4().hex)
    elif fence == "paused":
        _write_rule(beta, rule, desired_state="paused")
    # The source authority changes under the same task after the page was fetched.
    elif fence == "source_scope":
        _write_rule(beta, rule, source_scope={"project": "OTHER"})
    elif fence == "account_ref":
        account = {
            "connection_ref": "other",
            "principal_user_id": rule.account_ref.principal_user_id,
        }
        _write_rule(beta, rule, account_ref=account)
    task = "stale" if fence == "task" else rule.manager_task_id
    with recorded_statements(engines=[beta._engine]) as statements:
        if entry == "forwarded":
            assert beta.accept_forwarded(rule, task, occurrence()) == AcceptForwardedResult(
                stale=True
            )
        else:
            result = beta.accept_page(rule, task, PageResult((occurrence(),)))
            assert result.stale
            assert result.accepted == result.duplicate == result.dropped == 0
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements
    )
    assert checkpoint(beta, rule) is None
    assert receipts(beta, rule) == []
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog") is None


def test_a_forwarded_occurrence_shares_a_page_receipt(ready: Any) -> None:
    """An identical canonical occurrence is one receipt whether a forward or a page accepts
    it, and a pending receipt comes back for its retry."""
    beta, _, rule = ready
    item = occurrence(RESTRICTED)
    first = beta.accept_forwarded(rule, rule.manager_task_id, item)
    assert first.receipt is not None and first.receipt.state == "pending"
    assert first.receipt.dedup_key == delivery_key(rule, item)
    assert RESTRICTED not in repr(first)
    assert checkpoint(beta, rule) is None
    assert beta.accept_forwarded(rule, rule.manager_task_id, item) == first
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((item,))).duplicate == 1
    assert len(receipts(beta, rule)) == 1
    assert_backlog_matches_receipts(beta, rule)
    paged = occurrence("paged")
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((paged,))).accepted == 1
    assert beta.accept_forwarded(rule, rule.manager_task_id, paged).receipt is not None
    key = first.receipt.dedup_key
    assert beta.transition_delivery(rule.project_id, key, "pending", "delivered").changed
    done = AcceptForwardedResult(duplicate=True)
    assert beta.accept_forwarded(rule, rule.manager_task_id, item) == done
    assert len(receipts(beta, rule)) == 2
    assert_backlog_matches_receipts(beta, rule)


def test_a_receipt_pending_under_another_authority_is_not_returned(ready: Any) -> None:
    beta, _, rule = ready
    item = occurrence()
    assert beta.accept_forwarded(rule, rule.manager_task_id, item).receipt is not None
    _write_rule(beta, rule, source_scope={"project": "OTHER"})
    changed = replace(rule, source_scope={"project": "OTHER"})
    done = AcceptForwardedResult(duplicate=True)
    assert beta.accept_forwarded(changed, rule.manager_task_id, item) == done
    assert len(receipts(beta, rule)) == 1


def test_forwards_wake_a_project_at_most_hourly_limit_times(
    ready: Any, request: pytest.FixtureRequest, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every rule's forwards share their project's hourly count; retries and pages add none."""
    limit = 2
    monkeypatch.setenv("OMNIGENT_FACTORY_FORWARDED_ITEMS_PER_HOUR", str(limit))
    _, rules, rule = ready
    tasks = request.getfixturevalue("connections")[3]
    other = replace(
        _rule(rule.project_id, _task(tasks), "jira", "current"), provider_instance=RESTRICTED
    )
    assert rules.put(other)
    hour = int(time.time()) // 3600
    clock = [float(hour * 3600 + 60)]
    beta = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _: True, clock=lambda: clock[0])
    for index in range(limit):
        source = rule if index % 2 else other
        item = occurrence(str(index))
        assert beta.accept_forwarded(source, source.manager_task_id, item).receipt is not None
    refused = beta.accept_forwarded(rule, rule.manager_task_id, occurrence("over"))
    assert refused == AcceptForwardedResult(retry_after=3540)
    assert len(receipts(beta, rule)) == limit
    assert beta.accept_forwarded(rule, rule.manager_task_id, occurrence("1")).receipt is not None
    paged = beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("paged"),)))
    assert paged.accepted == 1
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload
    assert (backlog["wake_hour"], backlog["wakes"]) == (hour, limit)
    clock[0] += 3600
    assert beta.accept_forwarded(rule, rule.manager_task_id, occurrence("over")).receipt
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload
    assert (backlog["wake_hour"], backlog["wakes"]) == (hour + 1, 1)
    for index in range(limit - 1):
        later = occurrence(f"later {index}")
        assert beta.accept_forwarded(rule, rule.manager_task_id, later).receipt is not None
    # A request whose clock is still in the earlier hour counts in the newer, full one.
    clock[0] -= 3600
    late = beta.accept_forwarded(rule, rule.manager_task_id, occurrence("late"))
    assert late.retry_after is not None and late.receipt is None
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload
    assert (backlog["wake_hour"], backlog["wakes"]) == (hour + 1, limit)
    assert_backlog_matches_receipts(beta, rule)


GENERATION = "a" * 32


@dataclass
class Routed:
    """A Jira rule's project, whose Lead session takes turns from a session plane over HTTP.

    :param turns: Each turn the plane got, with the account scope it was sent in.
    """

    beta: Any
    rules: ConnectionRuleStore
    rule: ConnectionRule
    lead: str
    answers: list[httpx.Response]
    turns: list[tuple[httpx.Request, str | None, str | None]]
    send: Callable[..., Awaitable[ReceiptDelivery]]
    app: Any


@pytest.fixture
async def routed(plane_app: Any, db_uri: str) -> Any:
    app = plane_app("all")
    factory = app.state.factory
    project_id, lead = _project_with_lead_session(db_uri, factory)
    with SqlAlchemyProjectStore(db_uri)._engine.begin() as connection:
        connection.execute(
            update(SqlUser).where(SqlUser.id == ALICE).values(account_generation=GENERATION)
        )
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    rule = _rule(project_id, _task(tasks), "jira", "current")
    # The project's owner authorizes its connection.
    rule = replace(
        rule,
        provider_instance=RESTRICTED,
        account_ref=replace(rule.account_ref, principal_user_id=ALICE),
    )
    rules = ConnectionRuleStore(factory.beta)
    assert rules.put(rule)
    answers: list[httpx.Response] = []
    turns: list[tuple[httpx.Request, str | None, str | None]] = []

    def session_plane(request: httpx.Request) -> httpx.Response:
        turns.append((request, current_account_user(), account_generation(ALICE)))
        return answers.pop(0)

    plane = HttpTurnDelivery(token="plane", transport=httpx.MockTransport(session_plane))
    app.state.turn_delivery = plane

    async def send(receipt: PendingDelivery, level_cap: int | None = None) -> ReceiptDelivery:
        return await deliver_receipt(
            factory,
            app.state.deliver_factory_turn,
            app.state.factory_owner_scope,
            project_id,
            receipt,
            "New issue",
            level_cap=level_cap,
        )

    try:
        yield Routed(factory.beta, rules, rule, lead, answers, turns, send, app)
    finally:
        await plane.aclose()


GONE = httpx.Response(
    404,
    headers={PLANE_API_HEADER: PLANE_API_VERSION},
    json={"code": "gone", "message": "Session not found"},
)


async def test_a_capped_receipt_is_refused_where_its_cap_cant_be_kept(routed: Routed) -> None:
    item = occurrence("forwarded")
    receipt = routed.beta.accept_forwarded(routed.rule, routed.rule.manager_task_id, item).receipt
    assert receipt is not None
    delivered = await routed.send(receipt, level_cap=LEVEL_EDIT)
    # The private API doesn't say its session plane keeps a turn's cap, so nothing goes there.
    assert delivered.state == "invalidated" and routed.turns == []


@pytest.mark.parametrize(
    ("answer", "state"),
    [
        (httpx.Response(200, json={"result": "delivering"}), "delivered"),
        (GONE, "invalidated"),
        (httpx.Response(500), "pending"),
    ],
    ids=["saved", "refused", "retry"],
)
async def test_a_receipt_is_one_router_turn_and_its_answer_is_recorded(
    routed: Routed, answer: httpx.Response, state: str
) -> None:
    beta, rule = routed.beta, routed.rule
    item = occurrence("forwarded")
    receipt = beta.accept_forwarded(rule, rule.manager_task_id, item).receipt
    assert receipt is not None
    routed.answers.append(answer)
    delivered = await routed.send(receipt)
    assert delivered.state == state
    assert delivered.transition is None if state == "pending" else delivered.transition.changed
    [(turn, scoped_user, scoped_generation)] = routed.turns
    assert turn.url.path == f"/internal/v1/sessions/{routed.lead}/turns"
    sent = json.loads(turn.content)
    assert (sent["stable_id"], sent["text"]) == (receipt.dedup_key[:32], "New issue")
    assert (sent["automatic"], sent["user_id"]) == ("connection_delivery", ALICE)
    assert sent["connection_delivery"]["record_id"] == receipt.dedup_key
    # Sent as the receipt's principal, at the account's current generation.
    assert (scoped_user, scoped_generation) == (ALICE, GENERATION)
    stored = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    assert stored.state == state
    assert_backlog_matches_receipts(beta, rule)
    again = beta.accept_forwarded(rule, rule.manager_task_id, item)
    if state != "pending":
        assert again == AcceptForwardedResult(duplicate=True)
        return
    # The next forward of the same occurrence retries the same turn, at the session the
    # first send recorded.
    assert again.receipt == replace(receipt, target_session_id=routed.lead)
    routed.answers.append(
        httpx.Response(
            409,
            headers={PLANE_API_HEADER: PLANE_API_VERSION},
            json={"code": "conflict", "message": "Already saved"},
        )
    )
    assert (await routed.send(again.receipt)).state == "delivered"
    assert json.loads(routed.turns[1][0].content)["stable_id"] == sent["stable_id"]
    assert PendingDelivery.from_payload(receipts(beta, rule)[0].payload).state == "delivered"


async def test_a_rule_forward_and_its_delivery_run_a_fixed_number_of_statements(
    routed: Routed,
) -> None:
    site = SITE
    scope = {**routed.rule.source_scope, "site_url": site}
    _write_rule(routed.beta, routed.rule, source_scope=scope)
    rule = replace(routed.rule, source_scope=scope)
    event = rule.events[0]
    url = browse_url(site, "EXAMPLE-1")
    line = first_line_text(PROVIDERS["jira"], "EXAMPLE", "1", event, url, "10001")
    routed.answers.append(httpx.Response(200, json={"result": "delivering"}))
    state = routed.app.state
    with recorded_statements(engines=[Engine], own_work_only=True) as statements:
        forwarded = await forward_occurrence(
            state.factory,
            state.deliver_factory_turn,
            state.factory_owner_scope,
            source_id="watcher",
            forward=RuleForward(rule, rule.manager_task_id, routed.lead),
            message=f"{line}\nNew issue",
            level_cap=None,
            cap_kept=delivery_keeps_level_cap(state.turn_delivery),
        )
    assert forwarded == {"queued": True} and len(routed.turns) == 1
    # The accept (17), the project (1), the router's identity (2) and session (3), the rule
    # (1), the owner account (1) and the delivered transition (10). The turn goes over HTTP.
    assert len(work_statements(statements)) == 35, statements
    replay = parse_first_line(rule, line)
    with recorded_statements(engines=[Engine], own_work_only=True) as replayed:
        result = routed.beta.accept_forwarded(rule, rule.manager_task_id, replay)
    assert result == AcceptForwardedResult(duplicate=True)
    # The rule (1), the kind lock (1), the backlog (1), the stored receipt read once with its
    # key (1), its kept expiry (1) and the backlog's write (2).
    assert len(work_statements(replayed)) == 7, replayed


async def test_a_receipt_waits_without_a_live_router(routed: Routed, db_uri: str) -> None:
    beta, rule = routed.beta, routed.rule
    receipt = beta.accept_forwarded(rule, rule.manager_task_id, occurrence()).receipt
    SqlAlchemyConversationStore(db_uri).update_conversation(routed.lead, archived=True)
    assert (await routed.send(receipt)).state == "pending"
    assert routed.turns == []
    assert PendingDelivery.from_payload(receipts(beta, rule)[0].payload).state == "pending"


@pytest.mark.parametrize(
    ("change", "state", "reason"),
    [
        ("principal", "invalidated", DeliveryReason.CONNECTION_CHANGED),
        ("owner", "invalidated", DeliveryReason.ACCESS_UNAVAILABLE),
        ("paused", "pending", None),
    ],
)
async def test_a_receipt_is_sent_only_while_its_connection_authorizes_it(
    routed: Routed, db_uri: str, change: str, state: str, reason: DeliveryReason | None
) -> None:
    beta, rule = routed.beta, routed.rule
    receipt = beta.accept_forwarded(rule, rule.manager_task_id, occurrence()).receipt
    if change == "owner":
        # After acceptance, someone else becomes the owner of the rule's project.
        owner = update(SqlProject).where(SqlProject.id == rule.project_id)
        with SqlAlchemyProjectStore(db_uri)._engine.begin() as connection:
            connection.execute(owner.values(user_id="other@example.test"))
    else:
        account = {"connection_ref": rule.account_ref.connection_ref, "principal_user_id": "other"}
        edits: dict[str, Any] = {
            "principal": {"account_ref": account},
            "paused": {"desired_state": "paused"},
        }
        _write_rule(beta, rule, **edits[change])
    assert (await routed.send(receipt)).state == state
    assert routed.turns == []
    stored = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    assert (stored.state, stored.reason) == (state, reason)
    assert_backlog_matches_receipts(beta, rule)


@pytest.mark.parametrize("single_user", [True, False], ids=["single-user", "multi-user"])
async def test_an_ownerless_projects_receipt_is_the_local_users_on_a_single_user_server(
    routed: Routed, db_uri: str, monkeypatch: pytest.MonkeyPatch, single_user: bool
) -> None:
    """A project without an owner keeps its rules under the local user. A single-user server
    delivers their receipts once, as the local user; any other server sends nothing."""
    beta, rule = routed.beta, routed.rule
    local = {"connection_ref": rule.account_ref.connection_ref, "principal_user_id": "local"}
    _write_rule(beta, rule, account_ref=local)
    rule = replace(rule, account_ref=replace(rule.account_ref, principal_user_id="local"))
    ownerless = update(SqlProject).where(SqlProject.id == rule.project_id)
    with SqlAlchemyProjectStore(db_uri)._engine.begin() as connection:
        connection.execute(ownerless.values(user_id=None))
    receipt = beta.accept_forwarded(rule, rule.manager_task_id, occurrence()).receipt
    assert receipt is not None and receipt.principal_user_id == "local"
    if single_user:
        monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    else:
        monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    routed.answers.append(httpx.Response(200, json={"result": "delivering"}))
    delivered = await routed.send(receipt)
    stored = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    if single_user:
        assert delivered.state == stored.state == "delivered"
        [(turn, scoped_user, _)] = routed.turns
        assert json.loads(turn.content)["user_id"] == scoped_user == "local"
    else:
        assert (delivered.state, stored.reason) == (
            "invalidated",
            DeliveryReason.ACCESS_UNAVAILABLE,
        )
        assert routed.turns == []
    assert_backlog_matches_receipts(beta, rule)


@pytest.mark.parametrize("database_error", [OperationalError, StatementError])
def test_atomicity_and_restricted_database_error(ready: Any, database_error: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult(next_cursor="before"))
    before = checkpoint(beta, rule)
    before_backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog")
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
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog") == before_backlog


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


@pytest.mark.parametrize("limit", ["connection", "project", "registry"])
def test_backlog_refusal_rolls_back_entire_page(ready: Any, limit: str) -> None:
    beta, _, rule = ready
    if limit == "connection":
        # A page over the page limit is refused before any database work.
        rows = project_rows(beta, rule.project_id)
        first = PageResult(
            tuple(occurrence(str(index)) for index in range(PAGE_OCCURRENCE_LIMIT + 1))
        )
        with recorded_statements(engines=[beta._engine]) as statements:
            with pytest.raises(ValueError, match="at most"):
                beta.accept_page(rule, rule.manager_task_id, first)
        assert not statements
        assert project_rows(beta, rule.project_id) == rows
    beta.accept_page(rule, rule.manager_task_id, PageResult(next_cursor="before"))
    count = CONNECTION_BACKLOG_LIMIT - 1 if limit == "connection" else PROJECT_BACKLOG_LIMIT - 1
    owner = rule.id if limit == "connection" else uuid.uuid4().hex
    stored = beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload
    # As many other connections as a project may have rules leave no room for another.
    others = {uuid.uuid4().hex: rule.project_id for _ in range(DOC_KINDS["connection_rule"].cap)}
    beta.put_doc(
        rule.project_id,
        "delivery_backlog",
        "backlog",
        {**stored, "project_by_connection": others}
        if limit == "registry"
        else {**stored, "open": count, "by_connection": {owner: count}},
    )
    before = checkpoint(beta, rule)
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog")
    result = beta.accept_page(
        rule,
        rule.manager_task_id,
        PageResult((occurrence("one"), occurrence("two")), next_cursor="after"),
    )
    assert result.backlog_full and not result.stale
    assert result.accepted == result.duplicate == result.dropped == 0
    assert checkpoint(beta, rule) == before
    assert receipts(beta, rule) == []
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog") == backlog
    refused = AcceptForwardedResult(backlog_full=True)
    if limit == "registry":
        assert beta.accept_forwarded(rule, rule.manager_task_id, occurrence("one")) == refused
        assert receipts(beta, rule) == []
        return
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),))).accepted == 1
    full = beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("extra"),)))
    assert full.backlog_full
    assert beta.accept_forwarded(rule, rule.manager_task_id, occurrence("extra")) == refused
    assert len(receipts(beta, rule)) == 1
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


def test_gate_performs_no_database_work(ready: Any, db_uri: str) -> None:
    beta, _, rule = ready
    closed = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _: False)
    with recorded_statements(engines=[beta._engine]) as statements:
        result = closed.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),)))
        forwarded = closed.accept_forwarded(rule, rule.manager_task_id, occurrence())
    assert result.gated and forwarded.gated
    with recorded_statements(engines=[beta._engine]) as extra_statements:
        assert closed.transition_delivery(
            rule.project_id, "0" * 64, "pending", "delivered", None
        ).gated
        assert closed.recount_delivery_backlog(rule.project_id).gated
    assert not extra_statements
    assert not statements


def test_workspace_isolation(ready: Any) -> None:
    beta, rules, rule = ready
    page = PageResult((occurrence(),))
    assert beta.accept_page(rule, rule.manager_task_id, page).accepted == 1
    with workspace_scope(7):
        assert beta.accept_page(rule, rule.manager_task_id, page).stale
        assert checkpoint(beta, rule) is None
        assert receipts(beta, rule) == []
        assert rules.put(rule)
        assert beta.accept_page(rule, rule.manager_task_id, page).accepted == 1
        assert len(receipts(beta, rule)) == 1
    assert len(receipts(beta, rule)) == 1
    assert beta.accept_page(rule, rule.manager_task_id, page).duplicate == 1


def _watching(connections: Any, provider: str, events: list[str], **scope: Any) -> Any:
    """The store and a rule of *provider*'s on one source, watching *events*."""
    _, project, beta, tasks, _ = connections
    rule = _rule(project, _task(tasks), provider, "current")
    rule = replace(rule, events=events, source_scope={**rule.source_scope, **scope})
    assert ConnectionRuleStore(beta).put(rule)
    return beta, rule


def _forward(beta: Any, rule: Any, line: str) -> str:
    """Accept the forward whose first line is *line*, and return its receipt's key."""
    occurrence = parse_first_line(rule, line)
    assert occurrence is not None, line
    accepted = beta.accept_forwarded(rule, rule.manager_task_id, occurrence)
    assert accepted.receipt is not None
    return accepted.receipt.dedup_key


def test_each_jira_assignment_is_its_own_receipt(connections: Any) -> None:
    """Reassigning an issue, even to the same person, is another change with its own history
    id, so it gets its own receipt; only a repeat of one change is the same receipt."""
    beta, rule = _watching(connections, "jira", ["assignee_changed"], site_url=SITE)
    url = browse_url(SITE, "EXAMPLE-1")
    keys = [
        _forward(
            beta,
            rule,
            first_line_text(PROVIDERS["jira"], "EXAMPLE", "1", "assignee_changed", url, history),
        )
        for history in ("10500", "10501", "10500")
    ]
    assert keys[0] != keys[1] and keys[2] == keys[0]
    assert len(receipts(beta, rule)) == 2


def test_a_pull_request_opens_once_whichever_event_names_it(connections: Any) -> None:
    """The issues feed lists pull requests too, so one forwarded as an opened issue and then
    as an opened pull request is one receipt."""
    beta, rule = _watching(connections, "github", ["issue_opened", "pr_opened"])
    source = "example/repository"
    keys = {
        _forward(
            beta,
            rule,
            first_line_text(
                PROVIDERS["github"], source, "7", event, f"https://github.com/{source}/{page}/7"
            ),
        )
        for event, page in (("issue_opened", "issues"), ("pr_opened", "pull"))
    }
    assert len(keys) == 1 and len(receipts(beta, rule)) == 1


def test_delivery_identity_includes_project(ready: Any) -> None:
    _, _, rule = ready
    item = occurrence()
    key = delivery_key(rule, item)
    assert len(key) == 64
    assert delivery_key(replace(rule, id=uuid.uuid4().hex), item) == key
    assert delivery_key(replace(rule, project_id=uuid.uuid4().hex), item) != key


def test_counter_invariant_after_accept_replay_stale_and_full(ready: Any) -> None:
    beta, rules, rule = ready
    pages = [
        PageResult(tuple(occurrence(f"{page}-{index}") for index in range(PAGE_OCCURRENCE_LIMIT)))
        for page in range(CONNECTION_BACKLOG_LIMIT // PAGE_OCCURRENCE_LIMIT)
    ]
    for page in pages:
        assert beta.accept_page(rule, rule.manager_task_id, page).accepted == len(page.occurrences)
    assert_backlog_matches_receipts(beta, rule)
    page = pages[0]
    with recorded_statements(engines=[beta._engine]) as statements:
        replay = beta.accept_page(rule, rule.manager_task_id, page)
    assert replay.duplicate == PAGE_OCCURRENCE_LIMIT
    # The dedupe lookup reads keys only, in one statement for a full page. Placeholders
    # differ by driver, and psycopg's %(name)s has its own parentheses.
    lookups = [
        re.sub(r"%\(\w+\)s", "?", sql)
        for sql in statements
        if sql.startswith("SELECT") and " IN (" in sql
    ]
    assert [sql.split(" IN (", 1)[1].split(")", 1)[0].count(",") + 1 for sql in lookups] == [
        PAGE_OCCURRENCE_LIMIT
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
    assert rules.put(other)
    assert (
        beta.accept_page(other, other.manager_task_id, PageResult((occurrence("other"),))).accepted
        == 1
    )
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog")
    assert beta.recount_delivery_backlog(rule.project_id).recounted
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload == backlog.payload
    assert_backlog_matches_receipts(beta, rule)


def test_transitions_update_counts_and_keep_terminal_receipts(ready: Any) -> None:
    beta, _, rule = ready
    page = PageResult((occurrence("held"), occurrence("delivered")))
    assert beta.accept_page(rule, rule.manager_task_id, page).accepted == 2
    held_key = delivery_key(rule, occurrence("held"))
    delivered_key = delivery_key(rule, occurrence("delivered"))
    original = beta.get_doc(rule.project_id, "pending_delivery", held_key).payload
    result = beta.transition_delivery(
        rule.project_id, held_key, "pending", "held", DeliveryReason.ACCESS_UNAVAILABLE
    )
    assert result.changed and not result.mismatch
    assert_backlog_matches_receipts(beta, rule)
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload["open"] == 2
    assert beta.transition_delivery(
        rule.project_id,
        held_key,
        "held",
        "invalidated",
        DeliveryReason.CONNECTION_CHANGED,
    ).changed
    saved = beta.get_doc(rule.project_id, "pending_delivery", held_key).payload
    assert saved == {**original, "state": "invalidated", "reason": "connection_changed"}
    assert_backlog_matches_receipts(beta, rule)
    assert beta.transition_delivery(
        rule.project_id, delivered_key, "pending", "delivered", None
    ).changed
    assert_backlog_matches_receipts(beta, rule)
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload["open"] == 0
    assert (
        beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload["by_connection"] == {}
    )
    before = receipts(beta, rule)
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog")
    assert beta.transition_delivery(
        rule.project_id, delivered_key, "pending", "delivered", None
    ).mismatch
    assert beta.transition_delivery(
        rule.project_id, "0" * 64, "pending", "delivered", None
    ).mismatch
    assert receipts(beta, rule) == before
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog") == backlog
    assert beta.accept_page(rule, rule.manager_task_id, page).duplicate == 2
    assert_backlog_matches_receipts(beta, rule)


def test_transition_missing_does_not_initialize_counters(ready: Any, db_uri: str) -> None:
    beta, _, rule = ready
    before = _docs(db_uri, rule.project_id, 0)
    assert beta.transition_delivery(
        rule.project_id, "0" * 64, "pending", "delivered", None
    ).mismatch
    assert _docs(db_uri, rule.project_id, 0) == before
    assert_backlog_matches_receipts(beta, rule)


def test_recount_repairs_drift_and_removes_zero_connection(ready: Any) -> None:
    beta, rules, rule = ready
    other = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(other)
    beta.accept_page(
        rule, rule.manager_task_id, PageResult((occurrence("one"), occurrence("two")))
    )
    beta.accept_page(other, other.manager_task_id, PageResult((occurrence("other"),)))
    beta.transition_delivery(
        rule.project_id,
        delivery_key(rule, occurrence("one")),
        "pending",
        "held",
        DeliveryReason.ACCESS_UNAVAILABLE,
    )
    beta.transition_delivery(
        rule.project_id,
        delivery_key(rule, occurrence("two")),
        "pending",
        "delivered",
        None,
    )
    beta.put_doc(
        rule.project_id,
        "delivery_backlog",
        "backlog",
        {
            "v": 1,
            "open": 90,
            "by_connection": {rule.id: 7, other.id: 8, uuid.uuid4().hex: 3, uuid.uuid4().hex: 0},
        },
    )
    assert beta.recount_delivery_backlog(rule.project_id).recounted
    assert_backlog_matches_receipts(beta, rule)
    beta.transition_delivery(
        rule.project_id,
        delivery_key(rule, occurrence("one")),
        "held",
        "invalidated",
        DeliveryReason.CONNECTION_CHANGED,
    )
    assert beta.recount_delivery_backlog(rule.project_id).recounted
    assert_backlog_matches_receipts(beta, rule)


def test_unknown_payload_keys_survive_all_writes(ready: Any) -> None:
    beta, _, rule = ready
    page = PageResult((occurrence(),))
    beta.accept_page(rule, rule.manager_task_id, page)
    key = delivery_key(rule, occurrence())
    for project, kind, doc_key in (
        (rule.project_id, "watcher_checkpoint", rule.id),
        (rule.project_id, "delivery_backlog", "backlog"),
        (rule.project_id, "pending_delivery", key),
    ):
        payload = beta.get_doc(project, kind, doc_key).payload
        beta.put_doc(project, kind, doc_key, {**payload, "future_field": {"enabled": True}})
    record = PendingDelivery.from_payload(
        beta.get_doc(rule.project_id, "pending_delivery", key).payload
    )
    assert record.extra == {"future_field": {"enabled": True}}
    assert record.to_payload()["future_field"] == {"enabled": True}
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("new"),)))
    assert checkpoint(beta, rule).payload["future_field"] == {"enabled": True}
    beta.transition_delivery(
        rule.project_id, key, "pending", "held", DeliveryReason.ACCESS_UNAVAILABLE
    )
    beta.transition_delivery(
        rule.project_id, key, "held", "invalidated", DeliveryReason.CONNECTION_CHANGED
    )
    beta.recount_delivery_backlog(rule.project_id)
    assert beta.get_doc(rule.project_id, "pending_delivery", key).payload["future_field"] == {
        "enabled": True
    }
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload[
        "future_field"
    ] == {"enabled": True}
    assert_backlog_matches_receipts(beta, rule)


def test_receipt_cap_refuses_whole_page(ready: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    beta, rules, rule = ready
    monkeypatch.setitem(
        DOC_KINDS, "pending_delivery", replace(DOC_KINDS["pending_delivery"], cap=3)
    )
    page = PageResult((occurrence("one"), occurrence("two")))
    beta.accept_page(rule, rule.manager_task_id, page)
    for item in page.occurrences:
        beta.transition_delivery(
            rule.project_id, delivery_key(rule, item), "pending", "delivered", None
        )
    before = receipts(beta, rule)
    saved_checkpoint = checkpoint(beta, rule)
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog")
    fresh = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(fresh)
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
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog") == backlog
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
            rule.project_id,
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
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog")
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
            beta.transition_delivery(rule.project_id, key, "pending", "delivered", None)
    finally:
        event.remove(beta._engine, "before_cursor_execute", fail_receipt_update)
    assert failed
    assert RESTRICTED not in str(error.value)
    assert receipts(beta, rule) == before
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog") == backlog
    assert_backlog_matches_receipts(beta, rule)


@pytest.mark.parametrize("state", ["delivered", "invalidated"])
def test_terminal_delivery_cannot_be_held(ready: Any, state: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),)))
    key = delivery_key(rule, occurrence())
    reason = DeliveryReason.CONNECTION_CHANGED if state == "invalidated" else None
    assert beta.transition_delivery(rule.project_id, key, "pending", state, reason).changed
    before = receipts(beta, rule)
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog")
    with recorded_statements(engines=[beta._engine]) as statements:
        result = beta.transition_delivery(
            rule.project_id, key, state, "held", DeliveryReason.ACCESS_UNAVAILABLE
        )
    assert result.invalid_transition and not result.changed and not result.mismatch
    assert not statements
    assert receipts(beta, rule) == before
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog") == backlog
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
        result = beta.transition_delivery(rule.project_id, "0" * 64, source, target, None)
    assert result.invalid_transition
    assert not statements
    assert_backlog_matches_receipts(beta, rule)


def test_recount_reads_every_page(ready: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    beta, _, rule = ready
    page = PageResult((occurrence("one"), occurrence("two"), occurrence("three")))
    beta.accept_page(rule, rule.manager_task_id, page)
    beta.transition_delivery(
        rule.project_id, delivery_key(rule, occurrence("one")), "pending", "delivered"
    )
    beta.put_doc(
        rule.project_id,
        "delivery_backlog",
        "backlog",
        {"v": 1, "open": 7, "by_connection": {rule.id: 7}},
    )
    monkeypatch.setattr("omnigent.factory.beta.store.PAGE_MAX", 1)
    assert beta.recount_delivery_backlog(rule.project_id).recounted
    assert_backlog_matches_receipts(beta, rule)
    # Past the pages its cap allows, recount stops and changes nothing.
    monkeypatch.setitem(
        DOC_KINDS, "pending_delivery", replace(DOC_KINDS["pending_delivery"], cap=2)
    )
    with pytest.raises(BetaStoreError, match="exceed their cap"):
        beta.recount_delivery_backlog(rule.project_id)
    assert_backlog_matches_receipts(beta, rule)


def bulk_seed_receipt_rows(beta: Any, rule: Any, rows: list[dict[str, Any]]) -> None:
    def seed(session: Any) -> None:
        beta._count(
            session,
            current_workspace_id(),
            rule.project_id,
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
                SqlBetaFactoryDoc.project_id == rule.project_id,
                SqlBetaFactoryDoc.kind == DOC_KINDS["pending_delivery"].code,
            )
        )


def test_recount_actual_receipt_cap_within_time_budget(ready: Any) -> None:
    beta, _, rule = ready
    cap = DOC_KINDS["pending_delivery"].cap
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
                "project_id": rule.project_id,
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
    result = beta.recount_delivery_backlog(rule.project_id)
    recount_seconds = perf_counter() - started
    print(
        f"delivery backlog benchmark: receipts={cap}, "
        f"seed_seconds={seed_seconds:.6f}, recount_seconds={recount_seconds:.6f}"
    )
    assert result.recounted
    assert len(receipts(beta, rule)) == cap
    assert_backlog_matches_receipts(beta, rule)
    # Wall time is a latency budget: checked only in the latency lane, on SQLite.
    if os.environ.get("OMNIGENT_LATENCY_BUDGETS") == "1" and beta._engine.dialect.name == "sqlite":
        assert recount_seconds < 2.0, f"Recount exceeded 2 seconds: {recount_seconds:.6f}"


LIFECYCLE_FIELDS = {
    "id",
    "revision",
    "created_by",
    "created_at",
    "request_key",
    "manager_task_id",
    "manager_operation",
    "desired_state",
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
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog")
    with recorded_statements(engines=[beta._engine]) as statements:
        result = beta.transition_delivery(
            rule.project_id, key, "pending", "held", DeliveryReason.CONNECTION_CHANGED
        )
    assert result.invalid_transition and not result.changed
    assert not statements
    assert receipts(beta, rule) == before
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog") == backlog
    assert beta.transition_delivery(
        rule.project_id,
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
        created_by="other@example.test",
        created_at=2,
        request_key=uuid.uuid4().hex,
        manager_task_id="other",
        manager_operation={"state": "pending"},
        desired_state="paused",
        extra={"future": True},
    )
    assert rule_authority_digest(changed) == rule_authority_digest(rule)


def test_source_item_unavailable_roundtrip_and_writer(ready: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),)))
    assert beta.transition_delivery(
        rule.project_id,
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
    beta.transition_delivery(rule.project_id, old_key, "pending", "delivered", None)
    base = beta.get_doc(rule.project_id, "pending_delivery", old_key).payload
    cap = DOC_KINDS["pending_delivery"].cap
    today = day_of(beta.now())
    rows = []
    for index in range(cap - 1):
        item = occurrence(f"seed-{index}", when=None)
        key = delivery_key(rule, item)
        rows.append(
            {
                "workspace_id": current_workspace_id(),
                "project_id": rule.project_id,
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
                "expires_day": today - 1,
            }
        )
    bulk_seed_receipt_rows(beta, rule, rows)
    assert receipt_count(beta, rule) == cap
    before = checkpoint(beta, rule)
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog")
    fresh = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(fresh)
    assert fresh.id not in backlog.payload["project_by_connection"]
    page = PageResult((occurrence("next"),), next_cursor="after")
    result = beta.accept_page(fresh, fresh.manager_task_id, page)
    assert result.backlog_full and result.accepted == 0
    assert receipt_count(beta, rule) == cap
    assert beta.get_doc(rule.project_id, "pending_delivery", old_key) is not None
    assert checkpoint(beta, rule) == before
    assert checkpoint(beta, fresh) is None
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog") == backlog
    # The purge deletes expired terminal receipts with their counters, freeing the cap.
    purge = beta.purge_steps()[0]
    while purge().deleted:
        pass
    assert beta.accept_page(fresh, fresh.manager_task_id, page).accepted == 1
    receipt_code = DOC_KINDS["pending_delivery"].code
    expiry = {
        row.doc_key: row.expires_day
        for row in project_rows(beta, rule.project_id)
        if row.kind == receipt_code
    }
    # A delivered receipt expires after its retention; an open one never does.
    assert expiry == {
        old_key.encode(): today + DELIVERY_RETENTION_DAYS,
        delivery_key(fresh, occurrence("next")).encode(): None,
    }
    # Re-reading its occurrence in the window keeps the receipt from being purged,
    # and leaves an unrelated terminal receipt as it was.
    next_key = delivery_key(fresh, occurrence("next"))
    delivered = beta.transition_delivery(rule.project_id, next_key, "pending", "delivered")
    assert delivered.changed
    receipts_only = SqlBetaFactoryDoc.kind == receipt_code
    with beta._engine.begin() as connection:
        connection.execute(
            update(SqlBetaFactoryDoc).where(receipts_only).values(expires_day=today)
        )
    compiled: list[str] = []
    replay = _query_hints(
        beta._engine,
        lambda: beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("old"),))),
        {("beta_factory_docs", "PRIMARY")},
        compiled=compiled,
    )
    assert replay.duplicate == 1
    refresh = "UPDATE beta_factory_docs FORCE INDEX (PRIMARY) SET expires_day"
    assert any(sql.startswith(refresh) for sql in compiled)
    expiry = {
        row.doc_key: row.expires_day
        for row in project_rows(beta, rule.project_id)
        if row.kind == receipt_code
    }
    assert expiry == {old_key.encode(): today + DELIVERY_RETENTION_DAYS, next_key.encode(): today}


def test_disconnect_last_connection_keeps_dedupe_history_for_reconnect(ready: Any) -> None:
    beta, rules, rule = ready
    page = PageResult(
        (occurrence("timed"), occurrence("untimed", when=None), occurrence("open", when=None))
    )
    beta.accept_page(rule, rule.manager_task_id, page)
    for item in page.occurrences[:2]:
        beta.transition_delivery(
            rule.project_id, delivery_key(rule, item), "pending", "delivered", None
        )
    keys = {doc.key for doc in receipts(beta, rule)}
    before = receipts(beta, rule)
    refused = beta.disconnect_connection_deliveries(rule.project_id, rule.id)
    assert refused.rule_present and not refused.disconnected
    assert receipts(beta, rule) == before
    # Remove the rule, then connect a new one for the same source and destination.
    assert beta.delete_doc(rule.project_id, "connection_rule", rule.id)
    result = beta.disconnect_connection_deliveries(rule.project_id, rule.id)
    assert result.disconnected and result.invalidated == 1
    kept = receipts(beta, rule)
    assert {doc.key for doc in kept} == keys
    assert sorted(doc.payload["state"] for doc in kept) == [
        "delivered",
        "delivered",
        "invalidated",
    ]
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload
    assert backlog["project_by_connection"] == {}
    assert backlog["open"] == 0 and backlog["by_connection"] == {}
    again = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(again)
    replay = beta.accept_page(again, again.manager_task_id, page)
    assert (replay.accepted, replay.duplicate, replay.dropped) == (0, 3, 0)
    assert {doc.key for doc in receipts(beta, rule)} == keys
    assert_backlog_matches_receipts(beta, rule)


def test_kept_history_cannot_be_reobserved_by_new_rule(ready: Any) -> None:
    beta, rules, rule = ready
    old = occurrence("old")
    beta.accept_page(rule, rule.manager_task_id, PageResult((old,)))
    beta.transition_delivery(
        rule.project_id, delivery_key(rule, old), "pending", "delivered", None
    )
    future = TIME + timedelta(seconds=OVERLAP_SECONDS * 2)
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("future", when=future),)))
    beta.accept_page(rule, rule.manager_task_id, PageResult())
    assert beta.delete_doc(rule.project_id, "connection_rule", rule.id)
    other = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(other)
    older = occurrence("even-older", when=TIME - timedelta(seconds=1))
    result = beta.accept_page(other, other.manager_task_id, PageResult((older, old)))
    # The new rule has no low water yet, so only the kept receipt for "old" dedupes it.
    assert (result.accepted, result.duplicate, result.dropped) == (1, 1, 0)


def test_recount_removes_deleted_rule_from_registry(ready: Any) -> None:
    beta, rules, rule = ready
    other = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(other)
    beta.accept_page(rule, rule.manager_task_id, PageResult())
    beta.accept_page(other, other.manager_task_id, PageResult())
    assert beta.recount_delivery_backlog(rule.project_id).recounted
    assert (
        other.id
        in beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload[
            "project_by_connection"
        ]
    )
    assert beta.delete_doc(other.project_id, "connection_rule", other.id)
    beta.recount_delivery_backlog(rule.project_id)
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload
    assert backlog["project_by_connection"] == {rule.id: rule.project_id}


def test_disconnect_pages_and_gate_write_nothing(
    ready: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    beta, rules, rule = ready
    other = replace(rule, id=uuid.uuid4().hex)
    assert rules.put(other)
    beta.accept_page(other, other.manager_task_id, PageResult((occurrence("other"),)))
    # A rule this disconnect can't see keeps its entry: only this connection leaves it.
    assert beta.delete_doc(other.project_id, "connection_rule", other.id)
    page = PageResult((occurrence("one"), occurrence("two"), occurrence("three")))
    beta.accept_page(rule, rule.manager_task_id, page)
    assert beta.delete_doc(rule.project_id, "connection_rule", rule.id)
    monkeypatch.setattr("omnigent.factory.beta.store.PAGE_MAX", 1)
    result = beta.disconnect_connection_deliveries(rule.project_id, rule.id)
    assert result.disconnected and result.invalidated == len(page.occurrences)
    assert_backlog_matches_receipts(beta, rule)
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload
    assert backlog["project_by_connection"] == {other.id: other.project_id}
    closed = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _: False)
    with recorded_statements(engines=[beta._engine]) as statements:
        assert closed.disconnect_connection_deliveries(rule.project_id, rule.id).gated
    assert not statements


def test_disconnect_rechecks_a_rule_recreated_before_its_receipt_lock(
    ready: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PostgreSQL can't lock a missing rule, so the rule may be recreated and accept a receipt
    after disconnect's check. The patched check stands in for one that ran before that."""
    beta, rules, rule = ready
    assert beta.delete_doc(rule.project_id, "connection_rule", rule.id)
    assert rules.put(rule)
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("new"),)))
    checked = store_module._locked_rule
    calls = []

    def check_before_recreation(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return None if len(calls) == 1 else checked(*args, **kwargs)

    monkeypatch.setattr(store_module, "_locked_rule", check_before_recreation)
    result = beta.disconnect_connection_deliveries(rule.project_id, rule.id)
    assert result.rule_present and not result.disconnected
    assert [doc.payload["state"] for doc in receipts(beta, rule)] == ["pending"]
    assert_backlog_matches_receipts(beta, rule)


@pytest.mark.parametrize("stop", ["rule-recreated", "gate-closed", "rule-recreated-and-deleted"])
def test_disconnect_stopped_between_pages_keeps_counts_and_its_progress(
    ready: Any, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """A disconnect that stops after a committed page leaves counts that match the receipts
    and returns what it cancelled, so the cancelled receipts free their capacity."""
    beta, rules, rule = ready
    # Receipt keys are hashes: the late receipt is the one whose key sorts first.
    late, *items = sorted(
        map(occurrence, ("one", "two", "three", "four")), key=lambda item: delivery_key(rule, item)
    )
    page = PageResult(tuple(items))
    beta.accept_page(rule, rule.manager_task_id, page)
    assert beta.delete_doc(rule.project_id, "connection_rule", rule.id)
    monkeypatch.setattr("omnigent.factory.beta.store.PAGE_MAX", 1)
    write_page, gate = beta._write_delivery, beta._gate
    after_first_page: list[int] = []

    def stop_after_first_page(*args: Any) -> Any:
        result = write_page(*args)
        if not after_first_page:
            after_first_page.append(len(statements))
            if stop == "gate-closed":
                monkeypatch.setattr(beta, "_gate", lambda _: False)
                return result
            assert rules.put(rule)
            if stop == "rule-recreated-and-deleted":
                assert beta.accept_page(rule, rule.manager_task_id, PageResult((late,))).accepted
                assert beta.delete_doc(rule.project_id, "connection_rule", rule.id)
        return result

    monkeypatch.setattr(beta, "_write_delivery", stop_after_first_page)
    with recorded_statements(engines=[beta._engine]) as statements:
        result = beta.disconnect_connection_deliveries(rule.project_id, rule.id)
    monkeypatch.setattr(beta, "_gate", gate)
    if stop == "rule-recreated-and-deleted":
        # The scan passed the late receipt's key before it arrived, so its count stays.
        assert result.incomplete and not result.disconnected
        assert result.invalidated == len(page.occurrences)
        late_key = delivery_key(rule, late)
        late_state = beta.get_doc(rule.project_id, "pending_delivery", late_key).payload["state"]
        assert late_state == "pending"
        assert_backlog_matches_receipts(beta, rule)
        backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload
        assert backlog["project_by_connection"] == {rule.id: rule.project_id}
        again = beta.disconnect_connection_deliveries(rule.project_id, rule.id)
        assert again.disconnected and again.invalidated == 1
        cancelled = beta.get_doc(rule.project_id, "pending_delivery", late_key).payload
        assert cancelled["state"] == "invalidated"
        backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload
        assert backlog["project_by_connection"] == {} and backlog["by_connection"] == {}
        return
    assert result.invalidated == 1 and not result.disconnected
    states = sorted(doc.payload["state"] for doc in receipts(beta, rule))
    assert states == ["invalidated", "pending", "pending"]
    assert_backlog_matches_receipts(beta, rule)
    if stop == "gate-closed":
        assert result.gated and len(statements) == after_first_page[0]
        return
    assert result.rule_present
    monkeypatch.setattr(store_module, "CONNECTION_BACKLOG_LIMIT", len(page.occurrences))
    new = beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("new"),)))
    assert new.accepted == 1


@pytest.mark.parametrize("target", ["held", "delivered"])
def test_stored_authority_matches_under_both_locks(ready: Any, target: Any) -> None:
    beta, _, rule = ready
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
            rule.project_id,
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
    assert beta.get_doc(rule.project_id, "pending_delivery", key).payload["state"] == target
    assert_backlog_matches_receipts(beta, rule)


@pytest.mark.parametrize("target", ["held", "delivered"])
@pytest.mark.parametrize(
    "change", ["authority", "paused", "provider_instance", "provider", "deleted", "legacy"]
)
def test_stored_authority_rejects_stale_decision(
    ready: Any, db_uri: str, target: Any, change: str
) -> None:
    beta, _, rule = ready
    item = replace(occurrence(), provider_instance=rule.provider_instance)
    if change == "provider_instance":
        item = replace(item, provider_instance="other")
    elif change == "provider":
        item = replace(item, provider="linear")
    beta.accept_page(rule, rule.manager_task_id, PageResult((item,)))
    if change == "authority":
        _write_rule(beta, rule, source_scope={"project": "OTHER"})
    elif change == "paused":
        _write_rule(beta, rule, desired_state="paused")
    elif change == "deleted":
        assert beta.delete_doc(rule.project_id, "connection_rule", rule.id)
    elif change == "legacy":
        # A receipt stored without an authority digest can't be held or delivered.
        key = delivery_key(rule, item)
        stored = dict(beta.get_doc(rule.project_id, "pending_delivery", key).payload)
        del stored["authority_digest"]
        beta.put_doc(rule.project_id, "pending_delivery", key, stored)
    before = receipts(beta, rule)
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog")
    counters = _docs(db_uri, rule.project_id, 0)
    with recorded_statements(engines=[beta._engine]) as statements:
        result = beta.transition_delivery(
            rule.project_id,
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
    assert beta.get_doc(rule.project_id, "delivery_backlog", "backlog") == backlog
    assert _docs(db_uri, rule.project_id, 0) == counters
    assert_backlog_matches_receipts(beta, rule)


def test_invalidation_skips_the_authority_recheck(ready: Any) -> None:
    beta, _, rule = ready
    item = occurrence()
    beta.accept_page(rule, rule.manager_task_id, PageResult((item,)))
    _write_rule(beta, rule, source_scope={"project": "OTHER"})
    assert beta.delete_doc(rule.project_id, "connection_rule", rule.id)
    result = beta.transition_delivery(
        rule.project_id,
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


def _write_rule(beta: Any, rule: Any, **changes: Any) -> None:
    """Write *rule*'s stored fields as its lifecycle steps do, outside the rule's revision."""
    assert beta.update_claim_metadata(
        rule.project_id, "connection_rule", rule.id, changes, claim_kind=None
    )


@pytest.mark.parametrize("repaired", [False, True])
def test_lost_acknowledgment_and_reassignment_around_watcher_repair(
    ready: Any, request: pytest.FixtureRequest, repaired: bool
) -> None:
    beta, _, rule = ready
    first = PageResult((assignment("10001", TIME),), next_cursor="after-10001")
    assert beta.accept_page(rule, rule.manager_task_id, first).accepted == 1
    if repaired:
        # Repair gives the watcher a new manager task; only that task may accept pages.
        _, _, _, tasks, _ = request.getfixturevalue("connections")
        repaired_rule = replace(rule, manager_task_id=_task(tasks).id)
        _write_rule(beta, repaired_rule, manager_task_id=repaired_rule.manager_task_id)
        assert beta.accept_page(rule, rule.manager_task_id, first).stale
        rule = repaired_rule
    before = receipts(beta, rule)
    backlog = beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload
    # The acknowledgment was lost, so the same page comes back.
    with recorded_statements(engines=[beta._engine]) as statements:
        retry = beta.accept_page(rule, rule.manager_task_id, first)
    assert (retry.accepted, retry.duplicate, retry.dropped) == (0, 1, 0)
    assert not any(sql.lstrip().upper().startswith("INSERT") for sql in statements)
    assert receipts(beta, rule) == before
    after = beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload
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
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence("a"),)))
    beta.accept_page(rule, rule.manager_task_id, PageResult(next_cursor="a-cursor"))
    assert checkpoint(beta, rule).payload["low_water"] == TIME.timestamp()
    if edit == "source":
        edited = replace(rule, source_scope={"project": "OTHER"})
        _write_rule(beta, edited, source_scope=edited.source_scope)
    else:
        _, _, _, tasks, _ = request.getfixturevalue("connections")
        edited = replace(rule, manager_task_id=_task(tasks).id)
        _write_rule(beta, edited, manager_task_id=edited.manager_task_id)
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
        rule.project_id,
        "pending_delivery",
        delivery_key(rule, occurrence("at-floor", when=floor)),
    )


def test_oversized_occurrence_is_dropped_as_a_coverage_gap(ready: Any) -> None:
    beta, _, rule = ready
    long_item = occurrence(RESTRICTED * 12, when=TIME + timedelta(seconds=1))
    page = PageResult((occurrence("first"), long_item), next_cursor="next")
    result = beta.accept_page(rule, rule.manager_task_id, page)
    assert (result.accepted, result.dropped, result.coverage_gap) == (1, 1, "oversized_occurrence")
    assert RESTRICTED not in repr(result)
    assert [doc.payload["item_id"] for doc in receipts(beta, rule)] == ["first"]
    assert checkpoint(beta, rule).payload["coverage_gap"] == "oversized_occurrence"
    forwarded = beta.accept_forwarded(rule, rule.manager_task_id, long_item)
    assert forwarded == AcceptForwardedResult(dropped=True)
    assert [doc.payload["item_id"] for doc in receipts(beta, rule)] == ["first"]
    assert_backlog_matches_receipts(beta, rule)


def test_damaged_backlog_is_unreadable_on_the_unlocked_path(ready: Any, db_uri: str) -> None:
    beta, rules, rule = ready
    # A rule in another project, so an empty backlog would point the check at the wrong one.
    rule = replace(rule, id=uuid.uuid4().hex, project_id=uuid.uuid4().hex)
    assert rules.put(rule)
    item = replace(occurrence(), provider_instance=rule.provider_instance)
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((item,))).accepted == 1
    before = receipts(beta, rule)
    _damage(db_uri, rule.project_id, "delivery_backlog")
    with pytest.raises(BetaStoreError, match="Unreadable delivery backlog"):
        beta.transition_delivery(
            rule.project_id,
            delivery_key(rule, item),
            "pending",
            "delivered",
            None,
        )
    assert receipts(beta, rule) == before


@pytest.mark.parametrize(
    "wakes",
    [{"wake_hour": "1", "wakes": -1}, {"wakes": True}],
    ids=["malformed", "count-type"],
)
def test_an_unreadable_wake_count_refuses_a_forward(ready: Any, wakes: dict[str, Any]) -> None:
    beta, _, rule = ready
    assert beta.accept_forwarded(rule, rule.manager_task_id, occurrence("first")).receipt
    stored = beta.get_doc(rule.project_id, "delivery_backlog", "backlog").payload
    beta.put_doc(rule.project_id, "delivery_backlog", "backlog", {**stored, **wakes})
    with pytest.raises(BetaStoreError, match="Unreadable delivery backlog"):
        beta.accept_forwarded(rule, rule.manager_task_id, occurrence("second"))
    assert len(receipts(beta, rule)) == 1


def test_delivery_records_drop_a_field_named_extra_on_write(ready: Any) -> None:
    beta, _, rule = ready
    beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),)))
    record = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    unknown = {"future": 1, "extra": "dropped"}
    assert replace(record, extra=unknown).to_payload() == {**record.to_payload(), "future": 1}
    for empty in (DeliveryBacklog(), WatcherCheckpoint()):
        assert replace(empty, extra=unknown).to_payload() == {**empty.to_payload(), "future": 1}

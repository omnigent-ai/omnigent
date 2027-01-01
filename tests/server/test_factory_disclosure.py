"""Guard event disclosure and source replies against lost Owner authority and source access."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from typing import Any, Literal

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import SqlProject
from omnigent.entities import Project
from omnigent.factory.beta.acceptance import DeliveryReason, PendingDelivery, delivery_key
from omnigent.factory.beta.connection_rules import ConnectionRule, ConnectionRuleStore
from omnigent.factory.beta.disclosure import (
    ItemFetch,
    TicketLink,
    decide_disclosure,
    decide_source_reply,
)
from omnigent.factory.beta.source_access import Granted, NotVisible, Revoked, SourceGrant, Unknown
from omnigent.factory.connectors.types import Item, PageResult
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server.test_factory_accept_page import (
    RESTRICTED,
    connections,  # noqa: F401
    occurrence,
    ready,  # noqa: F401
    receipts,
)
from tests.server.test_factory_connection_rule_ownership import _task

OTHER = "admin@example.test"
TICKET = "ticket"
ITEM = Item(RESTRICTED, RESTRICTED, {"private": (RESTRICTED,)})
BLANK = Item("", "")
STATES = {"pending", "held", "delivered", "invalidated"}


@dataclass
class World:
    """A rule and its accepted receipt, with every project owned by the rule's principal.

    :param spare: Another project the principal owns, which the rule doesn't name.
    """

    beta: Any
    rules: ConnectionRuleStore
    rule: ConnectionRule
    record: PendingDelivery
    projects: SqlAlchemyProjectStore
    tasks: Any
    spare: str

    def projects_by_id(self) -> dict[str, Project]:
        return self.projects.get_for_access([self.rule.project_id, self.spare])

    def stored_record(self) -> PendingDelivery:
        return PendingDelivery.from_payload(receipts(self.beta, self.rule)[0].payload)

    def backlog(self) -> Any:
        return self.beta.get_doc(self.rule.project_id, "delivery_backlog", "backlog")


def make_world(request: pytest.FixtureRequest, db_uri: str) -> World:
    beta, rules, original = request.getfixturevalue("ready")
    projects = SqlAlchemyProjectStore(db_uri)
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    principal = original.account_ref.principal_user_id
    project, spare = uuid.uuid4().hex, uuid.uuid4().hex
    for project_id in (project, spare):
        projects.create(project_id, project_id, principal)
        settings.update(project_id, actor_user_id=principal, changes={"enabled": True})
    rule = replace(original, project_id=project)
    assert rules.put(rule)
    page = PageResult((occurrence(RESTRICTED),))
    assert beta.accept_page(rule, rule.manager_task_id, page).accepted == 1
    record = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    tasks = request.getfixturevalue("connections")[3]
    return World(beta, rules, rule, record, projects, tasks, spare)


def change_state(world: World, state: str) -> PendingDelivery:
    if state != world.record.state:
        reason = None if state == "delivered" else DeliveryReason.ACCESS_UNAVAILABLE
        assert world.beta.transition_delivery(
            world.rule.project_id, world.record.dedup_key, "pending", state, reason
        ).changed
    return world.stored_record()


def make_change(
    world: World, record: PendingDelivery, change: str
) -> tuple[PendingDelivery, ConnectionRule | None]:
    """Make *change*, or each of its ``+``-joined parts, after acceptance; the record and
    rule as they are now."""
    if "+" in change:
        *first, last = change.split("+")
        for part in first:
            record, _ = make_change(world, record, part)
        return make_change(world, record, last)
    beta, rule = world.beta, world.rule
    if change in {"provider_mismatch", "instance_mismatch", "missing_digest"}:
        if change == "provider_mismatch":
            record = replace(record, provider="linear")
        elif change == "instance_mismatch":
            record = replace(record, provider_instance="other")
        payload = record.to_payload()
        if change == "missing_digest":
            record = replace(record, authority_digest="")
            payload.pop("authority_digest")
        assert beta.put_doc(rule.project_id, "pending_delivery", record.dedup_key, payload)
    if change == "source_owner_changed":
        # After acceptance, someone else becomes the owner of the rule's project.
        owner = sa.update(SqlProject).where(SqlProject.id == rule.project_id)
        with world.projects._engine.begin() as connection:
            connection.execute(owner.values(user_id=OTHER))
    edits: dict[str, Any] = {
        "principal": {
            "account_ref": {
                "connection_ref": rule.account_ref.connection_ref,
                "principal_user_id": OTHER,
            }
        },
        "paused": {"desired_state": "paused"},
    }
    if change == "repair":
        # A watcher Repair gives the rule a new manager task, written without a revision.
        edits[change] = {"manager_task_id": _task(world.tasks).id}
    if change in edits:
        assert world.beta.update_claim_metadata(
            rule.project_id, "connection_rule", rule.id, edits[change], claim_kind=None
        )
    current = None if change == "missing" else world.rules.get(rule.project_id, rule.id)
    if change == "other_connection":
        # A record bound to rule A, checked against rule B with the same authority.
        assert current is not None
        current = replace(current, id=uuid.uuid4().hex)
    if change == "project_moved":
        # The rule now names another project its principal also owns; only the digest sees it.
        assert current is not None
        current = replace(current, project_id=world.spare)
    return record, current


class Source:
    """The provider boundary: answers every read with one outcome and records each call."""

    def __init__(self, item: ItemFetch, permission: SourceGrant = Granted()) -> None:
        self.item, self.permission = item, permission
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def fetch_item(self, *, item_id: str, **ask: Any) -> ItemFetch:
        self.calls.append(("fetch_item", {"item_id": item_id, **ask}))
        return self.item

    async def post_permission(self, **ask: Any) -> SourceGrant:
        self.calls.append(("post_permission", ask))
        return self.permission


def source_ask(rule: ConnectionRule) -> dict[str, Any]:
    return {
        "project_id": rule.project_id,
        "connection_ref": rule.account_ref.connection_ref,
        "principal_user_id": rule.account_ref.principal_user_id,
        "provider": rule.provider,
        "provider_instance": rule.provider_instance,
        "source_scope": rule.source_scope,
        "scope_key": rule.scope_key,
    }


def assert_read_only(world: World, record: PendingDelivery, backlog: Any, statements: Any) -> None:
    assert not any(is_write_statement(sql) for sql in statements)
    assert world.stored_record() == record
    assert world.backlog() == backlog


def assert_restricted_hidden(decision: Any) -> None:
    text = repr(decision) + str(decision)
    assert RESTRICTED not in text
    assert not any(user in text for user in (OTHER, "owner@example.test"))


FETCHED = {"none", "held", "repair"}


@pytest.mark.parametrize(
    "change,outcome,action,reason",
    [
        ("none", Unknown("factory_disabled"), "defer", None),
        # A 401, or a 401 or 403 on the source.
        ("none", Revoked("provider_denied"), "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        # The item alone is hidden or gone while its source is readable.
        ("none", NotVisible(), "invalidate", DeliveryReason.SOURCE_ITEM_UNAVAILABLE),
        ("none", ITEM, "disclose", None),
        ("held", ITEM, "disclose", None),
        ("delivered", BLANK, "skip", None),
        ("invalidated", BLANK, "skip", None),
        ("missing", BLANK, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        # A paused rule waits before the authority and owner checks.
        ("paused+project_moved", BLANK, "defer", None),
        ("paused+source_owner_changed", BLANK, "defer", None),
        ("principal", BLANK, "invalidate", DeliveryReason.CONNECTION_CHANGED),
        ("other_connection", ITEM, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("source_owner_changed", ITEM, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("project_moved", BLANK, "invalidate", DeliveryReason.CONNECTION_CHANGED),
        ("provider_mismatch", BLANK, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("instance_mismatch", BLANK, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("missing_digest", BLANK, "invalidate", DeliveryReason.CONNECTION_CHANGED),
        ("repair", ITEM, "disclose", None),
    ],
)
async def test_current_authority_before_disclosure(
    request: pytest.FixtureRequest,
    db_uri: str,
    change: str,
    outcome: ItemFetch,
    action: str,
    reason: DeliveryReason | None,
) -> None:
    world = make_world(request, db_uri)
    record = change_state(world, change if change in STATES else "pending")
    record, current = make_change(world, record, change)
    projects, backlog = world.projects_by_id(), world.backlog()
    source = Source(outcome)
    with recorded_statements(engines=[world.beta._engine, world.projects._engine]) as statements:
        decision = await decide_disclosure(
            record, current_rule=current, projects=projects, fetch_item=source.fetch_item
        )
    assert (decision.action, decision.reason) == (action, reason)
    assert_restricted_hidden(decision)
    assert_read_only(world, record, backlog, statements)
    expected = {"item_id": record.item_id, **source_ask(current or world.rule)}
    assert source.calls == ([("fetch_item", expected)] if change in FETCHED else [])
    assert decision.item is (outcome if action == "disclose" else None)


@pytest.mark.parametrize("single_user", [True, False], ids=["single-user", "multi-user"])
async def test_an_ownerless_projects_rules_are_the_local_users_on_a_single_user_server(
    request: pytest.FixtureRequest, db_uri: str, monkeypatch: pytest.MonkeyPatch, single_user: bool
) -> None:
    world = make_world(request, db_uri)
    ownerless = sa.update(SqlProject).where(SqlProject.id == world.rule.project_id)
    with world.projects._engine.begin() as connection:
        connection.execute(ownerless.values(user_id=None))
    local = replace(
        world.rule,
        id=uuid.uuid4().hex,
        account_ref=replace(world.rule.account_ref, principal_user_id=RESERVED_USER_LOCAL),
        manager_task_id=_task(world.tasks).id,
    )
    assert world.rules.put(local)
    item = occurrence("local")
    page = PageResult((item,))
    assert world.beta.accept_page(local, local.manager_task_id, page).accepted == 1
    stored = world.beta.get_doc(local.project_id, "pending_delivery", delivery_key(local, item))
    record = PendingDelivery.from_payload(stored.payload)
    if single_user:
        monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    else:
        monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    decision = await decide_disclosure(
        record,
        current_rule=local,
        projects=world.projects_by_id(),
        fetch_item=Source(ITEM).fetch_item,
    )
    if single_user:
        assert (decision.action, decision.reason) == ("disclose", None)
    else:
        assert (decision.action, decision.reason) == (
            "invalidate",
            DeliveryReason.ACCESS_UNAVAILABLE,
        )


# How each row's TicketLink differs from one naming TICKET on the record's own item.
LINKS: dict[str, dict[str, Any]] = {
    "link_other_item": {"item_id": "other"},
    "link_other_instance": {"provider_instance": "other"},
    # Another source can have an item with the same id, as GitHub repositories do.
    "link_other_source": {"scope_key": "other"},
    "link_other_project": {"ticket_project_id": "other-project"},
    "link_ticket_gone": {"ticket_project_id": None},
    "link_other_ticket": {"ticket_id": "other-ticket"},
}
REPLY_REACHES_SOURCE = {"none", "no_ticket"}


@pytest.mark.parametrize(
    "change,item,permission,action,reason",
    [
        ("none", ITEM, Granted(), "post", None),
        # Allow turned off after delivery, or a retry after opting out, is checked first.
        ("replies_off", ITEM, Granted(), "cancel", "replies_off"),
        ("replies_off+pending", ITEM, Granted(), "cancel", "replies_off"),
        # A voluntary answer needs no ticket.
        ("no_ticket", ITEM, Granted(), "post", None),
        ("pending", ITEM, Granted(), "wait", "not_delivered"),
        ("held", ITEM, Granted(), "wait", "not_delivered"),
        ("invalidated", ITEM, Granted(), "cancel", "delivery_invalidated"),
        ("paused", ITEM, Granted(), "wait", "rule_paused"),
        ("source_owner_changed", ITEM, Granted(), "cancel", DeliveryReason.ACCESS_UNAVAILABLE),
        ("unlinked", ITEM, Granted(), "cancel", "ticket_not_linked"),
        *((change, ITEM, Granted(), "cancel", "link_mismatch") for change in LINKS),
        (
            "none",
            Revoked("provider_denied"),
            Granted(),
            "cancel",
            DeliveryReason.ACCESS_UNAVAILABLE,
        ),
        ("none", NotVisible(), Granted(), "cancel", DeliveryReason.SOURCE_ITEM_UNAVAILABLE),
        # Factory being off waits at the item step, as it does at the permission step.
        ("none", Unknown("factory_disabled"), Granted(), "wait", "factory_disabled"),
        (
            "none",
            Unknown("credential_expired"),
            Granted(),
            "block",
            DeliveryReason.ACCESS_UNAVAILABLE,
        ),
        ("none", ITEM, Revoked("provider_denied"), "cancel", "source_access_revoked"),
        ("none", ITEM, Unknown("rate_limited"), "block", "source_access_unknown"),
        ("none", ITEM, Unknown("factory_disabled"), "wait", "factory_disabled"),
    ],
)
async def test_source_reply_rechecks_every_attempt(
    request: pytest.FixtureRequest,
    db_uri: str,
    change: str,
    item: ItemFetch,
    permission: SourceGrant,
    action: str,
    reason: Any,
) -> None:
    parts = set(change.split("+"))
    world = make_world(request, db_uri)
    record = change_state(world, next(iter(parts & STATES), "delivered"))
    record, current = make_change(world, record, change)
    ticket_id = None if "no_ticket" in parts else TICKET
    link = None
    if parts.isdisjoint({"unlinked", "no_ticket"}):
        link = TicketLink(
            record.provider_instance,
            world.rule.scope_key,
            record.item_id,
            TICKET,
            world.rule.project_id,
        )
        link = replace(link, **LINKS.get(change, {}))
    projects, backlog = world.projects_by_id(), world.backlog()
    source = Source(item, permission)
    with recorded_statements(engines=[world.beta._engine, world.projects._engine]) as statements:
        decision = await decide_source_reply(
            record,
            allow_reply="replies_off" not in parts,
            ticket_id=ticket_id,
            current_rule=current,
            ticket_link=link,
            projects=projects,
            fetch_item=source.fetch_item,
            post_permission=source.post_permission,
        )
    assert (decision.action, decision.reason) == (action, reason)
    assert_restricted_hidden(decision)
    assert RESTRICTED not in repr(link)
    assert_read_only(world, record, backlog, statements)
    ask = source_ask(current or world.rule)
    expected: list[tuple[str, dict[str, Any]]] = []
    if change in REPLY_REACHES_SOURCE:
        expected.append(("fetch_item", {"item_id": record.item_id, **ask}))
        if isinstance(item, Item):
            expected.append(("post_permission", ask))
    assert source.calls == expected


@pytest.mark.parametrize("change", [{"provider": "linear"}, {"provider_instance": "other"}])
@pytest.mark.parametrize("decide", ["disclosure", "source_reply"])
async def test_source_change_ends_authority_through_digest(
    request: pytest.FixtureRequest, db_uri: str, decide: str, change: dict[str, Any]
) -> None:
    world = make_world(request, db_uri)
    record = change_state(world, "pending" if decide == "disclosure" else "delivered")
    stored = world.rules.get(world.rule.project_id, world.rule.id)
    assert stored is not None
    # The digest catches the edit before authority_lost compares the event's provider.
    current = replace(stored, **change)
    source = Source(ITEM)
    projects = world.projects_by_id()
    if decide == "disclosure":
        decision: Any = await decide_disclosure(
            record, current_rule=current, projects=projects, fetch_item=source.fetch_item
        )
    else:
        link = TicketLink(
            record.provider_instance, stored.scope_key, record.item_id, TICKET, stored.project_id
        )
        decision = await decide_source_reply(
            record,
            allow_reply=True,
            ticket_id=TICKET,
            current_rule=current,
            ticket_link=link,
            projects=projects,
            fetch_item=source.fetch_item,
            post_permission=source.post_permission,
        )
    assert (decision.action, decision.reason) == (
        "invalidate" if decide == "disclosure" else "cancel",
        DeliveryReason.CONNECTION_CHANGED,
    )
    assert source.calls == []


async def test_pause_then_resume_discloses(request: pytest.FixtureRequest, db_uri: str) -> None:
    world = make_world(request, db_uri)
    rule, record = world.rule, world.record
    backlog = world.backlog()
    source = Source(ITEM)
    states: tuple[Literal["paused", "active"], ...] = ("paused", "active")
    for state in states:
        changes = {"desired_state": state}
        assert world.beta.update_claim_metadata(
            rule.project_id, "connection_rule", rule.id, changes, claim_kind=None
        )
        current = world.rules.get(rule.project_id, rule.id)
        with recorded_statements(engines=[world.beta._engine]) as statements:
            decision = await decide_disclosure(
                record,
                current_rule=current,
                projects=world.projects_by_id(),
                fetch_item=source.fetch_item,
            )
        assert decision.action == ("defer" if state == "paused" else "disclose")
        assert decision.reason is None
        assert [ask["item_id"] for _, ask in source.calls] == (
            [] if state == "paused" else [record.item_id]
        )
        assert_restricted_hidden(decision)
        assert_read_only(world, record, backlog, statements)
    assert world.beta.transition_delivery(
        rule.project_id, record.dedup_key, "pending", "delivered", None
    ).changed
    assert world.backlog().payload["open"] == backlog.payload["open"] - 1

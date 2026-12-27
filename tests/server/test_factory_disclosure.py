"""Guard event disclosure and source replies against lost Owner authority and source access."""

from __future__ import annotations

import inspect
import uuid
from dataclasses import dataclass, replace
from typing import Any, Literal

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import SqlProject, SqlProjectShare
from omnigent.entities import Project
from omnigent.factory.beta.acceptance import AUTHORITY_FIELDS, DeliveryReason, PendingDelivery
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
from omnigent.server.auth import LEVEL_COMMENT, LEVEL_MANAGE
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
# After acceptance, the project goes to someone else and the rule's principal keeps this.
NOT_OWNER = {
    "source_manager": ("source", LEVEL_MANAGE),
    "source_commenter": ("source", LEVEL_COMMENT),
    "source_owner_changed": ("source", None),
    "destination_manager": ("destination", LEVEL_MANAGE),
    "destination_commenter": ("destination", LEVEL_COMMENT),
    "destination_owner_changed": ("destination", None),
}


@dataclass
class World:
    """A rule and its accepted receipt, with every project owned by the rule's principal."""

    beta: Any
    rules: ConnectionRuleStore
    rule: ConnectionRule
    record: PendingDelivery
    projects: SqlAlchemyProjectStore
    tasks: Any

    @property
    def principal(self) -> str:
        return self.rule.account_ref.principal_user_id

    def projects_by_id(self) -> dict[str, Project]:
        return self.projects.get_for_access(
            [self.rule.project_id, self.rule.destination_project_id]
        )

    def stored_record(self) -> PendingDelivery:
        return PendingDelivery.from_payload(receipts(self.beta, self.rule)[0].payload)

    def backlog(self) -> Any:
        return self.beta.get_doc(self.rule.destination_project_id, "delivery_backlog", "backlog")


def make_world(
    request: pytest.FixtureRequest, db_uri: str, *, same_project: bool = False, **changes: Any
) -> World:
    """A rule that delivers to its own project, or by default to a second one."""
    beta, rules, original = request.getfixturevalue("ready")
    projects = SqlAlchemyProjectStore(db_uri)
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    principal = original.account_ref.principal_user_id
    source = uuid.uuid4().hex
    destination = source if same_project else uuid.uuid4().hex
    for project_id in {source, destination}:
        projects.create(project_id, project_id, principal)
        settings.update(project_id, actor_user_id=principal, changes={"enabled": True})
    rule = replace(original, project_id=source, destination_project_id=destination, **changes)
    assert rules.put(rule, expected_revision=None)
    page = PageResult((occurrence(RESTRICTED),))
    assert beta.accept_page(rule, rule.manager_task_id, page).accepted == 1
    record = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    tasks = request.getfixturevalue("connections")[3]
    return World(beta, rules, rule, record, projects, tasks)


def change_state(world: World, state: str) -> PendingDelivery:
    if state != world.record.state:
        reason = None if state == "delivered" else DeliveryReason.ACCESS_UNAVAILABLE
        assert world.beta.transition_delivery(
            world.rule.destination_project_id, world.record.dedup_key, "pending", state, reason
        ).changed
    return world.stored_record()


def make_change(
    world: World, record: PendingDelivery, change: str
) -> tuple[PendingDelivery, ConnectionRule | None]:
    """Make *change*, or each of its ``+``-joined parts, after acceptance; the record and
    rule as they are now."""
    if "+" in change:
        for part in change.split("+"):
            record, current = make_change(world, record, part)
        return record, current
    beta, rule, principal = world.beta, world.rule, world.principal
    destination = rule.destination_project_id
    if change in {
        "provider_mismatch",
        "instance_mismatch",
        "principal_mismatch",
        "missing_digest",
    }:
        if change == "provider_mismatch":
            record = replace(record, provider="linear")
        elif change == "instance_mismatch":
            record = replace(record, provider_instance="other")
        elif change == "principal_mismatch":
            record = replace(record, principal_user_id=OTHER)
        payload = record.to_payload()
        if change == "missing_digest":
            record = replace(record, authority_digest="")
            payload.pop("authority_digest")
        assert beta.put_doc(destination, "pending_delivery", record.dedup_key, payload)
    if change in NOT_OWNER:
        role, level = NOT_OWNER[change]
        project_id = rule.project_id if role == "source" else destination
        with world.projects._engine.begin() as connection:
            connection.execute(
                sa.update(SqlProject).where(SqlProject.id == project_id).values(user_id=OTHER)
            )
            if level is not None:
                # Projects never grant Commenter, so its stored row goes in directly.
                connection.execute(
                    sa.insert(SqlProjectShare).values(
                        project_id=project_id,
                        user_id=principal,
                        level=level,
                        created_at=1,
                        created_by=OTHER,
                    )
                )
    edits: dict[str, Any] = {
        "destination": {"destination_project_id": rule.project_id},
        "principal": {"account_ref": replace(rule.account_ref, principal_user_id=OTHER)},
        "scope_edit": {"source_scope": {"project": "OTHER"}, "scope_key": "other"},
        "events_edit": {"events": ["created"]},
        "filters_edit": {"filters": {"status": "open"}},
        "paused": {"desired_state": "paused"},
        "link_toggled": {"post_ticket_link": not rule.post_ticket_link},
        "revision": {},
    }
    if change in {"repair", "repair_other_account"}:
        # A watcher repair through the rule store gives it a new manager task.
        edits[change] = {"manager_task_id": _task(world.tasks).id}
        if change == "repair_other_account":
            edits[change]["account_ref"] = replace(
                rule.account_ref, connection_ref="other-account"
            )
    if change in edits:
        updated = replace(rule, revision=rule.revision + 1, **edits[change])
        assert world.rules.put(updated, expected_revision=rule.revision)
    current = None if change == "missing" else world.rules.get(rule.project_id, rule.id)
    if change == "other_connection":
        # The caller passes some other connection's rule with the same authority.
        assert current is not None
        current = replace(current, id=uuid.uuid4().hex)
    return record, current


class Source:
    """The provider boundary: answers every read with one outcome and records each call."""

    def __init__(self, item: ItemFetch, permission: SourceGrant = Granted()) -> None:
        self.item, self.permission = item, permission
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def fetch_item(self, *, item_id: str, **ask: Any) -> ItemFetch:
        self.calls.append(("fetch_item", {"item_id": item_id, **ask}))
        # The real read refuses a scope key that doesn't match the rule's source.
        return Unknown("binding_mismatch") if ask["scope_key"] == "mismatch" else self.item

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


FETCHED = {"none", "held", "scope_key", "revision", "repair"}


@pytest.mark.parametrize(
    "change,outcome,action,reason",
    [
        ("none", Unknown("factory_disabled"), "defer", DeliveryReason.ACCESS_UNAVAILABLE),
        ("none", Unknown("credential_expired"), "defer", DeliveryReason.ACCESS_UNAVAILABLE),
        ("none", Unknown("provider_error"), "defer", DeliveryReason.ACCESS_UNAVAILABLE),
        # A 401, or a 401 or 403 on the source.
        ("none", Revoked("provider_denied"), "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("none", Revoked("scope_not_found"), "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("none", Revoked("account_mismatch"), "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        # The item alone is hidden or gone while its source is readable.
        ("none", NotVisible(), "invalidate", DeliveryReason.SOURCE_ITEM_UNAVAILABLE),
        ("none", ITEM, "disclose", None),
        ("held", Unknown("provider_error"), "defer", DeliveryReason.ACCESS_UNAVAILABLE),
        ("held", Revoked("provider_denied"), "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("held", NotVisible(), "invalidate", DeliveryReason.SOURCE_ITEM_UNAVAILABLE),
        ("held", ITEM, "disclose", None),
        ("delivered", BLANK, "skip", None),
        ("invalidated", BLANK, "skip", None),
        ("missing", BLANK, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("paused", BLANK, "defer", None),
        # A paused rule waits before the account and owner checks.
        ("paused+source_owner_changed", BLANK, "defer", None),
        ("principal", BLANK, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("principal_mismatch", BLANK, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("other_connection", ITEM, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("repair_other_account", ITEM, "invalidate", DeliveryReason.CONNECTION_CHANGED),
        ("source_manager", ITEM, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("source_commenter", ITEM, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("source_owner_changed", ITEM, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("destination", BLANK, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("destination_manager", ITEM, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("destination_commenter", ITEM, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("destination_owner_changed", ITEM, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("events_edit", BLANK, "invalidate", DeliveryReason.CONNECTION_CHANGED),
        ("filters_edit", BLANK, "invalidate", DeliveryReason.CONNECTION_CHANGED),
        ("scope_edit", BLANK, "invalidate", DeliveryReason.CONNECTION_CHANGED),
        ("missing_digest", BLANK, "invalidate", DeliveryReason.CONNECTION_CHANGED),
        ("provider_mismatch", BLANK, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("instance_mismatch", BLANK, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("revision", Unknown("provider_error"), "defer", DeliveryReason.ACCESS_UNAVAILABLE),
        ("repair", ITEM, "disclose", None),
        ("scope_key", ITEM, "defer", DeliveryReason.ACCESS_UNAVAILABLE),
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
    scope = {"scope_key": "mismatch"} if change == "scope_key" else {}
    world = make_world(request, db_uri, **scope)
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
    assert RESTRICTED not in repr(outcome)


# How each row's TicketLink differs from one naming TICKET on the record's own item.
LINKS: dict[str, dict[str, Any]] = {
    "link_other_item": {"item_id": "other"},
    "link_other_instance": {"provider_instance": "other"},
    "link_other_project": {"ticket_project_id": "other-project"},
    "link_ticket_gone": {"ticket_project_id": None},
    "link_other_ticket": {"ticket_id": "other-ticket"},
}
REPLY_REACHES_SOURCE = {"none", "link_toggled", "repair", "no_ticket", "link_toggled+no_ticket"}


@pytest.mark.parametrize(
    "change,item,permission,action,reason",
    [
        ("none", ITEM, Granted(), "post", None),
        # Allow turned off after delivery, or a retry after opting out, is checked first.
        ("replies_off", ITEM, Granted(), "cancel", "replies_off"),
        ("replies_off+pending", ITEM, Granted(), "cancel", "replies_off"),
        # A voluntary answer needs no ticket.
        ("no_ticket", ITEM, Granted(), "post", None),
        # Ask only shapes the Lead's prompt, so with Allow on it never changes a reply.
        ("link_toggled", ITEM, Granted(), "post", None),
        ("link_toggled+no_ticket", ITEM, Granted(), "post", None),
        ("repair", ITEM, Granted(), "post", None),
        ("missing", ITEM, Granted(), "cancel", DeliveryReason.ACCESS_UNAVAILABLE),
        ("pending", ITEM, Granted(), "wait", "not_delivered"),
        ("held", ITEM, Granted(), "wait", "not_delivered"),
        ("invalidated", ITEM, Granted(), "cancel", "delivery_invalidated"),
        ("paused", ITEM, Granted(), "wait", "rule_paused"),
        ("paused+source_owner_changed", ITEM, Granted(), "wait", "rule_paused"),
        ("events_edit", ITEM, Granted(), "cancel", DeliveryReason.CONNECTION_CHANGED),
        ("repair_other_account", ITEM, Granted(), "cancel", DeliveryReason.CONNECTION_CHANGED),
        ("principal", ITEM, Granted(), "cancel", DeliveryReason.ACCESS_UNAVAILABLE),
        ("other_connection", ITEM, Granted(), "cancel", DeliveryReason.ACCESS_UNAVAILABLE),
        ("source_manager", ITEM, Granted(), "cancel", DeliveryReason.ACCESS_UNAVAILABLE),
        ("source_commenter", ITEM, Granted(), "cancel", DeliveryReason.ACCESS_UNAVAILABLE),
        (
            "destination_owner_changed",
            ITEM,
            Granted(),
            "cancel",
            DeliveryReason.ACCESS_UNAVAILABLE,
        ),
        ("unlinked", ITEM, Granted(), "cancel", "ticket_not_linked"),
        *((change, ITEM, Granted(), "cancel", "link_mismatch") for change in LINKS),
        # The Lead's ticket is in the destination, not the project the event belongs to.
        ("destination_elsewhere", ITEM, Granted(), "cancel", "link_mismatch"),
        (
            "none",
            Revoked("provider_denied"),
            Granted(),
            "cancel",
            DeliveryReason.ACCESS_UNAVAILABLE,
        ),
        ("none", NotVisible(), Granted(), "cancel", DeliveryReason.SOURCE_ITEM_UNAVAILABLE),
        (
            "none",
            Unknown("credential_expired"),
            Granted(),
            "block",
            DeliveryReason.ACCESS_UNAVAILABLE,
        ),
        ("none", ITEM, Revoked("provider_denied"), "cancel", "reply_permission_revoked"),
        ("none", ITEM, Unknown("factory_disabled"), "wait", "factory_disabled"),
        ("none", ITEM, Unknown("rate_limited"), "block", "reply_permission_unknown"),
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
    world = make_world(request, db_uri, same_project=change != "destination_elsewhere")
    record = change_state(world, next(iter(parts & STATES), "delivered"))
    record, current = make_change(world, record, change)
    ticket_id = None if "no_ticket" in parts else TICKET
    link = None
    if parts.isdisjoint({"unlinked", "no_ticket"}):
        link = TicketLink(record.provider_instance, record.item_id, TICKET, world.rule.project_id)
        if change == "destination_elsewhere":
            link = replace(link, ticket_project_id=world.rule.destination_project_id)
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


def test_source_reply_never_sees_text_or_a_sender() -> None:
    """The Lead writes the reply and Factory picks its target, so neither reaches here."""
    assert set(inspect.signature(decide_source_reply).parameters) == {
        "record",
        "allow_reply",
        "ticket_id",
        "current_rule",
        "ticket_link",
        "projects",
        "fetch_item",
        "post_permission",
    }


def authority_change(rule: ConnectionRule, field_name: str) -> Any:
    return {
        "project_id": uuid.uuid4().hex,
        "provider": "linear",
        "provider_instance": "other",
        "source_scope": {"project": "OTHER"},
        "scope_key": "other",
        "account_ref": replace(rule.account_ref, connection_ref="other-account"),
        "events": ["created"],
        "filters": {"status": "open"},
        "destination_project_id": uuid.uuid4().hex,
    }[field_name]


@pytest.mark.parametrize("field_name", sorted(AUTHORITY_FIELDS))
@pytest.mark.parametrize("decide", ["disclosure", "source_reply"])
async def test_each_authority_field_ends_authority(
    request: pytest.FixtureRequest, db_uri: str, decide: str, field_name: str
) -> None:
    world = make_world(request, db_uri, same_project=True)
    record = change_state(world, "pending" if decide == "disclosure" else "delivered")
    stored = world.rules.get(world.rule.project_id, world.rule.id)
    assert stored is not None
    # The rule as it would read after an edit; a moved project or destination isn't the Owner's.
    current = replace(stored, **{field_name: authority_change(stored, field_name)})
    moved = field_name in {"project_id", "destination_project_id"}
    reason = DeliveryReason.ACCESS_UNAVAILABLE if moved else DeliveryReason.CONNECTION_CHANGED
    source = Source(ITEM)
    projects = world.projects_by_id()
    if decide == "disclosure":
        decision: Any = await decide_disclosure(
            record, current_rule=current, projects=projects, fetch_item=source.fetch_item
        )
    else:
        link = TicketLink(record.provider_instance, record.item_id, TICKET, stored.project_id)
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
        reason,
    )
    assert source.calls == []


@pytest.mark.parametrize(
    "reason",
    [
        DeliveryReason.CONNECTION_CHANGED,
        DeliveryReason.ACCESS_UNAVAILABLE,
        DeliveryReason.SOURCE_ITEM_UNAVAILABLE,
    ],
)
def test_invalidation_reasons_supported_by_writer(
    request: pytest.FixtureRequest, reason: DeliveryReason
) -> None:
    beta, _, rule = request.getfixturevalue("ready")
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),))).accepted == 1
    record = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    result = beta.transition_delivery(
        rule.destination_project_id, record.dedup_key, "pending", "invalidated", reason
    )
    assert result.changed
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    assert backlog.payload["open"] == 0


async def test_pause_then_resume_discloses(request: pytest.FixtureRequest, db_uri: str) -> None:
    world = make_world(request, db_uri)
    rule, record = world.rule, world.record
    backlog = world.backlog()
    source = Source(ITEM)
    states: tuple[Literal["paused", "active"], ...] = ("paused", "active")
    for revision, state in enumerate(states, start=rule.revision + 1):
        assert world.rules.put(
            replace(rule, desired_state=state, revision=revision), expected_revision=revision - 1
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
        rule.destination_project_id, record.dedup_key, "pending", "delivered", None
    ).changed
    assert world.backlog().payload["open"] == backlog.payload["open"] - 1

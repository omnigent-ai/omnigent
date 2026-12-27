"""Guard event disclosure and ticket-link posts against changed authority, audience and access."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from typing import Any, Literal

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import SqlProject, SqlProjectShare
from omnigent.entities import Project
from omnigent.factory.beta.acceptance import DeliveryReason, PendingDelivery
from omnigent.factory.beta.connection_rules import (
    ConnectionDestination,
    ConnectionRule,
    ConnectionRuleStore,
)
from omnigent.factory.beta.disclosure import (
    DisclosureDecision,
    ItemFetch,
    TicketLink,
    decide_disclosure,
    decide_ticket_link_post,
)
from omnigent.factory.beta.source_access import Granted, NotVisible, Revoked, SourceGrant, Unknown
from omnigent.factory.connectors.types import Item, PageResult
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_COMMENT, LEVEL_MANAGE, LEVEL_READ, level_satisfies
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.server.test_factory_accept_page import (
    RESTRICTED,
    connections,  # noqa: F401
    occurrence,
    ready,  # noqa: F401
    receipts,
)
from tests.server.test_factory_connection_rule_ownership import _task

OTHER = "admin@example.test"
READER = "reader@example.test"
NEWCOMER = "newcomer@example.test"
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
Kind = Literal["lead", "factory_ticket"]
KINDS = pytest.mark.parametrize("kind", ["lead", "factory_ticket"])


@dataclass
class World:
    """A rule from a source project to a destination, both owned by its principal."""

    beta: Any
    rules: ConnectionRuleStore
    rule: ConnectionRule
    record: PendingDelivery
    projects: SqlAlchemyProjectStore
    shares: SqlProjectShareProvider
    tasks: Any

    @property
    def principal(self) -> str:
        return self.rule.account_ref.principal_user_id

    def project(self, project_id: str) -> Project:
        return self.projects.get_for_access([project_id])[project_id]

    def projects_by_id(self) -> dict[str, Project]:
        return self.projects.get_for_access(
            [self.rule.project_id, self.rule.destination_project_id]
        )

    def readers(self) -> frozenset[str]:
        """Everyone with read access or higher on the destination: its owner and grantees."""
        project = self.project(self.rule.destination_project_id)
        grants = self.shares.grants(project, after=None, limit=100).items
        assert project.user_id is not None
        readers = {grant.user_id for grant in grants if level_satisfies(grant.level, LEVEL_READ)}
        return frozenset({*readers, project.user_id})

    def stored_record(self) -> PendingDelivery:
        return PendingDelivery.from_payload(receipts(self.beta, self.rule)[0].payload)

    def backlog(self) -> Any:
        return self.beta.get_doc(self.rule.destination_project_id, "delivery_backlog", "backlog")


def make_world(request: pytest.FixtureRequest, db_uri: str, kind: Kind, **changes: Any) -> World:
    beta, rules, original = request.getfixturevalue("ready")
    projects = SqlAlchemyProjectStore(db_uri)
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    shares = SqlProjectShareProvider(db_uri)
    principal = original.account_ref.principal_user_id
    source, destination = uuid.uuid4().hex, uuid.uuid4().hex
    for project_id in (source, destination):
        projects.create(project_id, project_id, principal)
        settings.update(project_id, actor_user_id=principal, changes={"enabled": True})
    project = projects.get(destination, user_id=principal)
    assert project is not None
    shares.grant(project, READER, LEVEL_READ, actor=principal)
    stage = "stage" if kind == "factory_ticket" else None
    rule = replace(
        original,
        project_id=source,
        destination_project_id=destination,
        destination=ConnectionDestination(kind, stage),
        **changes,
    )
    assert rules.put(rule, expected_revision=None)
    page = PageResult((occurrence(RESTRICTED),))
    assert beta.accept_page(rule, rule.manager_task_id, page).accepted == 1
    record = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    tasks = request.getfixturevalue("connections")[3]
    return World(beta, rules, rule, record, projects, shares, tasks)


def change_state(world: World, state: str) -> PendingDelivery:
    if state != world.record.state:
        reason = None if state == "delivered" else DeliveryReason.ACCESS_UNAVAILABLE
        assert world.beta.transition_delivery(
            world.rule.destination_project_id, world.record.dedup_key, "pending", state, reason
        ).changed
    return world.stored_record()


def make_change(
    world: World, record: PendingDelivery, change: str, kind: Kind
) -> tuple[PendingDelivery, ConnectionRule | None]:
    """Make *change* after acceptance; the record and rule as they are now."""
    beta, rule, principal = world.beta, world.rule, world.principal
    destination = rule.destination_project_id
    if change in {"provider_mismatch", "instance_mismatch", "missing_digest"}:
        if change == "provider_mismatch":
            record = replace(record, provider="linear")
        elif change == "instance_mismatch":
            record = replace(record, provider_instance="other")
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
    if change in {"reader_added", "reader_approved", "reader_removed"}:
        project = world.project(destination)
        if change == "reader_removed":
            world.shares.revoke(project, READER, actor=principal)
        else:
            world.shares.grant(project, NEWCOMER, LEVEL_READ, actor=principal)
    edits: dict[str, Any] = {
        "destination": {"destination_project_id": rule.project_id},
        "principal": {"account_ref": replace(rule.account_ref, principal_user_id=OTHER)},
        "scope_edit": {"source_scope": {"project": "OTHER"}, "scope_key": "other"},
        "stage_edit": {"destination": replace(rule.destination, stage_id="new-stage")},
        "events_edit": {"events": ["created"]},
        "filters_edit": {"filters": {"status": "open"}},
        "kind_edit": {
            "destination": replace(
                rule.destination, kind="lead" if kind == "factory_ticket" else "factory_ticket"
            )
        },
        "paused": {"desired_state": "paused"},
        "link_off": {"post_ticket_link": False},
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
    return record, current


class Source:
    """The provider boundary: answers every read with one outcome and records each ask."""

    def __init__(self, item: ItemFetch, permission: SourceGrant = Granted()) -> None:
        self.item, self.permission = item, permission
        self.fetched: list[dict[str, Any]] = []
        self.checked: list[dict[str, Any]] = []

    async def fetch_item(self, *, item_id: str, **ask: Any) -> ItemFetch:
        self.fetched.append({"item_id": item_id, **ask})
        # The real read refuses a scope key that doesn't match the rule's source.
        return Unknown("binding_mismatch") if ask["scope_key"] == "mismatch" else self.item

    async def post_permission(self, **ask: Any) -> SourceGrant:
        self.checked.append(ask)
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
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements
    )
    assert world.stored_record() == record
    assert world.backlog() == backlog


def assert_restricted_hidden(decision: Any) -> None:
    text = repr(decision) + str(decision)
    assert RESTRICTED not in text
    assert not any(user in text for user in (READER, NEWCOMER, OTHER, "owner@example.test"))


FETCHED = {
    "none",
    "held",
    "scope_key",
    "revision",
    "repair",
    "reader_removed",
    "reader_approved",
}


@KINDS
@pytest.mark.parametrize(
    "change,outcome,action,reason",
    [
        ("none", Unknown("factory_disabled"), "hold", DeliveryReason.ACCESS_UNAVAILABLE),
        ("none", Unknown("credential_expired"), "hold", DeliveryReason.ACCESS_UNAVAILABLE),
        ("none", Unknown("provider_error"), "hold", DeliveryReason.ACCESS_UNAVAILABLE),
        # A 401, or a 401 or 403 on the source.
        ("none", Revoked("provider_denied"), "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("none", Revoked("scope_not_found"), "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("none", Revoked("account_mismatch"), "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        # The item alone is hidden or gone while its source is readable.
        ("none", NotVisible(), "invalidate", DeliveryReason.SOURCE_ITEM_UNAVAILABLE),
        ("none", ITEM, "disclose", None),
        ("held", Unknown("provider_error"), "hold", DeliveryReason.ACCESS_UNAVAILABLE),
        ("held", Revoked("provider_denied"), "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("held", NotVisible(), "invalidate", DeliveryReason.SOURCE_ITEM_UNAVAILABLE),
        ("held", ITEM, "disclose", None),
        ("delivered", BLANK, "skip", None),
        ("invalidated", BLANK, "skip", None),
        ("missing", BLANK, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        ("paused", BLANK, "defer", None),
        ("principal", BLANK, "invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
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
        ("reader_added", ITEM, "hold", DeliveryReason.AUDIENCE_CHANGED),
        ("no_reader_evidence", ITEM, "hold", DeliveryReason.AUDIENCE_CHANGED),
        ("reader_approved", ITEM, "disclose", None),
        ("reader_removed", ITEM, "disclose", None),
        ("revision", Unknown("provider_error"), "hold", DeliveryReason.ACCESS_UNAVAILABLE),
        ("repair", ITEM, "disclose", None),
        ("scope_key", ITEM, "hold", DeliveryReason.ACCESS_UNAVAILABLE),
    ],
)
async def test_current_authority_before_disclosure(
    request: pytest.FixtureRequest,
    db_uri: str,
    kind: Kind,
    change: str,
    outcome: ItemFetch,
    action: str,
    reason: DeliveryReason | None,
) -> None:
    scope = {"scope_key": "mismatch"} if change == "scope_key" else {}
    world = make_world(request, db_uri, kind, **scope)
    readers_at_accept = world.readers()
    record = change_state(world, change if change in STATES else "pending")
    record, current = make_change(world, record, change, kind)
    projects, readers, backlog = (
        world.projects_by_id(),
        world.readers(),
        world.backlog(),
    )
    source = Source(outcome)
    with recorded_statements(engines=[world.beta._engine, world.projects._engine]) as statements:
        decision = await decide_disclosure(
            record,
            current_rule=current,
            projects=projects,
            fetch_item=source.fetch_item,
            readers_at_accept=None if change == "no_reader_evidence" else readers_at_accept,
            approved_audience=frozenset({NEWCOMER} if change == "reader_approved" else ()),
            current_readers=readers,
        )
    assert (decision.action, decision.reason) == (action, reason)
    assert_restricted_hidden(decision)
    assert_read_only(world, record, backlog, statements)
    rule = world.rule
    expected = {"item_id": record.item_id, **source_ask(current or rule)}
    assert source.fetched == ([expected] if change in FETCHED else [])
    assert decision.item is (outcome if action == "disclose" else None)
    assert RESTRICTED not in repr(outcome)


@KINDS
@pytest.mark.parametrize(
    "change,item,permission,action,reason",
    [
        ("none", ITEM, Granted(), "post", None),
        ("link_off", ITEM, Granted(), "cancel", "post_ticket_link_off"),
        ("missing", ITEM, Granted(), "cancel", "post_ticket_link_off"),
        ("pending", ITEM, Granted(), "wait", "not_delivered"),
        ("held", ITEM, Granted(), "wait", "not_delivered"),
        ("invalidated", ITEM, Granted(), "cancel", "delivery_invalidated"),
        ("paused", ITEM, Granted(), "wait", "rule_paused"),
        ("events_edit", ITEM, Granted(), "cancel", DeliveryReason.CONNECTION_CHANGED),
        ("repair_other_account", ITEM, Granted(), "cancel", DeliveryReason.CONNECTION_CHANGED),
        ("source_manager", ITEM, Granted(), "cancel", DeliveryReason.ACCESS_UNAVAILABLE),
        ("source_commenter", ITEM, Granted(), "cancel", DeliveryReason.ACCESS_UNAVAILABLE),
        (
            "destination_owner_changed",
            ITEM,
            Granted(),
            "cancel",
            DeliveryReason.ACCESS_UNAVAILABLE,
        ),
        ("unlinked", ITEM, Granted(), "wait", "ticket_not_linked"),
        ("ticket_gone", ITEM, Granted(), "cancel", "ticket_unavailable"),
        ("ticket_moved", ITEM, Granted(), "cancel", "ticket_unavailable"),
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
        ("none", ITEM, Revoked("provider_denied"), "cancel", "post_permission_revoked"),
        ("none", ITEM, Unknown("factory_disabled"), "wait", "factory_disabled"),
        ("none", ITEM, Unknown("rate_limited"), "block", "post_permission_unknown"),
        ("reader_added", ITEM, Granted(), "block", DeliveryReason.AUDIENCE_CHANGED),
        ("no_reader_evidence", ITEM, Granted(), "block", DeliveryReason.AUDIENCE_CHANGED),
        ("reader_approved", ITEM, Granted(), "post", None),
    ],
)
async def test_ticket_link_post_rechecks_every_attempt(
    request: pytest.FixtureRequest,
    db_uri: str,
    kind: Kind,
    change: str,
    item: ItemFetch,
    permission: SourceGrant,
    action: str,
    reason: Any,
) -> None:
    world = make_world(request, db_uri, kind, post_ticket_link=True)
    readers_at_accept = world.readers()
    record = change_state(world, change if change in STATES else "delivered")
    record, current = make_change(world, record, change, kind)
    destination = world.rule.destination_project_id
    ticket_project = {"ticket_gone": None, "ticket_moved": world.rule.project_id}
    link = (
        None
        if change == "unlinked"
        else TicketLink(
            record.provider_instance, record.item_id, ticket_project.get(change, destination)
        )
    )
    projects, readers, backlog = (
        world.projects_by_id(),
        world.readers(),
        world.backlog(),
    )
    source = Source(item, permission)
    with recorded_statements(engines=[world.beta._engine, world.projects._engine]) as statements:
        decision = await decide_ticket_link_post(
            record,
            current_rule=current,
            ticket_link=link,
            projects=projects,
            fetch_item=source.fetch_item,
            post_permission=source.post_permission,
            readers_at_accept=None if change == "no_reader_evidence" else readers_at_accept,
            approved_audience=frozenset({NEWCOMER} if change == "reader_approved" else ()),
            current_readers=readers,
        )
    assert (decision.action, decision.reason) == (action, reason)
    assert_restricted_hidden(decision)
    assert RESTRICTED not in repr(link)
    assert_read_only(world, record, backlog, statements)
    ask = source_ask(current or world.rule)
    reached_item = change in {"none", "reader_added", "no_reader_evidence", "reader_approved"}
    assert source.fetched == ([{"item_id": record.item_id, **ask}] if reached_item else [])
    assert source.checked == ([ask] if reached_item and isinstance(item, Item) else [])


@pytest.mark.parametrize(
    "decision",
    [
        DisclosureDecision("hold", DeliveryReason.ACCESS_UNAVAILABLE),
        DisclosureDecision("hold", DeliveryReason.AUDIENCE_CHANGED),
        DisclosureDecision("invalidate", DeliveryReason.CONNECTION_CHANGED),
        DisclosureDecision("invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        DisclosureDecision("invalidate", DeliveryReason.ACCESS_UNAVAILABLE),
        DisclosureDecision("invalidate", DeliveryReason.SOURCE_ITEM_UNAVAILABLE),
    ],
)
def test_decision_reasons_supported_by_writer(
    request: pytest.FixtureRequest,
    decision: DisclosureDecision,
) -> None:
    beta, _, rule = request.getfixturevalue("ready")
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),))).accepted == 1
    record = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    target = "held" if decision.action == "hold" else "invalidated"
    result = beta.transition_delivery(
        rule.destination_project_id,
        record.dedup_key,
        "pending",
        target,
        decision.reason,
    )
    assert result.changed
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    assert backlog.payload["open"] == int(target == "held")


def test_audience_change_cannot_invalidate(request: pytest.FixtureRequest) -> None:
    beta, _, rule = request.getfixturevalue("ready")
    assert beta.accept_page(rule, rule.manager_task_id, PageResult((occurrence(),))).accepted == 1
    record = PendingDelivery.from_payload(receipts(beta, rule)[0].payload)
    backlog = beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog")
    with recorded_statements(engines=[beta._engine]) as statements:
        result = beta.transition_delivery(
            rule.destination_project_id,
            record.dedup_key,
            "pending",
            "invalidated",
            DeliveryReason.AUDIENCE_CHANGED,
        )
    assert result.invalid_transition and not result.changed
    assert not statements
    assert PendingDelivery.from_payload(receipts(beta, rule)[0].payload) == record
    assert beta.get_doc(rule.destination_project_id, "delivery_backlog", "backlog") == backlog


async def test_pause_then_resume_discloses(request: pytest.FixtureRequest, db_uri: str) -> None:
    world = make_world(request, db_uri, "lead")
    rule, record = world.rule, world.record
    readers, backlog = world.readers(), world.backlog()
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
                readers_at_accept=readers,
                approved_audience=frozenset(),
                current_readers=readers,
            )
        assert decision.action == ("defer" if state == "paused" else "disclose")
        assert decision.reason is None
        assert [ask["item_id"] for ask in source.fetched] == (
            [] if state == "paused" else [record.item_id]
        )
        assert_restricted_hidden(decision)
        assert_read_only(world, record, backlog, statements)
    assert world.beta.transition_delivery(
        rule.destination_project_id, record.dedup_key, "pending", "delivered", None
    ).changed
    assert world.backlog().payload["open"] == backlog.payload["open"] - 1

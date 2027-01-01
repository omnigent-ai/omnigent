"""Guard the read-only connection rule views, their misses, paging and batched health."""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import LargeBinary, insert, literal, select, type_coerce, update

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import SqlScheduledTask, current_workspace_id
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta.connection_rule_reads import batch_session_permissions, rule_view
from omnigent.factory.beta.connection_rules import RULE_CAP, ConnectionRule, ConnectionRuleStore
from omnigent.factory.beta.kinds import CONNECTION_RULE_MAX_BYTES, DOC_KINDS
from omnigent.factory.beta.reply_settings import REPLY_SETTINGS_MAX_BYTES
from omnigent.factory.beta.slack_manager import watcher_configuration
from omnigent.factory.beta.store import (
    BetaRevisionConflictError,
    BetaStoreError,
    SqlAlchemyBetaFactoryStore,
)
from omnigent.factory.beta.watcher_health import (
    WatcherHealth,
    watcher_session_label_keys,
    watcher_session_usable,
)
from omnigent.factory.managed_tasks import WatcherTarget
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
)
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes.scheduled_task_permissions import scheduled_tasks_with_grants
from omnigent.server.scheduled.fire import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    check_continued_session,
)
from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.factory._beta_helpers import FakeClock
from tests.server.test_factory_beta import beta_app
from tests.server.test_factory_connection_rule_ownership import _rule, _task
from tests.server.test_factory_connection_rule_ownership import connections as connections
from tests.server.test_factory_watcher_health import watcher_prompt

OWNER = "owner@example.test"
MANAGER = "manager@example.test"
EDITOR = "editor@example.test"
VIEWER = "viewer@example.test"
OUTSIDER = "outsider@example.test"
PROVIDERS = ("jira", "linear", "github", "pagerduty")
READER_KEYS = {
    "object",
    "id",
    "project_id",
    "provider",
    "source_label",
    "events",
    "destination",
    "desired_state",
    "post_ticket_link",
    "health",
    "can_manage",
    "allow_lead_reply",
    "ask_ticket_link",
    "post_as_bot",
    "post_as_bot_available",
}
OWNER_KEYS = READER_KEYS | {
    "provider_instance",
    "source_scope",
    "filters",
    "destination_project_id",
    "revision",
    "account_user_id",
}
REPAIR = {"state": "needs_repair", "action": "repair_watcher", "reason": None}
# Each chunk of sessions after the first reads its rows, labels and metadata again.
LABEL_CHUNK_STATEMENTS = 3
# Statements one rule's page or read runs, for its owner and for a reader.
RULE_READ_STATEMENTS = {OWNER: 13, VIEWER: 15}


class UnsupportedPermissionStore(SqlAlchemyPermissionStore):
    @property
    def supports_scheduled_task_grants(self) -> bool:
        return False


class FallbackPermissionStore(SqlAlchemyPermissionStore):
    def scheduled_task_ids_with_grants(
        self, scheduled_task_ids: Collection[str]
    ) -> frozenset[str]:
        return PermissionStore.scheduled_task_ids_with_grants(self, scheduled_task_ids)


def test_batched_task_grant_observations(connections: Any, db_uri: str) -> None:
    _, _, _, tasks, permissions = connections
    shared, private, revoked = [_task(tasks) for _ in range(3)]
    permissions.ensure_user(VIEWER)
    permissions.grant_for_scheduled_task(VIEWER, shared.id, LEVEL_READ)
    permissions.grant_for_scheduled_task(VIEWER, revoked.id, LEVEL_READ)
    permissions.revoke_for_scheduled_task(VIEWER, revoked.id)
    ids = [shared.id, private.id, revoked.id, shared.id, uuid4().hex]
    with recorded_statements(db_uri) as statements:
        assert scheduled_tasks_with_grants(permissions, ids) == frozenset({shared.id})
    reads = [sql for sql in statements if not sql.lstrip().upper().startswith("PRAGMA")]
    assert len(reads) == 1
    assert not any(is_write_statement(sql) for sql in statements)
    with recorded_statements(db_uri) as empty_statements:
        assert scheduled_tasks_with_grants(permissions, []) == frozenset()
        assert scheduled_tasks_with_grants(None, ids) == frozenset()
        assert scheduled_tasks_with_grants(UnsupportedPermissionStore(db_uri), ids) == frozenset()
    assert empty_statements == []
    assert scheduled_tasks_with_grants(FallbackPermissionStore(db_uri), ids) == frozenset(
        {shared.id}
    )


@pytest_asyncio.fixture
async def rule_server(runtime_init: None, db_uri: str, tmp_path: Path) -> Any:
    app = beta_app(db_uri, tmp_path, "factory", people=True)
    factory = app.state.factory
    app.state.host_store = HostStore(db_uri)
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    permissions = app.state.permission_store
    for user in (OWNER, MANAGER, EDITOR, VIEWER, OUTSIDER):
        permissions.ensure_user(user)
    agent_id = uuid4().hex
    project = SqlAlchemyProjectStore(db_uri).create(
        uuid4().hex, "Connections", OWNER, config={"agent_id": agent_id}
    )
    factory.settings.update(project.id, actor_user_id=OWNER, changes={"enabled": True})
    factory.start_beta_hooks()
    clock = FakeClock()
    factory._stores["beta"] = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _: True, clock=clock)
    app.state.rule_read_clock = clock
    for user, level in ((MANAGER, LEVEL_MANAGE), (EDITOR, LEVEL_EDIT), (VIEWER, LEVEL_READ)):
        factory.grant_project(project, user, level, actor=OWNER)
    factory.slack_manager_tasks = lambda: tasks
    factory.slack_manager_permissions = permissions
    factory.slack_manager_session_problem = lambda task, source: check_continued_session(
        task, source, permission_store=permissions, host_store=None, agents_by_id={}
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://example.test"
    )
    try:
        yield app, client, project, tasks, permissions, agent_id
    finally:
        await client.aclose()
        factory.close()


def _watcher(rule: ConnectionRule) -> dict[str, Any]:
    """*rule*'s canonical watcher, or for a provider this server can't run, a continuation
    whose header names the rule."""
    target = WatcherTarget(rule.project_id, rule.id, "connection_rule", rule.provider)
    built = watcher_configuration(target, {**rule.extra, **asdict(rule)})
    if built is None:
        return {"prompt": watcher_prompt(rule), "session_mode": "continue"}
    # Every test task is already an automation.
    return {name: value for name, value in built[1].items() if name != "kind"}


def _seed(server: Any, provider: str = "github", *, state: str = "missing") -> ConnectionRule:
    """Store a rule and, for live states, a private watcher continuing its own session."""
    app, _, project, tasks, permissions, agent_id = server
    task = _task(tasks, owner=OWNER)
    rule = _rule(project.id, task, provider, "current")
    if state == "missing":
        rule = replace(rule, manager_task_id=None)
    elif state == "deleted":
        tasks.delete(task.id)
    else:
        desired = "paused" if state == "paused" else "active"
        rule = replace(rule, desired_state=desired)
        conv = app.state.factory.conversation_store.create_conversation(
            agent_id=agent_id,
            host_id=uuid4().hex,
            workspace="/example",
            labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id},
        )
        tasks.update(
            task.id, **_watcher(rule), agent_id=agent_id, session_id=conv.id, state=desired
        )
        if state == "edited":
            tasks.update(task.id, rrule="FREQ=DAILY")
        permissions.grant(OWNER, conv.id, LEVEL_OWNER)
        if state == "shared":
            permissions.grant(VIEWER, conv.id, LEVEL_READ)
    app.state.rule_read_clock.now += 1
    assert ConnectionRuleStore(app.state.factory.beta).put(rule)
    return rule


def _nested(depth: int) -> dict[str, Any]:
    """An object nested *depth* levels deep."""
    value: dict[str, Any] = {}
    for _ in range(depth):
        value = {"n": value}
    return value


def _url(project: Any, rule: Any = None) -> str:
    base = f"/v1/projects/{project.id}/connections/rules"
    return base if rule is None else f"{base}/{rule.id}"


async def _get(server: Any, url: str, user: str) -> Any:
    return await server[1].get(url, headers={"X-Forwarded-Email": user})


def _assert_view(item: dict[str, Any], *, owner: bool) -> None:
    assert set(item) == (OWNER_KEYS if owner else READER_KEYS)
    assert item["object"] == "project.connection_rule"
    for key in ("id", "project_id", "provider", "source_label", "desired_state"):
        assert isinstance(item[key], str)
    assert isinstance(item["events"], list)
    assert all(isinstance(event, str) for event in item["events"])
    assert item["can_manage"] is owner
    assert item["post_ticket_link"] is False
    # No rule provider has a bot sender.
    assert item["post_as_bot"] is item["post_as_bot_available"] is False
    assert item["destination"] == (
        {"kind": "lead", "stage_id": None} if owner else {"kind": "lead"}
    )
    assert set(item["health"]) == ({"state", "action", "reason"} if owner else {"state"})
    if owner:
        for key in ("provider_instance", "account_user_id"):
            assert isinstance(item[key], str)
        for key in ("source_scope", "filters"):
            assert isinstance(item[key], dict)
        assert type(item["revision"]) is int
        assert item["destination_project_id"] == item["project_id"]
    else:
        # A reader never sees who connected the account.
        assert OWNER not in json.dumps(item)


@pytest.mark.parametrize("user", [OWNER, MANAGER, EDITOR, VIEWER])
async def test_each_role_gets_its_exact_view(rule_server: Any, user: str) -> None:
    rules = [_seed(rule_server, provider) for provider in PROVIDERS]
    project = rule_server[2]
    # Removed settings never reach the deprecated keys or turn Ask on, which needs Allow;
    # a non-boolean Allow reads as off and leaves its rule readable.
    beta = rule_server[0].state.factory.beta
    saved = [
        {
            "post_ticket_link": True,
            "destination": {"kind": "factory_ticket", "stage_id": "stage"},
            "destination_project_id": uuid4().hex,
        },
        {"allow_lead_reply": "true", "ask_ticket_link": True},
        {"ask_ticket_link": True},
    ]
    for rule, settings in zip(rules, saved, strict=False):
        stored = beta.get_doc_after_gate(project.id, "connection_rule", rule.id).payload
        assert beta.put_doc(project.id, "connection_rule", rule.id, {**stored, **settings})
    response = await _get(rule_server, _url(project), user)
    assert response.status_code == 200, response.text
    page = response.json()
    assert set(page) == {"object", "data", "next_cursor", "live_providers"}
    # The web offers new rules only for the providers this server starts.
    assert page["live_providers"] == ["github"]
    assert page["object"] == "list" and page["next_cursor"] is None
    assert [item["id"] for item in page["data"]] == sorted(rule.id for rule in rules)
    for item in page["data"]:
        # Only the project's owner gets the full view, though a Manager has the same level.
        _assert_view(item, owner=user == OWNER)
        assert (item["allow_lead_reply"], item["ask_ticket_link"]) == (
            item["id"] != rules[1].id,
            item["id"] == rules[2].id,
        )
        individual = await _get(rule_server, _url(project) + "/" + item["id"], user)
        assert individual.status_code == 200
        assert individual.json() == item
    for query in ("?limit=0", "?limit=51", "?provider=slack", "?after=" + "a" * 65):
        assert (await _get(rule_server, _url(project) + query, user)).status_code == 422


async def test_non_member_gets_404(rule_server: Any, db_uri: str) -> None:
    rule = _seed(rule_server, state="usable")
    project = rule_server[2]
    with recorded_statements(db_uri) as statements:
        for url in (_url(project), _url(project, rule)):
            response = await _get(rule_server, url, OUTSIDER)
            assert response.status_code == 404
            assert response.json() == {
                "error": {"code": "not_found", "message": "Project not found"}
            }
    assert not any(is_write_statement(sql) for sql in statements)


async def test_only_the_owner_saves_reply_settings(rule_server: Any, db_uri: str) -> None:
    app, client, project = rule_server[:3]
    rule = _seed(rule_server, state="usable")
    url = _url(project, rule) + "/reply-settings"
    tasks = _snapshot(db_uri)[1]

    async def put(body: Any, user: str = OWNER) -> Any:
        content = body if isinstance(body, bytes) else json.dumps(body)
        headers = {"X-Forwarded-Email": user, "Content-Type": "application/json"}
        return await client.put(url, content=content, headers=headers)

    off = {"allow_lead_reply": False, "ask_ticket_link": True}
    # The owner gate answers before the body is read, and the body is capped.
    padded = json.dumps(off).encode() + b" " * REPLY_SETTINGS_MAX_BYTES
    for body, user, status in (
        (b"{", MANAGER, 404),
        (b"{", OWNER, 422),
        (b"\xff", OWNER, 422),
        (padded, OWNER, 413),
    ):
        assert (await put(body, user)).status_code == status, (body[:8], user)
    for refused in (
        {"allow_lead_reply": True},
        {**off, "ask_ticket_link": "true"},
        {**off, "post_as_bot": False},
        {**off, "post_ticket_link": False},
    ):
        assert (await put(refused)).status_code == 422, refused
    saved = (await put(off)).json()
    assert (saved["allow_lead_reply"], saved["ask_ticket_link"]) == (False, False)
    assert saved["revision"] == rule.revision + 1
    assert (await _get(rule_server, _url(project, rule), OWNER)).json() == saved
    stored = app.state.factory.beta.get_doc(project.id, "connection_rule", rule.id).payload
    assert stored["allow_lead_reply"] is stored["ask_ticket_link"] is False
    assert (await put({**off, "allow_lead_reply": True})).json()["ask_ticket_link"] is True
    # Saving never touches the watcher, and one conflict reads the rule again before a 409.
    assert _snapshot(db_uri)[1] == tasks
    conflict = BetaRevisionConflictError("The connection rule changed; read it again")
    with patch.object(
        ConnectionRuleStore, "put_reply_settings", side_effect=conflict
    ) as conflicted:
        assert (await put(off)).status_code == 409
    assert conflicted.call_count == 2


def _snapshot(db_uri: str) -> Any:
    """Every rule document and task row, with payloads as stored bytes."""
    with get_or_create_engine(db_uri).connect() as connection:
        return tuple(
            tuple(
                connection.execute(
                    select(
                        *(
                            type_coerce(column, LargeBinary)
                            if column.name == "payload"
                            else column
                            for column in table.columns
                        )
                    ).order_by(*table.primary_key)
                ).all()
            )
            for table in (SqlBetaFactoryDoc.__table__, SqlScheduledTask.__table__)
        )


def _damage(db_uri: str, project_id: str, rule_id: str) -> None:
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            update(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.workspace_id == current_workspace_id(),
                SqlBetaFactoryDoc.project_id == project_id,
                SqlBetaFactoryDoc.kind == DOC_KINDS["connection_rule"].code,
                SqlBetaFactoryDoc.doc_key == rule_id.encode(),
            )
            .values(payload=literal(b"damaged", type_=LargeBinary))
        )


@pytest.mark.parametrize(
    "case",
    [
        "removed",
        "other-project",
        "unknown",
        "malformed-id",
        "undecryptable",
        "unparseable",
        "null-events",
        "factory-off",
        "opted-out",
    ],
)
async def test_rule_misses_are_exact_and_read_only(
    rule_server: Any, db_uri: str, case: str
) -> None:
    app, _, project, _, _, _ = rule_server
    rule = _seed(rule_server, state="usable")
    url = _url(project, rule)
    beta = app.state.factory.beta
    if case == "removed":
        beta.delete_doc(project.id, "connection_rule", rule.id)
    elif case == "other-project":
        other = SqlAlchemyProjectStore(db_uri).create(uuid4().hex, "Other", OWNER)
        app.state.factory.settings.update(other.id, actor_user_id=OWNER, changes={"enabled": True})
        app.state.factory.grant_project(other, VIEWER, LEVEL_READ, actor=OWNER)
        url = _url(other, rule)
    elif case == "unknown":
        url = _url(project) + "/" + uuid4().hex
    elif case == "malformed-id":
        url = _url(project) + "/not-a-rule-id"
    elif case == "undecryptable":
        _damage(db_uri, project.id, rule.id)
    elif case == "unparseable":
        document = beta.get_doc_after_gate(project.id, "connection_rule", rule.id)
        assert beta.put_doc(
            project.id, "connection_rule", rule.id, {**document.payload, "account_ref": None}
        )
    elif case == "null-events":
        document = beta.get_doc_after_gate(project.id, "connection_rule", rule.id)
        assert beta.put_doc(
            project.id, "connection_rule", rule.id, {**document.payload, "events": None}
        )
    elif case == "factory-off":
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
    elif case == "opted-out":
        app.state.factory.settings.update(
            project.id, actor_user_id=OWNER, changes={"enabled": False}
        )
    before = _snapshot(db_uri)
    project_miss = case in {"factory-off", "opted-out"}
    with recorded_statements(db_uri) as statements:
        for user in (OWNER, VIEWER):
            response = await _get(rule_server, url, user)
            assert response.status_code == 404, response.text
            assert response.json() == {
                "error": {
                    "code": "not_found",
                    "message": "Project not found"
                    if project_miss
                    else "Connection rule not found",
                }
            }
            if project_miss:
                assert (await _get(rule_server, _url(project), user)).status_code == 404
    assert not any(is_write_statement(sql) for sql in statements)
    if case == "factory-off":
        reads = [sql for sql in statements if not sql.lstrip().upper().startswith("PRAGMA")]
        assert reads == []
    assert _snapshot(db_uri) == before


def test_rule_codec_keeps_unknown_keys(connections: Any) -> None:
    _, project, beta, tasks, _ = connections
    # Unknown keys, removed fields included, load into extra and are written back as stored.
    unknown = {
        "future_field": {"kept": True},
        "post_ticket_link": True,
        "destination": {"kind": "lead"},
    }
    rule = replace(_rule(project, _task(tasks), "github", "current"), extra=unknown)
    store = ConnectionRuleStore(beta)
    assert store.put(rule)
    stored = beta.get_doc_after_gate(project, "connection_rule", rule.id).payload
    assert {key: stored[key] for key in unknown} == unknown
    read = store.get(project, rule.id)
    assert read is not None and read == rule and read.extra == unknown
    # A new rule, so only the size limit refuses it.
    oversized = replace(rule, id=uuid4().hex, filters={"padding": "x" * CONNECTION_RULE_MAX_BYTES})
    with pytest.raises(BetaStoreError, match="at most"):
        store.put(oversized)
    with pytest.raises(ValueError, match="unexpected type"):
        store.put(replace(rule, id=uuid4().hex, filters=_nested(300)))
    assert store.get(project, rule.id) == rule


def test_rule_put_drops_a_field_named_extra(connections: Any) -> None:
    _, project, beta, tasks, _ = connections
    rule = _rule(project, _task(tasks), "github", "current")
    unknown = {"future": 1, "extra": "dropped"}
    rule = replace(rule, extra=unknown, account_ref=replace(rule.account_ref, extra=unknown))
    assert ConnectionRuleStore(beta).put(rule)
    stored = beta.get_doc_after_gate(project, "connection_rule", rule.id).payload
    assert stored["future"] == stored["account_ref"]["future"] == 1
    assert "extra" not in stored and "extra" not in stored["account_ref"]


async def _walk(server: Any, user: str, *, provider: str | None, limit: int) -> list[str]:
    project = server[2]
    seen: list[str] = []
    cursor = None
    while True:
        query = f"?limit={limit}" + (f"&provider={provider}" if provider else "")
        page = (
            await _get(
                server, _url(project) + query + (f"&after={cursor}" if cursor else ""), user
            )
        ).json()
        assert all(provider is None or item["provider"] == provider for item in page["data"])
        cursor = page["next_cursor"]
        # A short page is always the last page.
        assert cursor is None or len(page["data"]) == limit
        seen.extend(item["id"] for item in page["data"])
        if cursor is None:
            return seen


async def test_provider_filter_pages_mixed_rules(rule_server: Any) -> None:
    """Filtering happens before paging, so one provider's page reads past the others."""
    seeded = [_seed(rule_server, PROVIDERS[index % 3]) for index in range(9)]
    for provider in (*PROVIDERS, None):
        expected = sorted(
            rule.id for rule in seeded if provider is None or rule.provider == provider
        )
        for limit in (1, 2):
            assert await _walk(rule_server, VIEWER, provider=provider, limit=limit) == expected


async def test_rules_past_the_cap_fail_the_list(rule_server: Any, db_uri: str) -> None:
    """Rows beyond the cap mean the cap broke, so the list fails rather than truncate."""
    app, _, project, _, _, _ = rule_server
    rule = _seed(rule_server)
    stored = app.state.factory.beta.get_doc_after_gate(project.id, "connection_rule", rule.id)
    # The store refuses a rule past the cap, so the extra rows go in directly.
    copies = [uuid4().hex for _ in range(RULE_CAP)]
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            insert(SqlBetaFactoryDoc),
            [
                {
                    "workspace_id": current_workspace_id(),
                    "project_id": project.id,
                    "kind": DOC_KINDS["connection_rule"].code,
                    "doc_key": copy.encode(),
                    "payload": {**stored.payload, "id": copy},
                    "updated_at": 1,
                }
                for copy in copies
            ],
        )
    for query in ("", "?provider=jira"):
        response = await _get(rule_server, _url(project) + query, OWNER)
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "invalid_input"
    assert (await _get(rule_server, _url(project, rule), OWNER)).status_code == 200


async def test_unreadable_rules_are_skipped(rule_server: Any, db_uri: str) -> None:
    app, _, project, _, _, _ = rule_server
    rules = [_seed(rule_server, PROVIDERS[index % 4]) for index in range(9)]
    _damage(db_uri, project.id, rules[0].id)
    beta = app.state.factory.beta
    changes = (
        {"v": 2},
        {"events": None},
        {"source_scope": None},
        {"manager_task_id": "not-a-task-id"},
        # Compresses below the stored bound but decodes past the rule limit.
        {"filters": {"padding": "x" * CONNECTION_RULE_MAX_BYTES}},
        # Small, but nested deeper than responses can encode.
        {"filters": _nested(300)},
    )
    for rule, change in zip(rules[1:7], changes, strict=True):
        document = beta.get_doc_after_gate(project.id, "connection_rule", rule.id)
        assert beta.put_doc(project.id, "connection_rule", rule.id, {**document.payload, **change})
    readable = rules[7:]
    for user in (OWNER, VIEWER):
        page = (await _get(rule_server, _url(project), user)).json()
        assert [item["id"] for item in page["data"]] == sorted(rule.id for rule in readable)
        assert page["next_cursor"] is None
        assert await _walk(rule_server, user, provider=None, limit=1) == sorted(
            rule.id for rule in readable
        )
        for skipped in rules[:7]:
            filtered = (
                await _get(rule_server, _url(project) + f"?provider={skipped.provider}", user)
            ).json()
            assert [item["id"] for item in filtered["data"]] == [
                rule.id for rule in readable if rule.provider == skipped.provider
            ]
            detail = await _get(rule_server, _url(project, skipped), user)
            assert detail.status_code == 404
            assert detail.json()["error"]["message"] == "Connection rule not found"


def test_bounded_session_grants(connections: Any, db_uri: str) -> None:
    request, _, _, _, permissions = connections
    conversations = request.app.state.factory.conversation_store
    private, shared, empty = (
        conversations.create_conversation(agent_id=uuid4().hex, workspace="/example").id
        for _ in range(3)
    )
    for user in (OWNER, MANAGER, EDITOR, VIEWER):
        permissions.ensure_user(user)
    permissions.grant(OWNER, private, LEVEL_OWNER)
    for user in (VIEWER, OWNER, EDITOR, MANAGER):
        permissions.grant(user, shared, LEVEL_READ)
    with recorded_statements(db_uri) as statements:
        grants = permissions.list_direct_for_sessions_limited(
            [private, shared, empty, private], limit=2
        )
    reads = [sql for sql in statements if not sql.lstrip().upper().startswith("PRAGMA")]
    assert len(reads) == 1
    assert [grant.user_id for grant in grants[private]] == [OWNER]
    assert [grant.user_id for grant in grants[shared]] == sorted((OWNER, MANAGER, EDITOR, VIEWER))[
        :2
    ]
    assert grants[empty] == []
    assert permissions.list_direct_for_sessions_limited([], limit=2) == {}


@pytest.mark.parametrize(
    ("provider", "state", "expected"),
    [
        ("github", "missing", {**REPAIR, "state": "lead_not_started"}),
        ("github", "deleted", {**REPAIR, "state": "lead_not_started"}),
        ("github", "shared", REPAIR),
        ("github", "edited", REPAIR),
        ("github", "paused", {"state": "paused", "action": None, "reason": None}),
        (
            "github",
            "usable",
            {"state": "lead_not_started", "action": "delivery_recovery", "reason": None},
        ),
        (
            "jira",
            "usable",
            {**REPAIR, "action": None, "reason": "This server can't run this Jira watcher."},
        ),
    ],
)
async def test_route_health_states(
    rule_server: Any, provider: str, state: str, expected: dict[str, Any]
) -> None:
    """No Lead runs here, so a usable watcher reports Lead recovery rather than healthy, and
    one whose provider this server can't run needs Repair."""
    project = rule_server[2]
    rule = _seed(rule_server, provider, state=state)
    for user in (OWNER, MANAGER, VIEWER):
        for url in (_url(project), _url(project, rule)):
            response = await _get(rule_server, url, user)
            assert response.status_code == 200, response.text
            item = response.json()["data"][0] if url == _url(project) else response.json()
            assert item["desired_state"] == ("paused" if state == "paused" else "active")
            assert item["health"] == (expected if user == OWNER else {"state": expected["state"]})


async def test_health_reads_only_continuation_labels(
    rule_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unrelated session labels stay unread, while a label the checks use still applies."""
    app, _, project, tasks, _, _ = rule_server
    conversations = app.state.factory.conversation_store
    rule = _seed(rule_server, state="usable")
    task = tasks.get(rule.manager_task_id)
    conversations.set_labels(
        task.session_id, {f"example.unrelated.{index}": "1" for index in range(50)}
    )
    loaded: list[Any] = []
    read = conversations.get_conversations

    def recording(ids: list[str], **options: Any) -> Any:
        found = read(ids, **options)
        loaded.extend(found.values())
        return found

    monkeypatch.setattr(conversations, "get_conversations", recording)
    item = (await _get(rule_server, _url(project, rule), OWNER)).json()
    assert item["health"]["state"] == "lead_not_started"
    [session] = loaded
    assert session.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY) == task.id
    assert not any(key.startswith("example.unrelated.") for key in session.labels)
    tasks.update(task.id, permission_mode="default")
    conversations.set_labels(task.session_id, {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"})
    item = (await _get(rule_server, _url(project, rule), OWNER)).json()
    assert item["health"]["state"] == "needs_repair"


@pytest.mark.parametrize("owner_team", [None, "team-a"], ids=["personal", "team"])
@pytest.mark.parametrize("user", [OWNER, VIEWER])
async def test_sql_store_statement_budget(
    rule_server: Any, db_uri: str, user: str, owner_team: str | None
) -> None:
    first = _seed(rule_server, state="shared")
    project = rule_server[2]
    counts = {}
    for size in (1, 50):
        if size == 50:
            for _ in range(49):
                _seed(rule_server, state="usable")
        # Store the watchers under the team, or under none.
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(update(SqlScheduledTask).values(owner_team=owner_team))
        for kind, url in (("list", _url(project)), ("item", _url(project, first))):
            with recorded_statements(db_uri) as statements:
                response = await _get(rule_server, url, user)
            assert response.status_code == 200, response.text
            assert not any(is_write_statement(sql) for sql in statements)
            reads = [sql for sql in statements if not sql.lstrip().upper().startswith("PRAGMA")]
            counts[kind, size] = len(reads)
            items = response.json()["data"] if kind == "list" else [response.json()]
            assert len(items) == (size if kind == "list" else 1)
            shared = next(entry for entry in items if entry["id"] == first.id)
            assert shared["health"]["state"] == "needs_repair"
    assert batch_session_permissions(rule_server[4])
    # Past 18 and 36 sessions the label read takes another chunk (the 500-key IN limit).
    label_keys = watcher_session_label_keys()
    assert 500 // len(label_keys) == 18
    # A team's watchers run the same statements as a person's.
    one = RULE_READ_STATEMENTS[user]
    assert counts == {
        ("list", 1): one,
        ("item", 1): one,
        ("list", 50): one + 2 * LABEL_CHUNK_STATEMENTS,
        ("item", 50): one,
    }


class DirectPermissionStore(SqlAlchemyPermissionStore):
    def list_direct_for_session(
        self, conversation_id: str, *, limit: int = 100, after_user_id: str | None = None
    ) -> Any:
        grants, after = super().list_direct_for_session(
            conversation_id, limit=limit, after_user_id=after_user_id
        )
        return [grant for grant in grants if grant.user_id != VIEWER], after


def test_sql_permission_batch_eligibility(connections: Any, db_uri: str) -> None:
    permissions = connections[4]
    assert type(permissions) is SqlAlchemyPermissionStore
    assert batch_session_permissions(permissions)
    assert not batch_session_permissions(None)
    assert not batch_session_permissions(DirectPermissionStore(db_uri))


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "archived",
        "sub-agent",
        "different-agent",
        "shared",
        "public",
        "below-owner",
        "non-owner",
        "approval-skipping",
        "host-mismatch",
        "prefetched-host-mismatch",
        "usable",
        "ownerless",
        "no-permissions-owned",
        "no-permissions-ownerless",
        "overridden-direct",
        "team",
    ],
)
def test_continuation_health_agrees_with_slack(connections: Any, db_uri: str, case: str) -> None:
    request, _, _, tasks, permissions = connections
    factory = request.app.state.factory
    ownerless = case in {"ownerless", "no-permissions-ownerless"}
    task = _task(tasks, owner=None if ownerless else OWNER)
    agent_id = uuid4().hex
    conv = factory.conversation_store.create_conversation(
        agent_id=agent_id,
        host_id=uuid4().hex,
        workspace="/example",
        labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id},
    )
    task = replace(task, agent_id=agent_id, session_id=conv.id, session_mode="continue")
    for user in (OWNER, VIEWER, RESERVED_USER_LOCAL):
        permissions.ensure_user(user)
    if case == "non-owner":
        permissions.grant(VIEWER, conv.id, LEVEL_OWNER)
    else:
        permissions.grant(
            RESERVED_USER_LOCAL if ownerless else OWNER,
            conv.id,
            LEVEL_READ if case == "below-owner" else LEVEL_OWNER,
        )
    if case in {"shared", "public", "overridden-direct"}:
        permissions.grant("__public__" if case == "public" else VIEWER, conv.id, LEVEL_READ)
    if case == "archived":
        conv = replace(conv, archived=True)
    elif case == "sub-agent":
        conv = replace(conv, parent_conversation_id=uuid4().hex)
    elif case == "different-agent":
        conv = replace(conv, agent_id=uuid4().hex)
    elif case == "approval-skipping":
        task = replace(task, permission_mode="default")
        conv = replace(conv, labels={**conv.labels, CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"})
    elif case == "host-mismatch":
        task = replace(task, host_id=uuid4().hex)
    elif case == "team":
        task = replace(task, owner_team="team")
    store = None if case.startswith("no-permissions") else permissions
    if case == "overridden-direct":
        store = DirectPermissionStore(db_uri)
    host_store = None
    if case == "prefetched-host-mismatch":
        host_store = HostStore(db_uri)
        assert (
            host_store.reserve_sandbox_host(
                host_id=conv.host_id, name="Example sandbox", user_id=OWNER, provider="example"
            )
            is not None
        )
    factory.slack_manager_permissions = store
    factory.slack_manager_session_problem = lambda task, source: check_continued_session(
        task, source, host_store=host_store, permission_store=store, agents_by_id={}
    )
    if case == "missing":
        task = replace(task, session_id=uuid4().hex)
    source = None if case == "missing" else conv
    # The rules list's inputs: batched rows for the SQL store, per-session reads otherwise.
    batched = batch_session_permissions(store)
    grants = (
        (store.list_direct_for_sessions_limited([conv.id], limit=2)[conv.id], None)
        if batched
        else store.list_direct_for_session(conv.id, limit=2)
        if store is not None
        else None
    )
    problem = (
        None
        if source is None
        else check_continued_session(
            task,
            source,
            permission_store=None if batched else store,
            host_store=None,
            agents_by_id={},
            hosts_by_id=host_store.get_hosts({conv.host_id}) if host_store else {},
        )
    )
    # Slack's inputs: per-session reads through the factory's own store and check.
    expected = source is not None and watcher_session_usable(
        task,
        source,
        target="",
        grants=lambda: store.list_direct_for_session(conv.id, limit=2) if store else None,
        problem=lambda: factory.slack_manager_session_problem(task, source),
    )
    actual = watcher_session_usable(
        task, source, target="", grants=lambda: grants, problem=lambda: problem
    )
    assert actual == expected
    assert actual is (
        case in {"usable", "ownerless", "no-permissions-ownerless", "overridden-direct"}
    )


@pytest.mark.parametrize("label", [OWNER, "https://example.test/account", "example"])
def test_source_labels_omit_account_data(label: str) -> None:
    rule = replace(_rule(uuid4().hex, None, "jira", "missing"), source_scope={}, scope_key=label)
    factory: Any = SimpleNamespace(slack_reply_instructions=None)
    view = rule_view(
        rule, WatcherHealth("needs_repair"), can_manage=False, factory=factory, team=None
    )
    assert view["source_label"] == "Jira"
    assert "account_ref" not in view and "account_user_id" not in view


def test_a_wired_bot_hook_never_offers_rules_post_as_bot() -> None:
    # No rule provider has a bot sender, so the deployment's hook alone doesn't offer it.
    factory: Any = SimpleNamespace(slack_reply_instructions=lambda *_: "Reply as the bot.")
    rule = _rule(uuid4().hex, None, "jira", "missing")
    view = rule_view(
        rule, WatcherHealth("needs_repair"), can_manage=True, factory=factory, team=None
    )
    assert view["post_as_bot"] is view["post_as_bot_available"] is False

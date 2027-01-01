"""Guard rule revisions and document-backed ownership across automation entry points."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from dataclasses import replace
from typing import Any, Literal, cast

import pytest
from fastapi import FastAPI, Request
from pydantic import ValidationError
from sqlalchemy import Engine, event, insert, select, update

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.envelope import (
    FACTORY_ENVELOPE_DOMAIN,
    get_envelope_cipher,
    set_envelope_cipher,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.factory.beta.connection_rules import (
    RULE_CAP,
    SOURCE_ID_FIELDS,
    ConnectionAccountRef,
    ConnectionRule,
    ConnectionRuleStore,
    ConnectionRuleUnreadableError,
)
from omnigent.factory.beta.kinds import CONNECTION_RULE_MAX_BYTES, DOC_KINDS
from omnigent.factory.beta.slack_link import unlink
from omnigent.factory.beta.slack_manager import (
    pending_manager_retirement,
    stop_deleted_project_managers,
)
from omnigent.factory.beta.store import (
    BetaRevisionConflictError,
    SqlAlchemyBetaFactoryStore,
    held_claim,
)
from omnigent.factory.beta.watcher_ownership import watcher_owned
from omnigent.factory.beta.workers import run_sweep
from omnigent.factory.managed_tasks import (
    MAX_MANAGED_LOOKUPS,
    PROVIDERS,
    managed_task_message,
    manager_mutation_guard,
    manager_ownership_policy,
    request_managed_tasks,
)
from omnigent.factory.runtime import FactoryRuntime
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_LOCAL
from omnigent.server.routes.scheduled_task_permissions import (
    ConnectionOwner,
    owns_scheduled_task,
)
from omnigent.server.routes.scheduled_tasks import (
    CreateScheduledTaskRequest,
    UpdateScheduledTaskRequest,
    _to_response,
)
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.db.test_envelope import _XorCipher
from tests.factory._beta_helpers import _damage, opt_in_runtime

UNVERIFIED_OWNER = {
    "kind": "unverified",
    "message": "This automation is managed by a connection. Use Connections to manage it.",
}


@pytest.fixture
def connections(runtime_init: None, db_uri: str) -> Iterator[Any]:
    """Use the real runtime and stores without preparing a continued watcher session."""
    project = uuid.uuid4().hex
    beta = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _: True)
    with opt_in_runtime(db_uri, project, beta) as factory:
        factory.start_beta_hooks()
        app = FastAPI()
        app.state.factory = factory
        yield (
            Request({"type": "http", "app": app}),
            project,
            beta,
            SqlAlchemyScheduledTaskStore(db_uri),
            SqlAlchemyPermissionStore(db_uri),
        )


def _task(tasks: Any, prompt: str = "Watch", *, owner: str | None = None) -> Any:
    return tasks.create(
        uuid.uuid4().hex, "Personal", prompt, "FREQ=DAILY", owner, uuid.uuid4().hex, "UTC"
    )


def _rule(project: str, task: Any, provider: str, watcher: str) -> ConnectionRule:
    """A rule on one source, for the first event its provider's watcher reads."""
    definition = PROVIDERS[provider]
    source = "example/repository" if provider == "github" else "EXAMPLE"
    return ConnectionRule(
        id=uuid.uuid4().hex,
        project_id=project,
        provider=cast(Literal["jira", "linear", "github", "pagerduty"], provider),
        provider_instance="example",
        source_scope={SOURCE_ID_FIELDS[provider]: 10001, definition.source_name: source},
        scope_key="example",
        account_ref=ConnectionAccountRef("example", "owner@example.test"),
        events=[event for event, entry in definition.events.items() if entry.poll][:1]
        or ["updated"],
        filters={},
        desired_state="active",
        revision=1,
        manager_task_id=task.id if watcher == "current" else None,
        extra={"manager_pending_retirement": pending_manager_retirement(task.id)}
        if watcher == "retiring"
        else {},
        created_by="owner@example.test",
        created_at=1,
        request_key=uuid.uuid4().hex,
    )


def _owned(
    connections: Any, provider: str, watcher: str, *, owner: str | None = None
) -> tuple[Any, dict[str, Any]]:
    _, project, beta, tasks, _ = connections
    task = _task(tasks, owner=owner)
    if provider == "slack":
        connection_id = uuid.uuid4().hex
        payload = {"v": 1, "channel_id": "C0EXAMPLE", "created_manager_task_id": task.id}
        if watcher == "current":
            payload["manager_task_id"] = task.id
        else:
            payload["manager_pending_retirement"] = {"task_id": task.id}
        assert beta.put_with_claim(
            project, "slack_binding", connection_id, payload, claim_kind="slack_channel"
        )
        target = {"projectId": project, "bindingId": connection_id}
    else:
        # The watcher runs as the rule's account; its creator may be someone else.
        account = ConnectionAccountRef("example", task.user_id or RESERVED_USER_LOCAL)
        rule = replace(_rule(project, task, provider, watcher), account_ref=account)
        assert ConnectionRuleStore(beta).put(rule)
        connection_id = rule.id
        target = {"projectId": project, "ruleId": rule.id}
    config = {"source": provider, "factoryTarget": target}
    task = tasks.update(
        task.id, prompt=f"<!-- omnigent-trigger v1 {json.dumps(config)} -->\nWatch"
    )
    display = {"jira": "Jira", "linear": "Linear", "github": "GitHub", "pagerduty": "PagerDuty"}
    message = (
        managed_task_message("slack")
        if provider == "slack"
        else f"This automation is run by the project's {display[provider]} connection. "
        "Use Connections to pause, resume, repair or disconnect it."
    )
    return task, {
        "run_blocked_reason": message if watcher == "retiring" else None,
        "kind": "slack_binding" if provider == "slack" else "connection_rule",
        "project_id": project,
        "connection_id": connection_id,
        "provider": provider,
        "watcher": watcher,
        "message": managed_task_message(provider),
        "slack_channel_id": "C0EXAMPLE" if provider == "slack" else None,
    }


def test_rule_saves_reject_stale_revisions_and_keep_newer_fields(
    connections: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Rule saves must reject stale revisions and preserve newer fields."""
    _, project, beta, tasks, _ = connections
    task = _task(tasks)
    store = ConnectionRuleStore(beta)
    rule = _rule(project, task, "jira", "current")
    assert store.put(rule)
    document = beta.get_doc_after_gate(project, "connection_rule", rule.id)
    assert document is not None
    failure = {"reason": "Example start failure"}
    assert beta.put_doc(
        project,
        "connection_rule",
        rule.id,
        {
            **document.payload,
            "manager_start_failure": failure,
            "account_ref": {**document.payload["account_ref"], "scope": "example"},
        },
    )
    loaded = store.get(project, rule.id)
    assert loaded is not None
    assert loaded.extra == {"manager_start_failure": failure}
    assert loaded.account_ref.extra == {"scope": "example"}
    rule = loaded
    saved = beta.get_doc_after_gate(project, "connection_rule", rule.id)
    assert saved is not None
    unsupported = {**saved.payload, "v": 2, "future": {"setting": "example"}}
    assert beta.put_doc(project, "connection_rule", rule.id, unsupported)
    settings = {"allow_lead_reply": False, "ask_ticket_link": True}
    with pytest.raises(BetaRevisionConflictError):
        store.put_reply_settings(rule, settings)
    untouched = beta.get_doc_after_gate(project, "connection_rule", rule.id)
    assert untouched is not None and untouched.payload == unsupported
    assert beta.put_doc(project, "connection_rule", rule.id, saved.payload)
    with pytest.raises(BetaRevisionConflictError):
        store.put(rule)
    # The settings save read the rule active; a Pause and a start then wrote without a revision.
    lifecycle = {"desired_state": "paused", "manager_creation_pending": True}
    assert beta.update_claim_metadata(
        project, "connection_rule", rule.id, lifecycle, claim_kind=None
    )
    changed = store.put_reply_settings(rule, settings)
    assert changed is not None and changed.revision == 2
    assert tasks.get(task.id) == task
    document = beta.get_doc_after_gate(project, "connection_rule", rule.id)
    assert document is not None
    assert document.payload["manager_start_failure"] == failure
    kept = {**lifecycle, **settings}
    assert {name: document.payload[name] for name in kept} == kept
    assert document.payload["account_ref"]["scope"] == "example"
    assert "extra" not in document.payload["account_ref"]
    assert "extra" not in document.payload
    with pytest.raises(BetaRevisionConflictError):
        store.put_reply_settings(rule, settings)
    assert store.get(project, rule.id) == changed
    assert store.list_by_project(project).items == [changed]
    assert store.get(uuid.uuid4().hex, rule.id) is None
    assert tasks.get(task.id) == task
    for changes in ({"v": 2}, {"account_ref": None}, {"desired_state": None}):
        unsupported_id = uuid.uuid4().hex
        malformed = {**document.payload, "id": unsupported_id, **changes}
        if "desired_state" in changes:
            malformed.pop("desired_state")
        assert beta.put_doc(project, "connection_rule", unsupported_id, malformed)
        with pytest.raises(ConnectionRuleUnreadableError):
            store.get(project, unsupported_id)
    caplog.clear()
    assert store.list_by_project(project).items == [changed]
    warnings = [record for record in caplog.records if record.name.endswith("connection_rules")]
    assert len(warnings) == 1 and "3 unreadable" in warnings[0].message


@pytest.mark.parametrize(
    ("provider", "document_state"),
    [(provider, "readable") for provider in ("slack", "jira", "linear", "github", "pagerduty")]
    + [("slack", "damaged")]
    + [
        ("jira", state)
        for state in (
            "damaged",
            "unsupported",
            "unknown-provider",
            "account-unreadable",
            "missing-state",
            "null-events",
            "oversized",
        )
    ],
)
@pytest.mark.parametrize("watcher", ["current", "retiring"])
def test_owned_watcher_refuses_mutations(
    connections: Any, db_uri: str, provider: str, watcher: str, document_state: str
) -> None:
    """Current and displaced watcher ownership must cover every mutation without writing state."""
    request, project, beta, tasks, permissions = connections
    task, expected = _owned(connections, provider, watcher)
    if document_state == "damaged":
        _damage(db_uri, project, expected["kind"])
    elif document_state != "readable":
        document = beta.get_doc_after_gate(project, "connection_rule", expected["connection_id"])
        assert document is not None
        payload = dict(document.payload)
        if document_state == "unsupported":
            payload["v"] = 2
        elif document_state == "unknown-provider":
            payload["provider"] = "unknown"
        elif document_state == "account-unreadable":
            payload["account_ref"] = None
        elif document_state == "null-events":
            payload["events"] = None
        elif document_state == "oversized":
            payload["filters"] = {"padding": "x" * CONNECTION_RULE_MAX_BYTES}
        else:
            payload.pop("desired_state")
        assert beta.put_doc(project, "connection_rule", expected["connection_id"], payload)
    for action in ("edit", "pause", "resume", "delete", "run", "clone", "share"):
        if action == "run" and document_state == "readable":
            continue
        with recorded_statements(engines=[Engine]) as statements:
            with pytest.raises(OmnigentError) as refused:
                if action in ("clone", "share"):
                    manager_ownership_policy(request, task, action)
                else:
                    manager_mutation_guard(request, task, action)
        assert not any(is_write_statement(sql) for sql in statements)
        if action not in ("clone", "share"):
            assert refused.value.code == "conflict"
            if provider == "slack":
                assert refused.value.message == managed_task_message("slack")
            elif document_state != "readable":
                assert refused.value.message == managed_task_message(None)
            else:
                display = {
                    "jira": "Jira",
                    "linear": "Linear",
                    "github": "GitHub",
                    "pagerduty": "PagerDuty",
                }[provider]
                assert refused.value.message == (
                    f"This automation is run by the project's {display} connection. "
                    "Use Connections to pause, resume, repair or disconnect it."
                )
        assert tasks.get(task.id) == task
        assert tasks.list_runs(task.id)[0] == []
    permissions.ensure_user("reader@example.test")
    with pytest.raises(OmnigentError):
        permissions.grant_for_scheduled_task("reader@example.test", task.id, LEVEL_READ)
    # An unreadable document may still name this task, so its ownership is unverified.
    assert request_managed_tasks(request, [task]) == (
        {task.id: expected} if document_state == "readable" else {task.id: UNVERIFIED_OWNER}
    )
    assert (
        _to_response(task, shareable=False, hide_trigger_rrule=False, managed_by=expected)[
            "managed_by"
        ]
        == expected
    )
    for model in (CreateScheduledTaskRequest, UpdateScheduledTaskRequest):
        with pytest.raises(ValidationError) as invalid:
            model.model_validate({"managed_by": expected})
        assert any(
            error["loc"] == ("managed_by",) and error["type"] == "extra_forbidden"
            for error in invalid.value.errors()
        )


@pytest.mark.parametrize(
    ("provider", "run_state"),
    [
        (provider, state)
        for provider in ("slack", "jira")
        for state in ("active", "paused", "repair", "retiring", "opted-out")
    ]
    + [
        (provider, state)
        for provider in ("slack", "jira")
        for state in ("orphan", "stale", "copied", "other-owner")
    ]
    + [("slack", "mixed-target")],
)
def test_watcher_run_requires_active_current_ownership(
    connections: Any, provider: str, run_state: str
) -> None:
    """Run eligibility must agree across providers: only a current, active watcher runs."""
    request, project, beta, tasks, _ = connections
    task, ownership = _owned(
        connections, provider, "retiring" if run_state == "retiring" else "current"
    )
    kind, connection_id = ownership["kind"], ownership["connection_id"]
    if run_state in ("paused", "repair", "stale", "other-owner"):
        changes: dict[str, Any] = (
            {"desired_state": "paused"}
            if run_state == "paused"
            else {"manager_operation": {"token": "repair"}}
            if run_state == "repair"
            else {"manager_task_id": None}
            if run_state == "stale"
            else {
                "account_ref": {
                    "connection_ref": "example",
                    "principal_user_id": "other@example.test",
                }
            }
        )
        # Written without a revision, as the watcher's steps write their fields.
        assert beta.update_claim_metadata(
            project, kind, connection_id, changes, claim_kind=held_claim(kind)
        )
    if run_state == "opted-out":
        request.app.state.factory.settings.update(
            project, actor_user_id=None, changes={"enabled": False}
        )
    elif run_state == "orphan" and provider == "slack":
        assert unlink(beta, project, connection_id, actor=None)
    elif run_state == "orphan":
        assert beta.delete_doc(project, kind, connection_id)
    elif run_state == "copied":
        task = _task(tasks, task.prompt)
    elif run_state == "mixed-target":
        config = {
            "source": "slack",
            "factoryTarget": {
                "projectId": project,
                "bindingId": connection_id,
                "ruleId": uuid.uuid4().hex,
            },
        }
        task = tasks.update(
            task.id, prompt=f"<!-- omnigent-trigger v1 {json.dumps(config)} -->\nWatch"
        )
    before = beta.get_doc_after_gate(project, kind, connection_id)
    expected_problem = None
    if run_state in ("active", "mixed-target"):
        guard = manager_mutation_guard(request, task, "run")
        assert guard is not None
        guard(task)
    else:
        with pytest.raises(OmnigentError) as refused:
            manager_mutation_guard(request, task, "run")
        expected_problem = managed_task_message(provider)
        assert refused.value.code == "conflict"
        named = provider == "slack" or run_state in ("paused", "repair", "retiring", "opted-out")
        assert refused.value.message == managed_task_message(provider if named else None)
    assert tasks.get(task.id) == task
    assert tasks.list_runs(task.id)[0] == []
    assert beta.get_doc_after_gate(project, kind, connection_id) == before
    managed = request_managed_tasks(request, [task]).get(task.id)
    if run_state in ("orphan", "stale", "copied", "other-owner"):
        assert managed is None
    else:
        assert managed is not None
        assert managed["run_blocked_reason"] == expected_problem


@pytest.mark.parametrize(
    ("provider", "copied"),
    [(provider, True) for provider in ("slack", "jira", "linear", "github", "pagerduty")]
    + [("slack", False)],
)
def test_personal_headers_do_not_claim_ownership(
    connections: Any, provider: str, copied: bool
) -> None:
    """Copied manager headers keep privacy limits without claiming document ownership."""
    request, _, _, tasks, permissions = connections
    owned, _ = _owned(connections, provider, "current")
    config = {"source": provider}
    prompt = (
        owned.prompt if copied else f"<!-- omnigent-trigger v1 {json.dumps(config)} -->\nWatch"
    )
    personal = _task(tasks, prompt)
    assert request_managed_tasks(request, [personal]) == {}
    for state in ("paused", "active"):
        guard = manager_mutation_guard(request, personal, "edit")
        personal = tasks.update(personal.id, state=state, guard=guard)
        assert personal.state == state
    if copied:
        # A task that became a team's since it was read has changed.
        with pytest.raises(OmnigentError, match="changed; retry"):
            manager_mutation_guard(request, personal, "edit")(replace(personal, owner_team="t"))
        with pytest.raises(
            OmnigentError, match="Slack link" if provider == "slack" else "managed by a connection"
        ):
            manager_mutation_guard(request, personal, "run")
    else:
        manager_mutation_guard(request, personal, "run")
    for action in ("clone", "share"):
        if copied:
            with pytest.raises(OmnigentError):
                manager_ownership_policy(request, personal, action)
        else:
            manager_ownership_policy(request, personal, action)
    permissions.ensure_user("reader@example.test")
    if copied:
        with pytest.raises(OmnigentError):
            permissions.grant_for_scheduled_task("reader@example.test", personal.id, LEVEL_READ)
    else:
        permissions.grant_for_scheduled_task("reader@example.test", personal.id, LEVEL_READ)
    guard = manager_mutation_guard(request, personal, "delete")
    tasks.delete(personal.id, guard=guard)


_TASKS = {"x": ("x", None), "local": (None, None), "team": (None, "t"), "creator": ("x", "t")}


@pytest.mark.parametrize(
    ("owner", "owned"),
    [
        ("x", {"x"}),
        (ConnectionOwner("user", "x"), {"x"}),
        (None, {"local"}),
        (ConnectionOwner("user", RESERVED_USER_LOCAL), {"local"}),
        (ConnectionOwner("team", "t"), {"team", "creator"}),
        (ConnectionOwner("team", "u"), set()),
        (ConnectionOwner("team", None), set()),
    ],
)
def test_owners_match_tasks_by_kind(owner: Any, owned: set[str]) -> None:
    """A team owns only its tasks, and no person owns a team's task, its creator included.
    A team's task skips the account check, and a deleted one is owned only when asked."""
    from omnigent.db.account_authority import account_authority_scope
    from tests.server.scheduled.test_fire import _task

    for name, (user_id, owner_team) in _TASKS.items():
        task = _task(user_id=user_id, owner_team=owner_team, account_generation="old")
        assert owns_scheduled_task(task, owner) is (name in owned), name
        deleted = replace(task, state="deleted")
        assert not owns_scheduled_task(deleted, owner)
        assert owns_scheduled_task(deleted, owner, include_deleted=True) is (name in owned)
        with account_authority_scope("x", "new"):
            renewed = name in owned and owner_team is not None
            assert owns_scheduled_task(task, owner) is renewed, name


def test_managed_list_batches_distinct_documents(
    connections: Any, db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Opt-in reads and ownership reads must stay constant across tasks and projects."""
    request, _, beta, tasks, permissions = connections
    owned = [
        _owned(connections, provider, "current")
        for provider in ("slack", "jira", "linear", "github", "pagerduty")
    ]
    personal = _task(tasks)
    with recorded_statements(engines=[Engine]) as statements:
        ownership = request_managed_tasks(request, [task for task, _ in owned] + [personal])
    assert ownership == {task.id: expected for task, expected in owned}
    reads = [sql for sql in statements if not sql.lstrip().upper().startswith("PRAGMA")]
    assert len(reads) == 2
    assert sum("beta_factory_docs" in sql for sql in reads) == 1
    assert sum("FROM projects" in sql for sql in reads) == 1
    second_project = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(second_project, "Additional project", None)
    request.app.state.factory.settings.update(
        second_project, actor_user_id=None, changes={"enabled": True}
    )
    second = (request, second_project, beta, tasks, permissions)
    additional = [_owned(second, provider, "current") for provider in ("jira", "linear")]
    with recorded_statements(engines=[Engine]) as multiple:
        ownership = request_managed_tasks(request, [task for task, _ in owned + additional])
    assert ownership == {task.id: expected for task, expected in owned + additional}
    multiple_reads = [sql for sql in multiple if not sql.lstrip().upper().startswith("PRAGMA")]
    assert len(multiple_reads) == len(reads) == 2
    assert sum("beta_factory_docs" in sql for sql in multiple_reads) == 1
    assert sum("FROM projects" in sql for sql in multiple_reads) == 1
    with recorded_statements(engines=[Engine]) as personal_statements:
        assert request_managed_tasks(request, [personal]) == {}
    assert personal_statements == []
    capped = [owned[0][0]]
    for _ in range(MAX_MANAGED_LOOKUPS - 1):
        config = {
            "source": "jira",
            "factoryTarget": {
                "projectId": uuid.uuid4().hex,
                "ruleId": uuid.uuid4().hex,
            },
        }
        capped.append(
            replace(
                personal,
                id=uuid.uuid4().hex,
                prompt=f"<!-- omnigent-trigger v1 {json.dumps(config)} -->\nWatch",
            )
        )
    with recorded_statements(engines=[Engine]) as batched_statements:
        batched_ownership = request_managed_tasks(request, capped[:101])
    assert batched_ownership == {owned[0][0].id: owned[0][1]}
    batched_reads = [
        sql for sql in batched_statements if not sql.lstrip().upper().startswith("PRAGMA")
    ]
    assert len(batched_reads) == 3
    assert sum("beta_factory_docs" in sql for sql in batched_reads) == 2
    assert sum("FROM projects" in sql for sql in batched_reads) == 1
    beyond = owned[1][0]
    page_tasks = [*capped, beyond]
    parameters = []

    def record_parameters(
        _connection: Any,
        _cursor: Any,
        _statement: str,
        values: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        parameters.extend(values.values() if isinstance(values, dict) else values)

    caplog.clear()
    event.listen(Engine, "before_cursor_execute", record_parameters)
    try:
        with recorded_statements(engines=[Engine]) as capped_statements:
            ownership = request_managed_tasks(request, page_tasks)
    finally:
        event.remove(Engine, "before_cursor_execute", record_parameters)
    assert ownership == {owned[0][0].id: owned[0][1]}
    assert beyond.id not in ownership
    responses = [
        _to_response(
            task, shareable=False, hide_trigger_rrule=False, managed_by=ownership.get(task.id)
        )
        for task in page_tasks
    ]
    assert len(responses) == len(page_tasks) == MAX_MANAGED_LOOKUPS + 1
    assert responses[-1]["id"] == beyond.id and responses[-1]["managed_by"] is None
    assert owned[1][1]["connection_id"].encode() not in parameters
    capped_reads = [
        sql for sql in capped_statements if not sql.lstrip().upper().startswith("PRAGMA")
    ]
    assert len(capped_reads) == 6
    assert sum("beta_factory_docs" in sql for sql in capped_reads) == 5
    assert sum("FROM projects" in sql for sql in capped_reads) == 1
    warnings = [record for record in caplog.records if record.name.endswith("managed_tasks")]
    assert len(warnings) == 1 and "1 tasks not examined" in warnings[0].message
    ordinary = [replace(personal, id=uuid.uuid4().hex) for _ in range(MAX_MANAGED_LOOKUPS)]
    ordinary[0] = owned[0][0]
    ordinary[1] = replace(personal, id=uuid.uuid4().hex, prompt=owned[0][0].prompt)
    parameters.clear()
    caplog.clear()
    event.listen(Engine, "before_cursor_execute", record_parameters)
    try:
        with recorded_statements(engines=[Engine]) as mixed_statements:
            mixed_ownership = request_managed_tasks(request, [*ordinary, beyond])
    finally:
        event.remove(Engine, "before_cursor_execute", record_parameters)
    assert mixed_ownership == {owned[0][0].id: owned[0][1]}
    assert beyond.id not in mixed_ownership
    assert owned[1][1]["connection_id"].encode() not in parameters
    mixed_reads = [
        sql for sql in mixed_statements if not sql.lstrip().upper().startswith("PRAGMA")
    ]
    assert len(mixed_reads) == 2
    assert sum("beta_factory_docs" in sql for sql in mixed_reads) == 1
    assert sum("FROM projects" in sql for sql in mixed_reads) == 1
    warnings = [record for record in caplog.records if record.name.endswith("managed_tasks")]
    assert len(warnings) == 1 and "1 tasks not examined" in warnings[0].message
    with pytest.raises(OmnigentError):
        manager_mutation_guard(request, beyond, "edit")
    print(
        f"Page SQL: one project={len(reads)}, two projects={len(multiple_reads)}, personal=0; "
        f"PRAGMAs: one project={len(statements) - len(reads)}, "
        f"two projects={len(multiple) - len(multiple_reads)}, personal=0"
    )


@pytest.mark.parametrize("provider", ["slack", "jira"])
@pytest.mark.parametrize(
    "gate", ["opted-out", "flag-off", "deployment-off", "cipher-unavailable", "beta-not-ready"]
)
def test_managed_watcher_lock_with_hidden_connections(
    connections: Any, db_uri: str, provider: str, gate: str
) -> None:
    """Hidden Connections keeps server locks; server flag-off follows Slack's rollback contract."""
    request, project, _, tasks, _ = connections
    original = request.app.state.factory
    disabled = None
    readiness = {"ready": True}
    enablement = {"owner": True, "deployment": True}
    locked_guard = None
    cipher = get_envelope_cipher(domain=FACTORY_ENVELOPE_DOMAIN)
    try:
        if gate == "cipher-unavailable":
            set_envelope_cipher(_XorCipher(), domain=FACTORY_ENVELOPE_DOMAIN)
        task, expected = _owned(connections, provider, "current")
    finally:
        set_envelope_cipher(cipher, domain=FACTORY_ENVELOPE_DOMAIN)
    if gate == "cipher-unavailable":
        set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)
    elif gate == "opted-out":
        original.settings.update(project, actor_user_id=None, changes={"enabled": False})
    else:
        disabled = FactoryRuntime(
            db_uri,
            enabled_for=lambda _: enablement["owner"],
            may_be_enabled=lambda: enablement["deployment"],
            beta_ready=lambda: readiness["ready"],
            access_provider=original.access_provider,
        )
        disabled.start_beta_hooks()
        request.app.state.factory = disabled
        locked_guard = manager_mutation_guard(request, task, "run")
        assert locked_guard is not None
        if gate == "beta-not-ready":
            readiness["ready"] = False
        elif gate == "flag-off":
            enablement["owner"] = False
        else:
            enablement["deployment"] = False
    try:
        if gate in ("flag-off", "deployment-off"):
            assert disabled is not None
            assert not (disabled.may_be_enabled() and disabled.enabled_for(task.user_id))
            with recorded_statements(engines=[Engine]) as off_statements:
                assert locked_guard is not None
                locked_guard(task)
                for action in ("edit", "pause", "resume", "delete", "run"):
                    assert manager_mutation_guard(request, task, action) is None
            assert not any("beta_factory_docs" in sql for sql in off_statements)
        elif gate in ("cipher-unavailable", "beta-not-ready"):
            if gate == "beta-not-ready":
                assert disabled is not None and disabled.enabled_for(task.user_id)
                assert not disabled.beta_ready()
            with recorded_statements(engines=[Engine]) as refused_statements:
                for action in ("edit", "pause", "resume", "delete", "run"):
                    with pytest.raises(OmnigentError) as refused:
                        manager_mutation_guard(request, task, action)
                    assert refused.value.code == "conflict"
                    assert refused.value.message == (
                        managed_task_message("slack")
                        if provider == "slack"
                        else managed_task_message(None)
                    )
                if locked_guard is not None:
                    with pytest.raises(OmnigentError) as refused:
                        locked_guard(task)
                    assert refused.value.code == "conflict"
                    assert refused.value.message == (
                        managed_task_message("slack")
                        if provider == "slack"
                        else managed_task_message(None)
                    )
            if gate == "beta-not-ready":
                assert not any("beta_factory_docs" in sql for sql in refused_statements)
        else:
            display = {
                "jira": "Jira",
                "linear": "Linear",
                "github": "GitHub",
                "pagerduty": "PagerDuty",
            }
            message = (
                managed_task_message("slack")
                if provider == "slack"
                else f"This automation is run by the project's {display[provider]} connection. "
                "Use Connections to pause, resume, repair or disconnect it."
            )
            for action in ("edit", "pause", "resume", "delete", "run"):
                with pytest.raises(OmnigentError) as refused:
                    manager_mutation_guard(request, task, action)
                assert refused.value.message == message
                assert tasks.get(task.id) == task
            expected["run_blocked_reason"] = message
        for action in ("clone", "share"):
            with pytest.raises(OmnigentError):
                manager_ownership_policy(request, task, action)
        with recorded_statements(engines=[Engine]) as statements:
            managed = request_managed_tasks(request, [task])
        if gate in ("flag-off", "deployment-off"):
            assert managed == {}
            assert not [sql for sql in statements if not sql.lstrip().upper().startswith("PRAGMA")]
        elif gate in ("cipher-unavailable", "beta-not-ready"):
            assert managed == {task.id: UNVERIFIED_OWNER}
            if gate == "beta-not-ready":
                assert not any("beta_factory_docs" in sql for sql in statements)
        else:
            assert managed == {task.id: expected}
        assert tasks.get(task.id) == task
        assert tasks.list_runs(task.id)[0] == []
    finally:
        set_envelope_cipher(cipher, domain=FACTORY_ENVELOPE_DOMAIN)
        request.app.state.factory = original
        if disabled is not None:
            disabled.close()


@pytest.mark.parametrize(
    ("watcher", "owner_team", "overflow"),
    [
        ("current", None, False),
        ("current", "team-a", False),
        ("retiring", "team-a", False),
        ("current", None, True),
    ],
)
def test_deleting_a_project_stops_its_rule_watchers(
    connections: Any, db_uri: str, watcher: str, owner_team: str | None, overflow: bool
) -> None:
    """Deletion stops a rule's watcher as its account's user, not as the rule's creator. A
    team's watcher that user created, current or retiring, stops as the team's."""
    from omnigent.db.db_models import SqlScheduledTask

    request, project, beta, tasks, permissions = connections
    factory = request.app.state.factory
    factory.slack_manager_tasks, factory.slack_manager_permissions = lambda: tasks, permissions
    task, expected = _owned(connections, "jira", watcher, owner="owner@example.test")
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            update(SqlScheduledTask)
            .where(SqlScheduledTask.id == task.id)
            .values(owner_team=owner_team)
        )
    task = tasks.get(task.id)
    rule = beta.get_doc_after_gate(project, "connection_rule", expected["connection_id"])
    # Automations and Connections both find it the connection's watcher, a team's as a person's.
    for action in ("edit", "delete", "run") if watcher == "retiring" else ("edit", "delete"):
        with pytest.raises(OmnigentError) as refused:
            manager_mutation_guard(request, task, action)
        assert refused.value.message == managed_task_message("jira")
        assert watcher_owned(PROVIDERS["jira"], rule.payload, task)
    assert request_managed_tasks(request, [task]) == {task.id: expected}
    created = {**rule.payload, "created_by": "creator@example.test"}
    assert beta.put_doc(project, "connection_rule", rule.key, created)
    if overflow:
        # Writes cap a project's rules, so only a direct insert can store one more page.
        docs = SqlBetaFactoryDoc
        kind = DOC_KINDS["connection_rule"].code
        with get_or_create_engine(db_uri).begin() as connection:
            stored = (
                connection.execute(
                    select(*docs.__table__.columns).where(
                        docs.project_id == project, docs.kind == kind
                    )
                )
                .mappings()
                .one()
            )
            row = cast(dict[str, Any], stored)
            copies = [{**row, "doc_key": uuid.uuid4().hex.encode()} for _ in range(RULE_CAP)]
            connection.execute(insert(docs), copies)
    assert SqlAlchemyProjectStore(db_uri).delete(project, user_id=None)
    passes: dict[str, list[str]] = {}

    def stop(deleted: str) -> None:
        with recorded_statements(engines=[Engine]) as statements:
            stop_deleted_project_managers(factory, deleted)
        passes[deleted] = statements

    run_sweep(beta, holder="rule-cleanup", before_delete=stop, sleep=lambda _seconds: None)
    if overflow:
        # The pass stops no watcher and isn't marked complete, so the next one refuses too.
        assert tasks.get(task.id) is not None
        with pytest.raises(OmnigentError, match="more connection rules than its cap"):
            stop_deleted_project_managers(factory, project)
        return
    assert tasks.get(task.id) is None
    documents = [sql for sql in passes[project] if "beta_factory_docs" in sql]
    # One read beside the Slack page finds the rules, and stopping their watchers writes none.
    assert len(documents) == 2 and not any(is_write_statement(sql) for sql in documents)

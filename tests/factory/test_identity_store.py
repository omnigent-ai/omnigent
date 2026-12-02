"""The Factory identity store: a project's roles, its Lead, and their session overrides."""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import identity_store
from omnigent.factory.identity_store import (
    LEAD_IDENTITY_UUID,
    LEAD_NAME,
    OWNER_ONLY_OVERRIDE_KEYS,
    SESSION_OVERRIDE_KEYS,
    SqlAlchemyProjectIdentityStore,
)
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.com"
MANAGER = "manager@example.com"
# Owner-only because they pick the host, checkout and MCP credentials that run as the owner.
PLACEMENT_AND_TOOL_OVERRIDES: dict[str, Any] = {
    "agent_id": "agent-1",
    "harness": "claude-native",
    "permission_mode": "plan",
    "terminal_launch_args": [],
    "host_id": "host-1",
    "workspace": "/srv/board",
    "base_branch": "release",
    "use_worktree": True,
    "mcp_services": ["search"],
}
MANAGER_OVERRIDES: dict[str, Any] = {
    "model": "m1",
    "effort": "high",
    "cost_control": {"max_usd": 5},
    "subagent_routing": {"default": "m1"},
}


NONEMPTY_LAUNCH_ARGS = (
    ["-a", "never"],
    ["-a=never"],
    ["-c", 'approval_policy="never"'],
    ["--permission-mode", "bypassPermissions"],
    ["--dangerously-skip-permissions"],
    ["--permission-mode=bypassPermissions"],
    ["--permission-mode", "dontAsk"],
    ["--yolo"],
    ["--ask-for-approval=never"],
    ["--dangerously-bypass-approvals-and-sandbox"],
    ["--permission-mode", "dangerous"],
    ["--verbose"],
)


@pytest.mark.parametrize(
    "overrides",
    [
        {"icon": "x"},
        {"factory": {}},
        {"model": ""},
        {"use_worktree": "yes"},
        {"terminal_launch_args": "--verbose"},
        {"terminal_launch_args": None},
        {"cost_control": None},
        {"permission_mode": "bypassPermissions"},
        {"mcp_services": "x" * 9_000},
        *({"terminal_launch_args": args} for args in NONEMPTY_LAUNCH_ARGS),
        *(
            {"permission_mode": "plan", "terminal_launch_args": args}
            for args in NONEMPTY_LAUNCH_ARGS
        ),
    ],
)
def test_override_validator_refuses_invalid_values(overrides: dict[str, Any]) -> None:
    _refused(ErrorCode.INVALID_INPUT, identity_store._overrides, overrides)


@pytest.mark.parametrize("overrides", [{}, {"terminal_launch_args": []}])
def test_override_validator_accepts_no_launch_arguments(overrides: dict[str, Any]) -> None:
    stored = identity_store._overrides(overrides)
    assert identity_store._stored_overrides(stored) == overrides


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyProjectIdentityStore:
    return SqlAlchemyProjectIdentityStore(db_uri)


@pytest.fixture
def project(db_uri: str) -> str:
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "Board", OWNER)
    return project_id


def _refused(code: str, call: Any, *args: Any, **kwargs: Any) -> None:
    with pytest.raises(OmnigentError) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code


def test_the_lead_is_one_reserved_row_that_inherits_every_default(
    store: SqlAlchemyProjectIdentityStore, project: str, db_uri: str
) -> None:
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": True}
    )
    lead = store.get_lead(project, actor_user_id=OWNER)
    assert (lead.id, lead.name, lead.is_lead) == (LEAD_IDENTITY_UUID, LEAD_NAME, True)
    assert lead.session_overrides == {} and lead.instructions == ""
    assert store.get_lead(project, actor_user_id=OWNER) == lead
    assert [identity.id for identity in store.list_identities(project).items] == [lead.id]
    _refused(
        ErrorCode.INVALID_INPUT,
        store.update_identity,
        project,
        lead.id,
        actor_user_id=OWNER,
        name="Boss",
    )
    charter = store.update_identity(
        project, lead.id, actor_user_id=OWNER, instructions="Ship the beta."
    )
    assert charter is not None and charter.instructions == "Ship the beta."
    # Only the owner sets the Lead's charter, and agents can't edit it.
    for actor, by_agent in ((MANAGER, False), (OWNER, True)):
        _refused(
            ErrorCode.FORBIDDEN,
            store.update_identity,
            project,
            lead.id,
            actor_user_id=actor,
            by_agent=by_agent,
            instructions="Take over.",
        )
    for actor, by_agent in ((OWNER, False), (MANAGER, False), (OWNER, True), (MANAGER, True)):
        _refused(
            ErrorCode.CONFLICT,
            store.delete_identity,
            project,
            lead.id,
            actor_user_id=actor,
            by_agent=by_agent,
        )
    assert store.get_identity(project, lead.id) == charter
    _refused(ErrorCode.FORBIDDEN, store.get_lead, project, actor_user_id=MANAGER)
    assert store.get_lead(project, actor_user_id=OWNER).instructions == "Ship the beta."
    _refused(ErrorCode.NOT_FOUND, store.get_lead, uuid.uuid4().hex, actor_user_id=OWNER)


def test_identities_have_unique_names_and_a_bounded_count(
    store: SqlAlchemyProjectIdentityStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
) -> None:
    monkeypatch.setattr(identity_store, "IDENTITY_MAX_COUNT", 2)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": True}
    )
    store.get_lead(project, actor_user_id=OWNER)
    reviewer = store.create_identity(
        project, actor_user_id=OWNER, name="  Code   Reviewer ", instructions=" Review PRs. "
    )
    assert (reviewer.name, reviewer.instructions) == ("Code Reviewer", "Review PRs.")
    _refused(
        ErrorCode.ALREADY_EXISTS,
        store.create_identity,
        project,
        actor_user_id=OWNER,
        name="code reviewer",
    )
    for reserved in ("lead", "Orchestrator", "", "x" * 61):
        _refused(
            ErrorCode.INVALID_INPUT,
            store.create_identity,
            project,
            actor_user_id=OWNER,
            name=reserved,
        )
    _refused(
        ErrorCode.INVALID_INPUT,
        store.create_identity,
        project,
        actor_user_id=OWNER,
        name="Writer",
        instructions=os.urandom(5_000).hex(),
    )
    store.create_identity(project, actor_user_id=OWNER, name="Writer")
    # The Lead doesn't count toward the cap.
    _refused(
        ErrorCode.INVALID_INPUT, store.create_identity, project, actor_user_id=OWNER, name="Third"
    )
    renamed = store.update_identity(project, reviewer.id, actor_user_id=OWNER, name="Reviewer")
    assert renamed is not None and renamed.name == "Reviewer"
    _refused(
        ErrorCode.ALREADY_EXISTS,
        store.update_identity,
        project,
        reviewer.id,
        actor_user_id=OWNER,
        name="WRITER",
    )
    _refused(
        ErrorCode.NOT_FOUND,
        store.create_identity,
        uuid.uuid4().hex,
        actor_user_id=OWNER,
        name="Lost",
    )


def test_session_overrides_are_allowlisted_and_owner_only_keys_stay_with_the_owner(
    store: SqlAlchemyProjectIdentityStore, project: str
) -> None:
    safe = {"permission_mode": "plan", "terminal_launch_args": []}
    existing = store.create_identity(
        project, actor_user_id=OWNER, name="Empty arguments", session_overrides=safe
    )
    assert existing.session_overrides == safe
    # Keep persistence checks here; the full invalid-value matrix is tested without a DB.
    for args in NONEMPTY_LAUNCH_ARGS:
        overrides = {"permission_mode": "plan", "terminal_launch_args": args}
        _refused(
            ErrorCode.INVALID_INPUT,
            store.create_identity,
            project,
            actor_user_id=OWNER,
            name="Nonempty arguments",
            session_overrides=overrides,
        )
        _refused(
            ErrorCode.INVALID_INPUT,
            store.update_identity,
            project,
            existing.id,
            actor_user_id=OWNER,
            session_overrides=overrides,
        )
        assert store.get_identity(project, existing.id) == existing
    replaced = store.update_identity(
        project, existing.id, actor_user_id=OWNER, session_overrides={"terminal_launch_args": []}
    )
    assert replaced is not None and replaced.session_overrides == {"terminal_launch_args": []}
    # A manager may set model keys, never what runs as the owner.
    _refused(
        ErrorCode.FORBIDDEN,
        store.create_identity,
        project,
        actor_user_id=MANAGER,
        name="Runner",
        session_overrides={"agent_id": uuid.uuid4().hex},
    )
    identity = store.create_identity(
        project,
        actor_user_id=OWNER,
        name="Runner",
        session_overrides={"agent_id": "agent-1", "permission_mode": "plan", "model": "m1"},
    )
    kept = {"agent_id": "agent-1", "permission_mode": "plan"}
    moved = store.update_identity(
        project,
        identity.id,
        actor_user_id=MANAGER,
        session_overrides={**kept, "model": "m2", "effort": "high"},
    )
    assert moved is not None and moved.session_overrides == {
        **kept,
        "model": "m2",
        "effort": "high",
    }
    _refused(
        ErrorCode.FORBIDDEN,
        store.update_identity,
        project,
        identity.id,
        actor_user_id=MANAGER,
        session_overrides={"model": "m2"},
    )
    cleared = store.update_identity(
        project, identity.id, actor_user_id=OWNER, session_overrides={}
    )
    assert cleared is not None and cleared.session_overrides == {}


def test_only_model_effort_cost_and_routing_are_open_to_managers() -> None:
    assert set(MANAGER_OVERRIDES) == SESSION_OVERRIDE_KEYS - OWNER_ONLY_OVERRIDE_KEYS
    assert set(PLACEMENT_AND_TOOL_OVERRIDES) == OWNER_ONLY_OVERRIDE_KEYS


@pytest.mark.parametrize(("key", "value"), sorted(PLACEMENT_AND_TOOL_OVERRIDES.items()))
def test_a_manager_cant_set_placement_or_tool_overrides(
    store: SqlAlchemyProjectIdentityStore, project: str, key: str, value: Any
) -> None:
    _refused(
        ErrorCode.FORBIDDEN,
        store.create_identity,
        project,
        actor_user_id=MANAGER,
        name="Runner",
        session_overrides={key: value},
    )
    placed = store.create_identity(
        project, actor_user_id=OWNER, name="Runner", session_overrides={key: value}
    )
    assert placed.session_overrides == {key: value}

    plain = store.create_identity(project, actor_user_id=MANAGER, name="Plain")
    _refused(
        ErrorCode.FORBIDDEN,
        store.update_identity,
        project,
        plain.id,
        actor_user_id=MANAGER,
        session_overrides={key: value},
    )
    replacement = {
        "agent_id": "agent-2",
        "harness": "codex-native",
        "permission_mode": "default",
        "terminal_launch_args": ["--permission-mode", "plan"],
        "host_id": "host-2",
        "workspace": "/srv/other",
        "base_branch": "main",
        "use_worktree": False,
        "mcp_services": ["other"],
    }[key]
    _refused(
        ErrorCode.INVALID_INPUT if key == "terminal_launch_args" else ErrorCode.FORBIDDEN,
        store.update_identity,
        project,
        placed.id,
        actor_user_id=MANAGER,
        session_overrides={key: replacement},
    )
    assert store.get_identity(project, placed.id) == placed
    # Clearing the owner's choice is a change too.
    _refused(
        ErrorCode.FORBIDDEN,
        store.update_identity,
        project,
        placed.id,
        actor_user_id=MANAGER,
        session_overrides={},
    )
    updated = store.update_identity(
        project, plain.id, actor_user_id=OWNER, session_overrides={key: value}
    )
    assert updated is not None and updated.session_overrides == {key: value}

    if key == "mcp_services":
        original = {key: {"nested": [1]}}
        store.update_identity(project, placed.id, actor_user_id=OWNER, session_overrides=original)
        _refused(
            ErrorCode.FORBIDDEN,
            store.update_identity,
            project,
            placed.id,
            actor_user_id=MANAGER,
            session_overrides={key: {"nested": [True]}},
        )
        assert json.dumps(store.get_identity(project, placed.id).session_overrides) == json.dumps(
            original
        )


@pytest.mark.parametrize(
    ("before", "after", "changed"),
    [
        (1, True, True),
        (False, 0, True),
        ([1], [True], True),
        ({"nested": [0]}, {"nested": [False]}, True),
        ({"a": 1, "b": [False]}, {"b": [False], "a": 1}, False),
    ],
)
def test_owner_only_override_comparison_preserves_json_types(
    before: Any, after: Any, changed: bool
) -> None:
    assert identity_store._owner_only_changes(
        json.dumps({"mcp_services": before}), json.dumps({"mcp_services": after})
    ) == (["mcp_services"] if changed else [])


def test_a_manager_still_sets_model_effort_cost_and_routing(
    store: SqlAlchemyProjectIdentityStore, project: str
) -> None:
    tuned = store.create_identity(
        project, actor_user_id=MANAGER, name="Tuned", session_overrides=MANAGER_OVERRIDES
    )
    assert tuned.session_overrides == MANAGER_OVERRIDES
    retuned = {
        "model": "m2",
        "effort": "low",
        "cost_control": {"max_usd": 1},
        "subagent_routing": {"default": "m2"},
    }
    changed = store.update_identity(
        project, tuned.id, actor_user_id=MANAGER, session_overrides=retuned
    )
    assert changed is not None and changed.session_overrides == retuned
    cleared = store.update_identity(project, tuned.id, actor_user_id=MANAGER, session_overrides={})
    assert cleared is not None and cleared.session_overrides == {}


def test_agents_edit_only_identities_an_agent_created(
    store: SqlAlchemyProjectIdentityStore, project: str
) -> None:
    agent_session = uuid.uuid4().hex
    made_by_agent = store.create_identity(
        project, actor_user_id=OWNER, name="Helper", created_by_session_id=agent_session
    )
    made_by_owner = store.create_identity(project, actor_user_id=OWNER, name="Owner's")
    assert made_by_agent.created_by_session_id == agent_session
    edited = store.update_identity(
        project, made_by_agent.id, actor_user_id=OWNER, by_agent=True, instructions="Help."
    )
    assert edited is not None and edited.instructions == "Help."
    _refused(
        ErrorCode.FORBIDDEN,
        store.update_identity,
        project,
        made_by_owner.id,
        actor_user_id=OWNER,
        by_agent=True,
        instructions="x",
    )
    # Retiring follows the same rule, and only the owner retires.
    _refused(
        ErrorCode.FORBIDDEN,
        store.delete_identity,
        project,
        made_by_owner.id,
        actor_user_id=OWNER,
        by_agent=True,
    )
    _refused(
        ErrorCode.FORBIDDEN,
        store.delete_identity,
        project,
        made_by_agent.id,
        actor_user_id=MANAGER,
    )
    assert store.delete_identity(project, made_by_agent.id, actor_user_id=OWNER, by_agent=True)
    assert not store.delete_identity(project, made_by_agent.id, actor_user_id=OWNER)
    _refused(
        ErrorCode.INVALID_INPUT,
        store.create_identity,
        project,
        actor_user_id=OWNER,
        name="Bad",
        created_by_session_id="not-a-session",
    )


def test_listing_pages_by_creation_and_deletes_run_in_batches(
    store: SqlAlchemyProjectIdentityStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
) -> None:
    monkeypatch.setattr(identity_store, "DELETE_BATCH", 2)
    monkeypatch.setattr(identity_store, "now_epoch", lambda: 1_800_000_000)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": True}
    )
    made = [store.get_lead(project, actor_user_id=OWNER)] + [
        store.create_identity(project, actor_user_id=OWNER, name=f"Role {index}")
        for index in range(4)
    ]
    assert {identity.created_at for identity in made} == {1_800_000_000}
    expected = sorted(made, key=lambda identity: (identity.created_at, identity.id))
    pages, cursor = [], None
    while True:
        page = store.list_identities(project, after=cursor, limit=2)
        pages.append([identity.id for identity in page.items])
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    assert [identity_id for page in pages for identity_id in page] == [i.id for i in expected]

    for timestamp in ("²", "1" * 30, str(2**63)):
        _refused(
            ErrorCode.INVALID_INPUT,
            store.list_identities,
            project,
            after=f"{timestamp}:{made[0].id}",
        )
    assert store.list_identities(project, after=f"{2**63 - 1}:{made[0].id}").items == []

    worker = made[1]
    session_id = uuid.uuid4().hex
    assert store.set_active_session(project, worker.id, session_id) is True
    current = store.get_identity(project, worker.id)
    assert current is not None and current.active_session_id == session_id
    assert store.set_active_session(project, worker.id, None) is True
    cleared = store.get_identity(project, worker.id)
    assert cleared is not None and cleared.active_session_id is None
    assert store.set_active_session(project, uuid.uuid4().hex, session_id) is False
    for invalid_id in ("not-an-id", "ab" * 15 + "  ", " " * 32):
        assert store.get_identity(project, invalid_id) is None
        assert store.get_identity(invalid_id, worker.id) is None
        assert store.list_identities(invalid_id).items == []
        assert not store.set_active_session(project, worker.id, invalid_id)
        assert not store.delete_identity(project, invalid_id, actor_user_id=OWNER)
        _refused(
            ErrorCode.INVALID_INPUT,
            store.list_identities,
            project,
            after=f"{worker.created_at}:{invalid_id}",
        )

    other = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(other, "Other", OWNER)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        other, actor_user_id=OWNER, changes={"enabled": True}
    )
    store.get_lead(other, actor_user_id=OWNER)
    batch_limits: list[int | None] = []
    batch_sizes: list[int] = []

    def record_batch(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            assert context.compiled is not None
            limit = context.compiled.statement._limit_clause
            batch_limits.append(limit.value if limit is not None else None)
        elif statement.lstrip().upper().startswith("DELETE"):
            batch_sizes.append(cursor.rowcount)

    sa.event.listen(store._engine, "after_cursor_execute", record_batch)
    try:
        assert store.delete_project_identities(project) == 5
    finally:
        sa.event.remove(store._engine, "after_cursor_execute", record_batch)
    assert store.get_identity(project, LEAD_IDENTITY_UUID) is None
    assert batch_limits == [2, 2, 2]
    assert batch_sizes == [2, 2, 1]
    assert store.list_identities(project).items == []
    assert len(store.list_identities(other).items) == 1


def test_identities_are_scoped_to_their_workspace(db_uri: str) -> None:
    store = SqlAlchemyProjectIdentityStore(db_uri)
    with workspace_scope(1):
        project = uuid.uuid4().hex
        SqlAlchemyProjectStore(db_uri).create(project, "W1", OWNER)
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=OWNER, changes={"enabled": True}
        )
        lead = store.get_lead(project, actor_user_id=OWNER)
    with workspace_scope(2):
        assert store.get_identity(project, lead.id) is None
        assert store.list_identities(project).items == []
        _refused(ErrorCode.NOT_FOUND, store.get_lead, project, actor_user_id=OWNER)


def test_every_read_names_a_key_or_carries_a_limit(
    store: SqlAlchemyProjectIdentityStore, project: str, db_uri: str
) -> None:
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": True}
    )
    store.get_lead(project, actor_user_id=OWNER)
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    sa.event.listen(store._engine, "before_cursor_execute", record)
    try:
        identity = store.create_identity(project, actor_user_id=OWNER, name="Bounded")
        store.update_identity(project, identity.id, actor_user_id=OWNER, name="Still bounded")
        store.get_identity(project, identity.id)
        store.list_identities(project)
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", record)
    for statement in statements:
        if "LIMIT" in statement.upper():
            continue
        # A project predicate alone still scans all of its identities. An unlimited
        # read must name every column of the table's primary key with equality.
        table = re.search(r"\bFROM (\w+)\b", statement, re.IGNORECASE)
        assert table is not None, statement
        table_name = table.group(1)
        keys = (
            ("workspace_id", "project_id", "id")
            if table_name == "project_identities"
            else ("workspace_id", "id")
        )
        where = statement.upper().split("WHERE", 1)[-1]
        assert all(
            re.search(rf"\b{table_name}\.{key}\s*=\s*", where, re.IGNORECASE) for key in keys
        ), statement
    assert statements


@pytest.fixture(autouse=True)
def _default_workspace() -> Iterator[None]:
    with workspace_scope(0):
        yield

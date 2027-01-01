"""The Factory identity store: a project's roles, its Lead, and their session overrides."""

from __future__ import annotations

import json
import os
import re
import uuid
from functools import partial
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import (
    SqlProjectIdentity,
    SqlProjectShare,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.envelope_rows import flush_envelope_rows
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import identity_store, redaction
from omnigent.factory.identity_store import (
    IDENTITY_MAX_COUNT,
    LEAD_IDENTITY_UUID,
    LEAD_NAME,
    OWNER_ONLY_OVERRIDE_KEYS,
    SESSION_OVERRIDE_KEYS,
    SqlAlchemyProjectIdentityStore,
)
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.stores.project_store.access import LEVEL_MANAGE
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements

OWNER = "owner@example.com"
MANAGER = "manager@example.com"
# Owner-only because they pick the host, checkout and MCP credentials that run as the owner.
PLACEMENT_AND_TOOL_OVERRIDES: dict[str, Any] = {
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
    "auto_compact_window": 180_000,
}


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyProjectIdentityStore:
    return SqlAlchemyProjectIdentityStore(db_uri)


@pytest.fixture
def project(db_uri: str) -> str:
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "Board", OWNER)
    return project_id


@pytest.fixture
def managed_project(db_uri: str, store: SqlAlchemyProjectIdentityStore) -> str:
    """A Factory project where MANAGER holds a stored MANAGE share, as sharing stores it."""
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "Managed", OWNER)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=OWNER, changes={"enabled": True}
    )
    with store._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlProjectShare).values(
                workspace_id=current_workspace_id(),
                project_id=project_id,
                user_id=MANAGER,
                level=LEVEL_MANAGE,
                created_at=0,
                created_by=OWNER,
            )
        )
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
    managed = store.update_identity(
        project, lead.id, actor_user_id=MANAGER, instructions="Ship weekly."
    )
    assert managed is not None and managed.instructions == "Ship weekly."
    # Agents cannot edit the Lead, which remains the owner's opt-in witness.
    _refused(
        ErrorCode.FORBIDDEN,
        store.update_identity,
        project,
        lead.id,
        actor_user_id=OWNER,
        by_agent=True,
        instructions="Take over.",
    )
    _refused(ErrorCode.CONFLICT, store.delete_identity, project, lead.id, actor_user_id=MANAGER)
    _refused(ErrorCode.CONFLICT, store.delete_identity, project, lead.id, actor_user_id=OWNER)
    assert store.get_identity(project, lead.id) == managed
    _refused(ErrorCode.FORBIDDEN, store.get_lead, project, actor_user_id=MANAGER)
    assert store.get_lead(project, actor_user_id=OWNER).instructions == "Ship weekly."
    _refused(ErrorCode.NOT_FOUND, store.get_lead, uuid.uuid4().hex, actor_user_id=OWNER)


@pytest.mark.parametrize("include_lead", [False, True])
@pytest.mark.parametrize("exclude_self", [False, True])
def test_other_names_bounds_the_query_and_decryption_without_negative_filters(
    store: SqlAlchemyProjectIdentityStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    include_lead: bool,
    exclude_self: bool,
) -> None:
    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    # Include excess rows to exercise the bound even for projects already over the cap.
    rows = [
        SqlProjectIdentity(
            project_id=project,
            id=f"{index + 2:032x}",
            name=f"Role {index}",
            instructions="",
            created_at=0,
        )
        for index in range(IDENTITY_MAX_COUNT + 3)
    ]
    if include_lead:
        rows.append(
            SqlProjectIdentity(
                project_id=project,
                id=LEAD_IDENTITY_UUID,
                name=LEAD_NAME,
                instructions="",
                created_at=0,
            )
        )
    with store._session("seed_identity_names") as session:
        session.add_all(rows)
        flush_envelope_rows(session)
    cipher.calls.clear()
    limits: list[int] = []

    def record_limit(
        _conn: Any, _cursor: Any, statement: str, _parameters: Any, context: Any, _many: bool
    ) -> None:
        if not statement.lstrip().upper().startswith("SELECT"):
            return
        assert context.compiled is not None
        limit = context.compiled.statement._limit_clause
        limits.append(context.compiled_parameters[0][context.compiled.bind_names[limit]])

    sa.event.listen(store._engine, "before_cursor_execute", record_limit)
    try:
        with recorded_statements(engines=[store._engine]) as statements:
            with store._session("test_other_names") as session:
                names = store._other_names(
                    session, project, exclude_id=f"{2:032x}" if exclude_self else None
                )
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", record_limit)
    assert names == {f"role {index}" for index in range(int(exclude_self), IDENTITY_MAX_COUNT + 1)}
    assert cipher.calls == [("decrypt", 0, IDENTITY_MAX_COUNT + 1)]
    assert limits == [22]
    queries = [statement for statement in statements if statement.startswith("SELECT")]
    assert len(queries) == 1
    statement = queries[0]
    assert "!=" not in statement and "<>" not in statement and "NOT IN" not in statement
    assert "project_identities.workspace_id =" in statement
    assert "project_identities.project_id =" in statement
    assert "ORDER BY project_identities.id" in statement
    if store._engine.dialect.name == "mysql":
        assert "FROM project_identities FORCE INDEX (PRIMARY)" in statement
        print(f"Recorded MySQL identity-name query: {statement}; limit={limits[0]}")


@pytest.mark.parametrize(
    "overrides",
    [
        {"icon": "x"},
        {"agent_id": uuid.uuid4().hex},
        {"factory": {}},
        {"model": ""},
        {"use_worktree": "yes"},
        {"terminal_launch_args": "--verbose"},
        {"terminal_launch_args": None},
        {"terminal_launch_args": ["--verbose"]},
        {"cost_control": None},
        {"permission_mode": "bypassPermissions"},
        {"mcp_services": os.urandom(5_000).hex()},
    ],
)
def test_override_validator_refuses_invalid_values(overrides: dict[str, Any]) -> None:
    _refused(ErrorCode.INVALID_INPUT, identity_store._overrides, overrides)


def test_session_overrides_are_allowlisted_and_owner_only_keys_stay_with_the_owner(
    store: SqlAlchemyProjectIdentityStore, project: str, db_uri: str
) -> None:
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": True}
    )
    safe = {"permission_mode": "plan", "terminal_launch_args": []}
    existing = store.create_identity(
        project, actor_user_id=OWNER, name="Empty arguments", session_overrides=safe
    )
    assert existing.session_overrides == safe
    overrides = {"permission_mode": "plan", "terminal_launch_args": ["--verbose"]}
    _refused(
        ErrorCode.INVALID_INPUT,
        store.create_identity,
        project,
        actor_user_id=OWNER,
        name="Nonempty arguments",
        session_overrides=overrides,
    )
    assert [
        identity for identity in store.list_identities(project).items if not identity.is_lead
    ] == [existing]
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
        agent_id=uuid.uuid4().hex,
    )
    identity = store.create_identity(
        project,
        actor_user_id=OWNER,
        name="Runner",
        agent_id=uuid.uuid4().hex,
        session_overrides={"permission_mode": "plan", "model": "m1"},
    )
    kept = {"permission_mode": "plan"}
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
    preserved = store.update_identity(
        project, identity.id, actor_user_id=MANAGER, session_overrides={"model": "m2"}
    )
    assert preserved is not None and preserved.session_overrides == {**kept, "model": "m2"}
    large = store.update_identity(
        project,
        identity.id,
        actor_user_id=OWNER,
        session_overrides={"mcp_services": "x" * 4096},
    )
    assert large is not None
    _refused(
        ErrorCode.INVALID_INPUT,
        store.update_identity,
        project,
        identity.id,
        actor_user_id=MANAGER,
        name="Changed",
        session_overrides={"model": "m" * 4096},
    )
    assert store.get_identity(project, identity.id) == large
    cleared = store.update_identity(
        project, identity.id, actor_user_id=OWNER, session_overrides={}
    )
    assert cleared is not None and cleared.session_overrides == {}


def test_only_tuning_overrides_are_open_to_managers() -> None:
    assert set(MANAGER_OVERRIDES) == SESSION_OVERRIDE_KEYS - OWNER_ONLY_OVERRIDE_KEYS
    assert set(PLACEMENT_AND_TOOL_OVERRIDES) == OWNER_ONLY_OVERRIDE_KEYS


@pytest.mark.parametrize(("key", "value"), sorted(PLACEMENT_AND_TOOL_OVERRIDES.items()))
def test_a_manager_cant_set_placement_or_tool_overrides(
    store: SqlAlchemyProjectIdentityStore, managed_project: str, key: str, value: Any
) -> None:
    project = managed_project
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
    # Hidden owner choices survive replacement of the Manager's editable overlay.
    preserved = store.update_identity(
        project, placed.id, actor_user_id=MANAGER, session_overrides={}
    )
    assert preserved is not None and preserved.session_overrides == {key: value}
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


@pytest.mark.parametrize(("key", "value"), sorted(PLACEMENT_AND_TOOL_OVERRIDES.items()))
def test_a_team_projects_manager_in_person_sets_keeps_and_clears_owner_only_overrides(
    store: SqlAlchemyProjectIdentityStore, managed_project: str, key: str, value: Any
) -> None:
    """With the creator's controls a Manager in person sets an owner-only key and the
    agent, keeps a key the edit leaves out and clears one it names as null. Without
    them, or as an agent, the same null is a change the store refuses."""
    project, agent_id = managed_project, uuid.uuid4().hex
    creator = partial(store.update_identity, project, actor_user_id=MANAGER, creator_controls=True)
    role = store.create_identity(
        project,
        actor_user_id=MANAGER,
        name="Runner",
        session_overrides={key: value},
        agent_id=agent_id,
        creator_controls=True,
    )
    assert (role.session_overrides, role.agent_id) == ({key: value}, agent_id)
    kept = creator(role.id, session_overrides={"model": "m1"})
    assert kept is not None and kept.session_overrides == {key: value, "model": "m1"}
    for refused in (
        {"actor_user_id": MANAGER},
        {"actor_user_id": MANAGER, "by_agent": True, "creator_controls": True},
        {"actor_user_id": OWNER, "by_agent": True, "creator_controls": True},
    ):
        for change in ({"session_overrides": {key: None}}, {"agent_id": None}):
            _refused(
                ErrorCode.FORBIDDEN, store.update_identity, project, role.id, **change, **refused
            )
    assert store.get_identity(project, role.id) == kept
    cleared = creator(role.id, session_overrides={key: None, "model": "m1"}, agent_id=None)
    assert cleared is not None and (cleared.session_overrides, cleared.agent_id) == (
        {"model": "m1"},
        None,
    )
    _refused(
        ErrorCode.FORBIDDEN,
        store.create_identity,
        project,
        actor_user_id=MANAGER,
        name="Agent's",
        session_overrides={key: value},
        created_by_session_id=uuid.uuid4().hex,
        creator_controls=True,
    )
    # The owner's null clears a key too, a null on create stores none, and only owner-only
    # keys take a null: the rest inherit by omission.
    owned = store.create_identity(
        project, actor_user_id=OWNER, name="Owned", session_overrides={key: None}
    )
    assert owned.session_overrides == {}
    store.update_identity(project, owned.id, actor_user_id=OWNER, session_overrides={key: value})
    nulled = store.update_identity(
        project, owned.id, actor_user_id=OWNER, session_overrides={key: None}
    )
    assert nulled is not None and nulled.session_overrides == {}
    _refused(
        ErrorCode.INVALID_INPUT,
        store.update_identity,
        project,
        owned.id,
        actor_user_id=OWNER,
        session_overrides={"model": None},
    )


def test_a_managers_update_checked_before_the_owners_change_changes_nothing(
    store: SqlAlchemyProjectIdentityStore, managed_project: str
) -> None:
    """A Manager's write checked against overrides the owner has since changed is a
    conflict that saves nothing; checked against the current ones, it saves."""
    project = managed_project
    role = store.create_identity(
        project, actor_user_id=OWNER, name="Runner", session_overrides={"harness": "claude-native"}
    )
    checked = store.get_identity(project, role.id).session_overrides
    owners = {"harness": "codex-native", "permission_mode": "read-only"}
    changed = store.update_identity(
        project, role.id, actor_user_id=OWNER, session_overrides=owners
    )
    assert changed is not None and changed.session_overrides == owners
    manager = partial(
        store.update_identity,
        project,
        role.id,
        actor_user_id=MANAGER,
        creator_controls=True,
        session_overrides={"permission_mode": "plan"},
    )
    _refused(ErrorCode.CONFLICT, manager, validated_overrides=checked)
    assert store.get_identity(project, role.id) == changed
    saved = manager(validated_overrides=changed.session_overrides)
    assert saved is not None and saved.session_overrides == {**owners, "permission_mode": "plan"}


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
    store: SqlAlchemyProjectIdentityStore, managed_project: str
) -> None:
    project = managed_project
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


@pytest.mark.parametrize("factory_on", [False, True], ids=["owner-in-person", "agent-lifecycle"])
def test_identity_actor_authority_grid(
    store: SqlAlchemyProjectIdentityStore, project: str, db_uri: str, factory_on: bool
) -> None:
    """Store entry points distinguish people, agents, anonymous callers and local owners."""
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    if factory_on:
        settings.update(project, actor_user_id=OWNER, changes={"enabled": True})
    create = partial(store.create_identity, project)
    update = partial(store.update_identity, project)
    delete = partial(store.delete_identity, project)
    agent_session = uuid.uuid4().hex
    if not factory_on:
        for actor, name, overrides, creator in (
            (None, "Anon", {}, None),
            (OWNER, "Picked", {"harness": "codex"}, agent_session),
        ):
            _refused(
                ErrorCode.FORBIDDEN,
                create,
                actor_user_id=actor,
                name=name,
                session_overrides=overrides,
                created_by_session_id=creator,
            )
    made = create(actor_user_id=OWNER, name="Helper", created_by_session_id=agent_session)
    if factory_on:
        owned = create(actor_user_id=OWNER, name="Owner's")
        assert made.created_by_session_id == agent_session
        # Agents edit unprotected roles whoever created them.
        for identity_id in (made.id, owned.id):
            edited = update(identity_id, actor_user_id=OWNER, by_agent=True, instructions="Help.")
            assert edited is not None and edited.instructions == "Help."
        for identity_id in (owned.id, made.id):
            _refused(ErrorCode.FORBIDDEN, delete, identity_id, actor_user_id=OWNER, by_agent=True)
        _refused(ErrorCode.FORBIDDEN, delete, made.id, actor_user_id=None)
        assert delete(made.id, actor_user_id=MANAGER)
        assert not delete(made.id, actor_user_id=OWNER)
        _refused(
            ErrorCode.INVALID_INPUT,
            create,
            actor_user_id=OWNER,
            name="Bad",
            created_by_session_id="not-a-session",
        )
    else:
        for actor, changes in (
            (OWNER, {"by_agent": True, "session_overrides": {"permission_mode": "plan"}}),
            (None, {"name": "X"}),
        ):
            _refused(ErrorCode.FORBIDDEN, update, made.id, actor_user_id=actor, **changes)
        solo = uuid.uuid4().hex
        SqlAlchemyProjectStore(db_uri).create(solo, "Solo", None)
        assert store.create_identity(
            solo, actor_user_id=None, name="Solo", session_overrides={"harness": "codex"}
        )
        settings.update(project, actor_user_id=OWNER, changes={"enabled": True})
        lead = store.get_lead(project, actor_user_id=OWNER)
        assert store.get_identity(project, identity_store.LEAD_IDENTITY_ID) == lead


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
            batch_limits.append(
                context.compiled_parameters[0][context.compiled.bind_names[limit]]
                if limit is not None
                else None
            )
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
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    sa.event.listen(store._engine, "before_cursor_execute", record)
    try:
        store.get_lead(project, actor_user_id=OWNER)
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


@pytest.mark.parametrize("by_agent", [False, True])
def test_agent_reference_is_owner_only_and_independent_of_the_overlay(
    store: SqlAlchemyProjectIdentityStore, project: str, by_agent: bool, db_uri: str
) -> None:
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": True}
    )
    agent_id = uuid.uuid4().hex
    role = store.create_identity(
        project,
        actor_user_id=OWNER,
        name="Builder",
        created_by_session_id=uuid.uuid4().hex,
    )
    role = store.update_identity(project, role.id, actor_user_id=OWNER, agent_id=agent_id)
    assert role is not None and role.agent_id == agent_id and role.session_overrides == {}
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProjectIdentity)
            .where(SqlProjectIdentity.project_id == project, SqlProjectIdentity.id == role.id)
            .values(
                agent_id=None,
                session_overrides=json.dumps(
                    {"agent_id": agent_id, "permission_mode": "bypassPermissions"}
                ),
            )
        )
    legacy = store.get_identity(project, role.id)
    assert legacy is not None and legacy.agent_id == agent_id
    actor = OWNER if by_agent else MANAGER
    changed = store.update_identity(
        project,
        role.id,
        actor_user_id=actor,
        by_agent=by_agent,
        session_overrides={"model": "m2"},
    )
    assert changed is not None and changed.agent_id == agent_id
    assert changed.session_overrides == {"model": "m2", "permission_mode": "bypassPermissions"}
    _refused(
        ErrorCode.INVALID_INPUT,
        store.update_identity,
        project,
        role.id,
        actor_user_id=OWNER,
        session_overrides={"permission_mode": "bypassPermissions"},
    )
    for reference in (None, agent_id, uuid.uuid4().hex):
        _refused(
            ErrorCode.FORBIDDEN,
            store.update_identity,
            project,
            role.id,
            actor_user_id=actor,
            by_agent=by_agent,
            agent_id=reference,
        )
    _refused(
        ErrorCode.FORBIDDEN,
        store.create_identity,
        project,
        actor_user_id=actor,
        name="Another",
        agent_id=agent_id,
        created_by_session_id=uuid.uuid4().hex if by_agent else None,
    )
    cleared = store.update_identity(project, role.id, actor_user_id=OWNER, agent_id=None)
    assert cleared is not None and cleared.agent_id is None
    assert cleared.session_overrides == {"model": "m2", "permission_mode": "bypassPermissions"}
    restored = store.update_identity(project, role.id, actor_user_id=OWNER, agent_id=agent_id)
    assert restored is not None and restored.agent_id == agent_id
    for invalid in ("", "not-an-id", 123):
        _refused(
            ErrorCode.INVALID_INPUT,
            store.update_identity,
            project,
            role.id,
            actor_user_id=OWNER,
            agent_id=invalid,
        )
    for reference in (agent_id, None):
        _refused(
            ErrorCode.FORBIDDEN,
            store.update_identity,
            project,
            role.id,
            actor_user_id=actor,
            by_agent=by_agent,
            session_overrides={"agent_id": reference},
        )
        legacy = store.update_identity(
            project, role.id, actor_user_id=OWNER, session_overrides={"agent_id": reference}
        )
        assert legacy is not None and legacy.agent_id == reference
        assert legacy.session_overrides == {}
        explicit = store.update_identity(
            project,
            role.id,
            actor_user_id=OWNER,
            agent_id=reference,
            session_overrides={"agent_id": uuid.uuid4().hex},
        )
        assert explicit is not None and explicit.agent_id == reference
        assert explicit.session_overrides == {}


@pytest.mark.parametrize("by_agent", [False, True])
@pytest.mark.parametrize("scan_fails", [False, True])
def test_identity_text_is_scanned_only_for_agent_writes(
    store: SqlAlchemyProjectIdentityStore,
    project: str,
    db_uri: str,
    by_agent: bool,
    scan_fails: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": True}
    )
    caplog.set_level("INFO", logger=redaction.__name__)
    secret = "gh" + "p_" + "Example0123456789abcdef"
    if scan_fails:

        def broken_scan(_text: str):
            raise RuntimeError(f"scanner unavailable: {secret}")

        monkeypatch.setattr(redaction, "redact_log_text_with_hits", broken_scan)
    name, instructions = f"Role {secret}", f"Use {secret}"
    session_id = uuid.uuid4().hex if by_agent else None
    created = store.create_identity(
        project,
        actor_user_id=OWNER,
        name=name,
        instructions=instructions,
        created_by_session_id=session_id,
    )
    expected_name = "[REDACTED]" if scan_fails else "Role [REDACTED]"
    expected_instructions = "[REDACTED]" if scan_fails else "Use [REDACTED]"
    assert (created.name, created.instructions) == (
        (expected_name, expected_instructions) if by_agent else (name, instructions)
    )
    caplog.clear()
    updated = store.update_identity(
        project,
        created.id,
        actor_user_id=OWNER,
        by_agent=by_agent,
        name=name.replace("Role", "Changed"),
        instructions=instructions.replace("Use", "Rotate"),
    )
    assert updated is not None
    assert (updated.name, updated.instructions) == (
        (expected_name.replace("Role", "Changed"), expected_instructions.replace("Use", "Rotate"))
        if by_agent
        else (name.replace("Role", "Changed"), instructions.replace("Use", "Rotate"))
    )
    assert store.get_identity(project, created.id) == updated
    audits = [
        record.args[1]
        for record in caplog.records
        if record.getMessage().startswith("Stored redacted Factory text")
    ]
    rule = "scan_failed" if scan_fails else "github_token"
    assert audits == (
        [
            [
                {"field": "identity.name", "rules": [rule]},
                {"field": "identity.instructions", "rules": [rule]},
            ]
        ]
        if by_agent
        else []
    )
    assert secret not in caplog.text
    if by_agent:
        assert secret not in repr(updated)
        if scan_fails:
            assert "RuntimeError" in caplog.text
        else:
            caplog.clear()
            for field, value in (("name", "token=x " * 7), ("instructions", "token=x " * 800)):
                _refused(
                    ErrorCode.INVALID_INPUT,
                    store.update_identity,
                    project,
                    created.id,
                    actor_user_id=OWNER,
                    by_agent=True,
                    **{field: value},
                )
            assert store.get_identity(project, created.id) == updated
            assert not any("Stored redacted" in record.getMessage() for record in caplog.records)

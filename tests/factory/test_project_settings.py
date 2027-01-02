"""A project's Factory settings in ``projects.config.factory``, and the owner's opt-in."""

from __future__ import annotations

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from sqlalchemy.orm import Session

from omnigent.db.account_authority import account_checks_scope
from omnigent.db.db_models import (
    SqlProject,
    SqlProjectIdentity,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, set_envelope_cipher
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import identity_store, project_settings, redaction, ticket_store
from omnigent.factory.helper_limit import (
    MAX_CONCURRENT_HELPERS_CEILING,
    MAX_CONCURRENT_HELPERS_SETTING,
    max_concurrent_helpers,
)
from omnigent.factory.identity_store import (
    EXTRA_REVIEWERS_SETTING,
    LEAD_IDENTITY_UUID,
    REVIEWER_CHOICE_OPEN_SETTING,
    REVIEWER_SETTING,
    SqlAlchemyProjectIdentityStore,
)
from omnigent.factory.project_settings import (
    MAX_BOARD_READERS,
    NON_OWNER_SETTINGS,
    PROJECT_MANDATE_MAX_BYTES,
    SETTINGS_KEYS,
    SqlAlchemyFactorySettingsStore,
    factory_settings,
    factory_turned_on,
)
from omnigent.factory.stages import default_stages, project_stages
from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore
from omnigent.stores.project_store.access import (
    GRANTABLE_LEVELS,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_READ,
)
from omnigent.stores.project_store.factory_seal import clear_opened_settings_cache
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore, encode_config
from tests.db.test_envelope import _XorCipher

OWNER = "owner@example.com"
MANAGER = "manager@example.com"
OWNER_ACTOR = EventActor(user_id=OWNER)
EDITOR = EventActor(user_id="editor@example.com", session_id=uuid.uuid4().hex)
# What an older server stored for a commenter; no longer a project level.
LEGACY_COMMENT_LEVEL = 5


@pytest.fixture
def projects(db_uri: str) -> SqlAlchemyProjectStore:
    return SqlAlchemyProjectStore(db_uri)


@pytest.fixture
def settings(db_uri: str) -> SqlAlchemyFactorySettingsStore:
    return SqlAlchemyFactorySettingsStore(db_uri)


@pytest.fixture
def tickets(db_uri: str) -> SqlAlchemyProjectTicketStore:
    return SqlAlchemyProjectTicketStore(db_uri)


def _stages(*ids: str) -> dict[str, object]:
    names = {stage.id: stage.name for stage in default_stages().stages}
    return {"stages": [{"id": stage_id, "name": names[stage_id]} for stage_id in ids]}


def _ticket(tickets: SqlAlchemyProjectTicketStore, project_id: str, stage: str) -> str:
    return tickets.create_ticket(
        project_id, title=stage, description="", stage_id=stage, actor=OWNER_ACTOR
    ).id


def _tickets_in(tickets: SqlAlchemyProjectTicketStore, project_id: str, stage: str) -> list[str]:
    return sorted(ticket.id for ticket in tickets.list_tickets(project_id, stage_id=stage).items)


def test_home_space_mismatch_preserves_the_stored_link(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    settings.update(project_id, actor_user_id=OWNER, changes={"home_space_id": "ops_2"})
    conflict = None
    try:
        settings.update(
            project_id,
            actor_user_id=OWNER,
            changes={"home_space_id": None},
            expected_home_space_id="overview_1",
        )
    except OmnigentError as error:
        conflict = error
    stored = projects.get(project_id, user_id=OWNER)
    assert stored is not None
    assert factory_settings(stored.config).get("home_space_id") == "ops_2"
    assert conflict is not None and conflict.code == ErrorCode.CONFLICT
    assert conflict.details == {"home_space_id": "ops_2"}


def test_a_ticket_with_a_full_history_still_moves_when_its_stage_is_removed(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    tickets: SqlAlchemyProjectTicketStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ticket with a full history still moves when its stage is removed."""
    monkeypatch.setattr(ticket_store, "TICKET_EVENT_CAP", 4)
    monkeypatch.setattr(ticket_store, "STAGE_MOVE_RESERVE", 2)
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    busy, full = _ticket(tickets, project_id, "review"), _ticket(tickets, project_id, "review")
    tickets.append_event(project_id, busy, kind="comment", payload={}, actor=OWNER_ACTOR)
    for stage in ("in_progress", "done", "review"):
        tickets.update_ticket(project_id, full, actor=OWNER_ACTOR, stage_id=stage)
    settings.update_stages(
        project_id, actor=OWNER_ACTOR, document=_stages("open", "done"), moves={"review": "done"}
    )
    # The busy ticket uses the reserve; the full one moves without an event.
    assert _tickets_in(tickets, project_id, "done") == sorted([busy, full])
    event = tickets.latest_event(project_id, busy, "updated")
    assert event is not None and event.payload["reason"] == "stage_removed"
    moved = tickets.get_ticket(project_id, full)
    assert moved is not None and moved.next_event_position == 4
    assert moved.latest_update == "Moved to Done (stage removed)"


def test_generic_config_writes_keep_the_factory_namespace(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore, db_uri: str
) -> None:
    """The project store ignores a client's ``factory`` key and keeps the stored one."""
    project_id = uuid.uuid4().hex
    created = projects.create(
        project_id, "Board", OWNER, config={"model": "m1", "factory": {"enabled": True}}
    )
    assert created.config == {"model": "m1"}
    settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True, "mandate": "M"})
    replaced = projects.update(
        project_id,
        user_id=OWNER,
        config={"model": "m2", "factory": {"enabled": False, "mandate": "stale"}},
    )
    # Turning Factory on first also opens the Lead's one choice of reviewers.
    stored = {"enabled": True, "mandate": "M", REVIEWER_CHOICE_OPEN_SETTING: True}
    assert replaced is not None and replaced.config == {"model": "m2", "factory": stored}
    cleared = projects.update(project_id, user_id=OWNER, config={})
    assert cleared is not None and cleared.config == {"factory": stored}
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    from threading import Event

    import sqlalchemy as sa
    from sqlalchemy.orm import Session

    from omnigent.db.db_models import SqlProject
    from omnigent.db.utils import get_or_create_engine
    from omnigent.stores.project_store.sqlalchemy_store import encode_config

    engine = get_or_create_engine(db_uri)
    if engine.dialect.name == "postgresql":
        reading = Event()
        selects = []

        def before_read(_conn, _cursor, statement, *_args):
            if "FROM projects" in statement:
                selects.append(statement)
                reading.set()

        with Session(engine) as writer:
            row = writer.get(SqlProject, (0, project_id), with_for_update=True)
            assert row is not None
            row.config = encode_config({"factory": {"enabled": True, "mandate": "New mandate"}})
            writer.flush()
            sa.event.listen(engine, "before_cursor_execute", before_read)
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(
                        copy_context().run,
                        projects.update,
                        project_id,
                        user_id=OWNER,
                        config={"model": "m3"},
                    )
                    try:
                        assert reading.wait(timeout=5)
                        assert "FOR UPDATE" in selects[0]
                    finally:
                        writer.commit()
                    concurrent = pending.result(timeout=5)
                assert concurrent is not None
                assert concurrent.config == {
                    "model": "m3",
                    "factory": {"enabled": True, "mandate": "New mandate"},
                }
            finally:
                sa.event.remove(engine, "before_cursor_execute", before_read)

    # A project that never turned Factory on behaves as before.
    plain = uuid.uuid4().hex
    projects.create(plain, "Plain", OWNER, config={"model": "m1"})
    plain_cleared = projects.update(plain, user_id=OWNER, config={})
    assert plain_cleared is not None and plain_cleared.config == {}


def test_identity_settings_name_the_projects_identities_and_stay_bounded(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore, db_uri: str
) -> None:
    """Identity settings name the projects identities and stay bounded."""
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    role = identities.create_identity(project_id, actor_user_id=OWNER, name="Docs")
    retired = {"retired_at": 1, "reason": "Done"}

    def refused(code: str, **changes: object) -> None:
        with pytest.raises(OmnigentError) as caught:
            settings.update(project_id, actor_user_id=OWNER, changes=changes)
        assert caught.value.code == code, changes

    refused(ErrorCode.INVALID_INPUT, router_identity="x")
    refused(ErrorCode.INVALID_INPUT, retired_roles={role.id: {"retired_at": 1}})
    refused(ErrorCode.INVALID_INPUT, retired_roles={role.id: {**retired, "reason": "x" * 201}})
    refused(ErrorCode.INVALID_INPUT, retired_roles={uuid.uuid4().hex: retired for _ in range(21)})
    refused(ErrorCode.INVALID_INPUT, retired_roles={LEAD_IDENTITY_UUID: retired})
    refused(ErrorCode.NOT_FOUND, router_identity=uuid.uuid4().hex)
    refused(ErrorCode.NOT_FOUND, retired_roles={uuid.uuid4().hex: retired})

    # Retiring requires a known Manager level; the current router stays.
    for actor, level in (
        (MANAGER, None),
        (MANAGER, LEVEL_READ),
        (MANAGER, LEVEL_EDIT),
        (None, LEVEL_MANAGE),
    ):
        with pytest.raises(OmnigentError) as caught:
            settings.set_retired(
                project_id, role.id, actor_user_id=actor, retirement=retired, actor_level=level
            )
        assert caught.value.code == ErrorCode.FORBIDDEN
    settings.update(project_id, actor_user_id=OWNER, changes={"router_identity": role.id})
    with pytest.raises(OmnigentError) as caught:
        settings.set_retired(project_id, role.id, actor_user_id=OWNER, retirement=retired)
    assert caught.value.code == ErrorCode.CONFLICT
    settings.update(project_id, actor_user_id=OWNER, changes={"router_identity": None})
    project = settings.set_retired(
        project_id, role.id, actor_user_id=MANAGER, retirement=retired, actor_level=LEVEL_MANAGE
    )
    assert project is not None and project.config["factory"]["retired_roles"] == {role.id: retired}
    refused(ErrorCode.INVALID_INPUT, router_identity=role.id)

    assert identities.identity_exists(project_id, role.id)  # Retirement keeps the row.
    assert not identities.identity_exists(uuid.uuid4().hex, role.id)

    # Deleting an identity drops the settings that name it.
    other = identities.create_identity(project_id, actor_user_id=OWNER, name="Ops")
    settings.update(project_id, actor_user_id=OWNER, changes={"router_identity": other.id})
    for identity_id in (role.id, other.id):
        assert identities.delete_identity(project_id, identity_id, actor_user_id=OWNER)
        assert not identities.identity_exists(project_id, identity_id)
    stored = projects.get(project_id, user_id=OWNER)
    assert stored is not None and stored.config["factory"] == {
        "enabled": True,
        REVIEWER_CHOICE_OPEN_SETTING: True,
    }


def test_a_retired_identity_keeps_its_name_and_slot_and_needs_room_to_be_recorded(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retired identity keeps its name and slot and needs room to be recorded."""
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    docs = identities.create_identity(project_id, actor_user_id=OWNER, name="Docs")
    ops = identities.create_identity(project_id, actor_user_id=OWNER, name="Ops")
    retired = {"retired_at": 1, "reason": "Done"}
    settings.set_retired(project_id, docs.id, actor_user_id=OWNER, retirement=retired)

    # Its name stays taken until it's renamed or deleted.
    for call in (
        lambda: identities.create_identity(project_id, actor_user_id=OWNER, name="docs"),
        lambda: identities.update_identity(project_id, ops.id, actor_user_id=OWNER, name="DOCS"),
    ):
        with pytest.raises(OmnigentError) as caught:
            call()
        assert caught.value.code == ErrorCode.ALREADY_EXISTS
    identities.update_identity(project_id, docs.id, actor_user_id=OWNER, name="Old docs")
    identities.create_identity(project_id, actor_user_id=OWNER, name="Docs")

    # It holds its slot, and the refusal says how to free one.
    monkeypatch.setattr(identity_store, "IDENTITY_MAX_COUNT", 3)
    with pytest.raises(OmnigentError) as caught:
        identities.create_identity(project_id, actor_user_id=OWNER, name="Fourth")
    assert caught.value.code == ErrorCode.INVALID_INPUT
    assert "retired ones included" in caught.value.message
    assert "delete" in caught.value.message
    assert identities.delete_identity(project_id, docs.id, actor_user_id=OWNER)
    fourth = identities.create_identity(project_id, actor_user_id=OWNER, name="Fourth")

    # A config with no room left refuses the retirement and says what to do.
    filler = 1_000
    projects.update(project_id, user_id=OWNER, config={"notes": "x" * filler})
    stored = projects.get(project_id, user_id=OWNER)
    assert stored is not None
    room = 40
    filler += 64 * 1024 - room - len(json.dumps(stored.config, separators=(",", ":")))
    projects.update(project_id, user_id=OWNER, config={"notes": "x" * filler})
    with pytest.raises(OmnigentError) as caught:
        settings.set_retired(project_id, fourth.id, actor_user_id=OWNER, retirement=retired)
    assert caught.value.code == ErrorCode.INVALID_INPUT
    assert caught.value.message.startswith("Not enough room to record this retirement")
    assert "shorten the reason or delete an old retired identity" in caught.value.message


def test_a_full_config_refuses_a_mandate_or_stage_edit_and_names_what_to_shorten(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    """A full config refuses a mandate or stage edit and names what to shorten."""
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    # The project's own config leaves only a little room.
    filler = 1_000
    projects.update(project_id, user_id=OWNER, config={"notes": "x" * filler})
    stored = projects.get(project_id, user_id=OWNER)
    assert stored is not None
    filler += 64 * 1024 - 100 - len(json.dumps(stored.config, separators=(",", ":")))
    projects.update(project_id, user_id=OWNER, config={"notes": "x" * filler})

    for edit, saving, shorten in (
        (
            lambda: settings.update(
                project_id, actor_user_id=OWNER, changes={"mandate": "Ship it. " * 40}
            ),
            "the mandate",
            "it or the stages",
        ),
        (
            lambda: settings.update_stages(
                project_id,
                actor=OWNER_ACTOR,
                document=_stages("open", "in_progress", "review", "done"),
                moves={},
            ),
            "these stages",
            "them or the mandate",
        ),
    ):
        with pytest.raises(OmnigentError) as caught:
            edit()
        assert caught.value.code == ErrorCode.INVALID_INPUT
        assert caught.value.message == (
            f"Not enough room to save {saving}: shorten {shorten}, "
            "or delete an old retired identity"
        )
    # Smaller settings still fit.
    assert settings.update(project_id, actor_user_id=OWNER, changes={"mandate": "Ship it."})


@pytest.mark.parametrize("enabled", [True, False])
def test_concurrent_generic_config_save_keeps_the_owners_factory_setting(
    db_uri: str,
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    if projects._engine.dialect.name == "sqlite":
        pytest.skip("SQLite's immediate transactions already serialize project writes")
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    if not enabled:
        settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})

    generic_read = threading.Event()
    owner_attempted = threading.Event()
    owner_finished = threading.Event()
    writer = threading.local()
    original_get = Session.get

    def get(session: Session, entity: Any, *args: Any, **kwargs: Any) -> Any:
        row = original_get(session, entity, *args, **kwargs)
        if entity is SqlProject and getattr(writer, "generic", False):
            generic_read.set()
            assert owner_attempted.wait(10)
            # Give the owner time to commit if the generic reader has no lock.
            # With the lock, the owner must wait until this save commits.
            owner_finished.wait(1)
        return row

    monkeypatch.setattr(Session, "get", get)

    def generic_save() -> None:
        with workspace_scope(0), account_checks_scope(False):
            writer.generic = True
            assert projects.update(project_id, user_id=OWNER, config={"model": "m2"})

    def owner_save() -> None:
        with workspace_scope(0), account_checks_scope(False):
            assert generic_read.wait(10)
            owner_attempted.set()
            try:
                assert settings.update(
                    project_id, actor_user_id=OWNER, changes={"enabled": enabled}
                )
            finally:
                owner_finished.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        generic = pool.submit(generic_save)
        owner = pool.submit(owner_save)
        generic.result(timeout=30)
        owner.result(timeout=30)

    saved = projects.get(project_id, user_id=OWNER)
    assert saved is not None
    assert saved.config == {"model": "m2", "factory": {"enabled": enabled}}
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    if enabled:
        assert identities.get_identity(project_id, LEAD_IDENTITY_UUID) is not None


def test_mandate_escaped_storage_budget() -> None:
    """A mandate within its byte limit must also fit the escaped JSON storage budget."""
    with pytest.raises(OmnigentError) as refused:
        project_settings.validate_mandate(
            "漢" * (project_settings.PROJECT_MANDATE_MAX_STORED // 6 + 1)
        )
    assert refused.value.code == ErrorCode.INVALID_INPUT


@pytest.mark.parametrize(
    ("legacy_first", "operation"),
    [(state, "router") for state in ("changed", "deleted", "list")]
    + [
        (state, operation)
        for state in ("retired_extra", "deleted_extra")
        for operation in ("router", "mandate", "retire", "restore", "delete")
    ],
)
def test_older_scalar_writes_do_not_restore_stale_extra_reviewers(
    db_uri: str,
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    legacy_first: str,
    operation: str,
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    first, second, replacement = [
        identities.create_identity(project_id, actor_user_id=OWNER, name=name).id
        for name in ("First", "Second", "Replacement")
    ]
    stored: dict[str, Any] = {
        "enabled": True,
        "reviewer_identity": first,
        "extra_reviewer_identities": {"first": first, "ids": [second]},
    }
    assert identity_store.reviewer_identities(stored) == (first, second)
    if legacy_first == "changed":
        stored["reviewer_identity"] = replacement
    elif legacy_first == "deleted":
        stored.pop("reviewer_identity")
    elif legacy_first == "list":
        stored["reviewer_identity"] = [first, second]
    elif legacy_first == "retired_extra":
        stored["retired_roles"] = {second: {"retired_at": 1, "reason": "Done"}}
    # Older servers keep unknown keys while changing or deleting the scalar.
    with settings._session("simulate_older_reviewer_write") as session:
        row = session.get(SqlProject, (current_workspace_id(), project_id))
        assert row is not None
        row.config = encode_config({"factory": stored})
        if legacy_first == "deleted_extra":
            extra = session.get(SqlProjectIdentity, (current_workspace_id(), project_id, second))
            assert extra is not None
            session.delete(extra)
    project = projects.get(project_id, user_id=OWNER)
    assert project is not None
    read = factory_settings(project.config)
    expected = (
        (replacement,)
        if legacy_first == "changed"
        else (first,)
        if legacy_first in {"retired_extra", "deleted_extra"}
        else ()
    )
    assert (
        identity_store.reviewer_identities(
            read, present=[entry.id for entry in identities.list_identities(project_id).items]
        )
        == expected
    )
    assert identity_store.reviewer_identity(read) == (expected[0] if expected else None)
    if legacy_first == "list":
        return
    if legacy_first in {"retired_extra", "deleted_extra"}:
        # Explicitly submitting an invalid reviewer is still refused.
        with pytest.raises(OmnigentError) as refused:
            settings.update(
                project_id,
                actor_user_id=OWNER,
                changes={"extra_reviewer_identities": {"first": first, "ids": [second]}},
            )
        assert refused.value.code == (
            ErrorCode.INVALID_INPUT if legacy_first == "retired_extra" else ErrorCode.NOT_FOUND
        )
    if operation in {"router", "mandate"}:
        changes = (
            {"router_identity": replacement} if operation == "router" else {"mandate": "Updated"}
        )
        settings.update(project_id, actor_user_id=OWNER, changes=changes)
    elif operation == "delete":
        identities.delete_identity(project_id, replacement, actor_user_id=OWNER)
    else:
        # Restoring the stale extra itself must not restore reviewer authority.
        target = (
            second if operation == "restore" and legacy_first == "retired_extra" else replacement
        )
        settings.set_retired(
            project_id,
            target,
            actor_user_id=OWNER,
            retirement={"retired_at": 2, "reason": "Done"} if operation == "retire" else None,
        )
    project = projects.get(project_id, user_id=OWNER)
    assert project is not None
    read = factory_settings(project.config)
    assert "extra_reviewer_identities" not in read
    if legacy_first == "retired_extra":
        settings.set_retired(project_id, second, actor_user_id=OWNER, retirement=None)
        project = projects.get(project_id, user_id=OWNER)
        assert project is not None
        assert identity_store.reviewer_identities(factory_settings(project.config)) == (first,)


@pytest.mark.parametrize("by_agent", [False, True])
@pytest.mark.parametrize("scan_fails", [False, True])
def test_stage_text_and_moved_ticket_activity_use_the_scanned_values(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    tickets: SqlAlchemyProjectTicketStore,
    by_agent: bool,
    scan_fails: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    ticket_id = _ticket(tickets, project_id, "review")
    secret = "gh" + "p_" + "Example0123456789abcdef"
    caplog.set_level("INFO", logger=redaction.__name__)
    if scan_fails:

        def broken_scan(_text: str):
            raise RuntimeError(f"scanner unavailable: {secret}")

        monkeypatch.setattr(redaction, "redact_log_text_with_hits", broken_scan)
    name, instructions = f"Stage {secret}", f"Use {secret}"
    document = {"stages": [{"id": "open", "name": name, "instructions": instructions}]}
    actor = EDITOR if by_agent else OWNER_ACTOR
    changed = settings.update_stages(
        project_id,
        actor=actor,
        actor_level=LEVEL_EDIT,
        document=document,
        moves={"review": "open"},
    )
    assert changed is not None
    expected_name = "[REDACTED]" if scan_fails else "Stage [REDACTED]"
    expected_instructions = "[REDACTED]" if scan_fails else "Use [REDACTED]"
    assert (changed.initial.name, changed.initial.instructions) == (
        (expected_name, expected_instructions) if by_agent else (name, instructions)
    )
    project = projects.get(project_id, user_id=OWNER)
    assert project is not None and project_stages(factory_settings(project.config)) == changed
    event = tickets.latest_event(project_id, ticket_id, "updated")
    moved = tickets.get_ticket(project_id, ticket_id)
    assert event is not None and moved is not None
    assert event.payload["stage"]["name"] == changed.initial.name
    assert moved.latest_update == f"Moved to {changed.initial.name} (stage removed)"
    audits = [
        record.args[1]
        for record in caplog.records
        if record.getMessage().startswith("Stored redacted Factory text")
    ]
    rule = "scan_failed" if scan_fails else "github_token"
    assert audits == (
        [
            [
                {"field": "stage:0.name", "rules": [rule]},
                {"field": "stage:0.instructions", "rules": [rule]},
            ]
        ]
        if by_agent
        else []
    )
    assert secret not in caplog.text
    if by_agent:
        assert secret not in repr((project.config, event.payload, moved))
        if scan_fails:
            assert "RuntimeError" in caplog.text
        else:
            caplog.clear()
            for field, value in (("name", "token=x " * 7), ("instructions", "token=x " * 60)):
                with pytest.raises(OmnigentError) as refused:
                    settings.update_stages(
                        project_id,
                        actor=actor,
                        actor_level=LEVEL_EDIT,
                        document={"stages": [{"id": "open", "name": "Open", field: value}]},
                        moves={},
                    )
                assert refused.value.code == ErrorCode.INVALID_INPUT
            assert projects.get(project_id, user_id=OWNER) == project
            assert tickets.get_ticket(project_id, ticket_id) == moved
            assert not any("Stored redacted" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"ids": []},
        {"first": "wrong", "ids": ["b" * 32]},
        {"first": "a" * 32, "ids": ["b" * 32] * 2},
        {"first": "a" * 32, "ids": ["a" * 32]},
        {"first": "a" * 32, "ids": [str(n) * 32 for n in range(5)]},
        {"first": "a" * 32, "ids": ["invalid"]},
        {"first": "a" * 32, "ids": "b" * 32},
    ],
)
def test_malformed_extra_reviewers_fail_closed(extra: object) -> None:
    # A valid extra reviewer is recognized; a malformed replacement grants nothing.
    stored: dict[str, Any] = {
        "reviewer_identity": "a" * 32,
        "extra_reviewer_identities": {"first": "a" * 32, "ids": ["b" * 32]},
    }
    assert identity_store.reviewer_identities(stored) == ("a" * 32, "b" * 32)
    assert identity_store.reviewer_identities(stored, present=["a" * 32]) == ("a" * 32,)
    stored["extra_reviewer_identities"] = extra
    assert identity_store.reviewer_identities(stored) == ("a" * 32,)


def test_the_owner_turns_factory_on_and_that_creates_the_lead(
    db_uri: str, projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER, config={"model": "m1"})
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    # Every setting is owner-only unless listed.
    for changes in (
        {"enabled": True},
        {"board_readers": [uuid.uuid4().hex]},
        {"mandate": "x"},
    ):
        with pytest.raises(OmnigentError) as refused:
            settings.update(project_id, actor_user_id=MANAGER, changes=changes)
        assert refused.value.code == ErrorCode.FORBIDDEN
    assert identities.get_identity(project_id, LEAD_IDENTITY_UUID) is None
    with pytest.raises(OmnigentError) as invalid:
        settings.update(project_id, actor_user_id=OWNER, changes={"enabled": "yes"})
    assert invalid.value.code == ErrorCode.INVALID_INPUT

    project = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert project is not None and factory_turned_on(settings.snapshot(project))
    assert project.config["model"] == "m1"
    lead = identities.get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None and lead.is_lead
    # The Lead remains the owner opt-in witness across disable and enable.
    with pytest.raises(OmnigentError) as conflict:
        identities.delete_identity(project_id, LEAD_IDENTITY_UUID, actor_user_id=OWNER)
    assert conflict.value.code == ErrorCode.CONFLICT
    assert factory_turned_on(settings.snapshot(project))
    off = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": False})
    assert off is not None and not factory_turned_on(settings.snapshot(off))
    settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert identities.get_identity(project_id, LEAD_IDENTITY_UUID) is not None
    assert settings.update(uuid.uuid4().hex, actor_user_id=OWNER, changes={}) is None
    assert settings.update("not-an-id", actor_user_id=OWNER, changes={}) is None
    with pytest.raises(OmnigentError) as refused_cleanup:
        settings.disable_for_cleanup(project_id, actor_user_id=MANAGER)
    assert refused_cleanup.value.code == ErrorCode.FORBIDDEN
    cleaned = settings.disable_for_cleanup(project_id, actor_user_id=OWNER)
    assert cleaned is not None and cleaned.config["factory"]["enabled"] is False
    assert cleaned.config["model"] == "m1"
    assert settings.disable_for_cleanup(project_id, actor_user_id=OWNER) == cleaned
    assert identities.get_identity(project_id, LEAD_IDENTITY_UUID) is not None
    assert settings.disable_for_cleanup(uuid.uuid4().hex, actor_user_id=OWNER) is None
    assert settings.disable_for_cleanup("not-an-id", actor_user_id=OWNER) is None


def test_factory_enable_rejects_a_stale_config_snapshot(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    """Factory enable cannot commit after its validated runtime target changes."""
    project_id = uuid.uuid4().hex
    snapshot = projects.create(project_id, "Board", OWNER, config={"host_type": "managed"})
    projects.update(project_id, user_id=OWNER, config={})

    with pytest.raises(OmnigentError) as conflict:
        settings.update(
            project_id,
            actor_user_id=OWNER,
            changes={"enabled": True},
            expected_config=snapshot.config,
        )

    assert conflict.value.code == ErrorCode.CONFLICT


def test_writes_change_only_the_keys_they_name(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    settings.update(
        project_id, actor_user_id=OWNER, changes={"enabled": True, "mandate": "Ship it."}
    )
    with pytest.raises(OmnigentError) as refused:
        settings.update(project_id, actor_user_id=OWNER, changes={"unknown_setting": True})
    assert refused.value.code == ErrorCode.INVALID_INPUT
    cleared = settings.update(project_id, actor_user_id=OWNER, changes={"mandate": None})
    assert cleared is not None and factory_settings(cleared.config) == {
        "enabled": True,
        REVIEWER_CHOICE_OPEN_SETTING: True,
    }
    # A key only another server knows can't be written here, by anyone.
    for actor in (OWNER, MANAGER):
        with pytest.raises(OmnigentError) as unknown:
            settings.update(
                project_id,
                actor_user_id=actor,
                actor_level=LEVEL_MANAGE,
                changes={"whs_node_id": "123", "mandate": "x"},
            )
        assert unknown.value.code == ErrorCode.INVALID_INPUT
    # ...but one a newer server stored survives this one's writes.
    newer = SETTINGS_KEYS | {"from_a_newer_server"}
    monkeypatch.setattr(project_settings, "SETTINGS_KEYS", newer)
    settings.update(
        project_id,
        actor_user_id=OWNER,
        changes={"enabled": True, "from_a_newer_server": {"keep": 1}},
    )
    monkeypatch.undo()
    # A listed key is open to others at its level; one unlisted key refuses the whole write.
    with pytest.raises(OmnigentError) as refused:
        settings.update(
            project_id,
            actor_user_id=MANAGER,
            actor_level=LEVEL_MANAGE,
            changes={"mandate": "x", "landing": {}},
        )
    assert refused.value.code == ErrorCode.FORBIDDEN
    edited = settings.update(
        project_id, actor_user_id=MANAGER, actor_level=LEVEL_MANAGE, changes={"mandate": "Be."}
    )
    assert edited is not None and factory_settings(edited.config) == {
        "enabled": True,
        REVIEWER_CHOICE_OPEN_SETTING: True,
        "from_a_newer_server": {"keep": 1},
        "mandate": "Be.",
    }
    removed = settings.update(
        project_id, actor_user_id=MANAGER, actor_level=LEVEL_MANAGE, changes={"mandate": None}
    )
    assert removed is not None and "mandate" not in factory_settings(removed.config)


@pytest.mark.parametrize(
    ("level", "allowed"),
    [
        (None, False),
        (LEVEL_READ, False),
        (LEGACY_COMMENT_LEVEL, False),
        (LEVEL_EDIT, False),
        (LEVEL_MANAGE, True),
    ],
)
def test_manager_settings_need_manage_from_anyone_but_the_owner(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    db_uri: str,
    level: int | None,
    allowed: bool,
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert NON_OWNER_SETTINGS == {
        "work_rules": LEVEL_MANAGE,
        "stages": LEVEL_EDIT,
        "mandate": LEVEL_MANAGE,
        "router_identity": LEVEL_MANAGE,
        REVIEWER_SETTING: LEVEL_MANAGE,
        EXTRA_REVIEWERS_SETTING: LEVEL_MANAGE,
        REVIEWER_CHOICE_OPEN_SETTING: LEVEL_MANAGE,
        "retired_roles": LEVEL_MANAGE,
        MAX_CONCURRENT_HELPERS_SETTING: LEVEL_MANAGE,
    }
    # No key needs more than MANAGE, so the owner's rights are only the owner-only keys.
    assert set(NON_OWNER_SETTINGS.values()) <= set(GRANTABLE_LEVELS)
    extra = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=OWNER, name="Extra reviewer"
    )
    for change in (
        {"mandate": "Ship it."},
        {"router_identity": LEAD_IDENTITY_UUID},
        {REVIEWER_SETTING: LEAD_IDENTITY_UUID},
        {
            EXTRA_REVIEWERS_SETTING: {
                "first": LEAD_IDENTITY_UUID,
                "ids": [extra.id],
            }
        },
        {MAX_CONCURRENT_HELPERS_SETTING: 4},
        {REVIEWER_CHOICE_OPEN_SETTING: None},
    ):
        if allowed:
            assert settings.update(
                project_id, actor_user_id=MANAGER, actor_level=level, changes=change
            )
        else:
            with pytest.raises(OmnigentError) as refused:
                settings.update(
                    project_id, actor_user_id=MANAGER, actor_level=level, changes=change
                )
            assert refused.value.code == ErrorCode.FORBIDDEN
    change = {"mandate": "Ship it."}
    # Someone without an account isn't attributable, whatever level is passed.
    for anonymous in (
        lambda: settings.update(
            project_id, actor_user_id=None, actor_level=LEVEL_MANAGE, changes=change
        ),
        lambda: settings.update_stages(
            project_id,
            actor=EventActor(),
            actor_level=LEVEL_MANAGE,
            document=_stages("open", "done"),
            moves={},
        ),
    ):
        with pytest.raises(OmnigentError) as refused:
            anonymous()
        assert refused.value.code == ErrorCode.FORBIDDEN
    # The owner needs no level, and a level never opens an owner-only key: a Manager
    # is refused each one, which the owner, checked by projects.user_id, then changes.
    assert settings.update(project_id, actor_user_id=OWNER, changes=change)
    for owner_only in (
        {"board_readers": []},
        {"enabled": True},
        {"review_stage": "review"},
        {"home_space_id": "overview_1"},
    ):
        with pytest.raises(OmnigentError) as refused:
            settings.update(
                project_id, actor_user_id=MANAGER, actor_level=LEVEL_MANAGE, changes=owner_only
            )
        assert refused.value.code == ErrorCode.FORBIDDEN
        assert settings.update(project_id, actor_user_id=OWNER, changes=owner_only)


def test_known_settings_are_checked_before_they_are_stored(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    other = uuid.uuid4().hex
    accepted = settings.update(
        project_id,
        actor_user_id=OWNER,
        changes={
            "enabled": True,
            "mandate": "a" * PROJECT_MANDATE_MAX_BYTES,
            "board_readers": [other],
            "review_stage": "code_review",
            "home_space_id": "overview_1",
        },
    )
    assert accepted is not None and factory_settings(accepted.config)["board_readers"] == [other]
    assert factory_settings(accepted.config)["review_stage"] == "code_review"
    assert factory_settings(accepted.config)["home_space_id"] == "overview_1"
    for changes in (
        {"enabled": "yes"},
        {"mandate": 7},
        # The limit counts UTF-8 bytes, not characters.
        {"mandate": "a" * (PROJECT_MANDATE_MAX_BYTES - 1) + "é"},
        # Under the byte limit, but too long once escaped for the config.
        {"mandate": "漢" * 10_000},
        {"board_readers": other},
        {"board_readers": [other.upper()]},
        {"board_readers": [other, other]},
        {"board_readers": [project_id]},
        {"board_readers": [uuid.uuid4().hex for _ in range(MAX_BOARD_READERS + 1)]},
        {"stages": default_stages().document()},
        {"review_stage": "Code Review"},
        {"review_stage": ["review"]},
        {"home_space_id": ""},
        {"home_space_id": "Bad Space"},
        {"home_space_id": ["overview_1"]},
        {MAX_CONCURRENT_HELPERS_SETTING: 0},
        {MAX_CONCURRENT_HELPERS_SETTING: MAX_CONCURRENT_HELPERS_CEILING + 1},
        {MAX_CONCURRENT_HELPERS_SETTING: True},
        {MAX_CONCURRENT_HELPERS_SETTING: "5"},
    ):
        with pytest.raises(OmnigentError) as refused:
            settings.update(project_id, actor_user_id=OWNER, changes=changes)
        assert refused.value.code == ErrorCode.INVALID_INPUT, changes
    current = projects.get(project_id, user_id=OWNER)
    assert current is not None and factory_settings(current.config) == factory_settings(
        accepted.config
    )


def test_the_helper_limit_is_stored_at_its_bounds_and_null_restores_the_default(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    for limit in (1, MAX_CONCURRENT_HELPERS_CEILING):
        stored = settings.update(
            project_id,
            actor_user_id=OWNER,
            changes={"enabled": True, MAX_CONCURRENT_HELPERS_SETTING: limit},
        )
        assert stored is not None
        assert max_concurrent_helpers(factory_settings(stored.config)) == limit
    cleared = settings.update(
        project_id, actor_user_id=OWNER, changes={MAX_CONCURRENT_HELPERS_SETTING: None}
    )
    assert cleared is not None
    assert MAX_CONCURRENT_HELPERS_SETTING not in factory_settings(cleared.config)
    assert max_concurrent_helpers(factory_settings(cleared.config)) == 10


def test_reviewers_keep_the_first_scalar_and_bind_extras_to_it(
    db_uri: str, projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    first, second, third, fourth, fifth = [
        identities.create_identity(project_id, actor_user_id=OWNER, name=name).id
        for name in ("First", "Second", "Third", "Fourth", "Fifth")
    ]
    for ids in ([first], [first, second, third, fourth, fifth], [first]):
        changes = {
            "reviewer_identity": ids[0],
            "extra_reviewer_identities": {"first": ids[0], "ids": ids[1:]}
            if len(ids) > 1
            else None,
        }
        project = settings.update(project_id, actor_user_id=OWNER, changes=changes)
        assert project is not None
        stored = factory_settings(project.config)
        assert stored["reviewer_identity"] == first
        if len(ids) > 1:
            assert stored["extra_reviewer_identities"] == {"first": first, "ids": ids[1:]}
        else:
            assert "extra_reviewer_identities" not in stored
        assert identity_store.reviewer_identities(stored) == tuple(ids)
    settings.update(
        project_id,
        actor_user_id=OWNER,
        changes={"extra_reviewer_identities": {"first": first, "ids": [second, third]}},
    )
    # An extra reviewer is protected from agent edits by the setting, whoever created it.
    with pytest.raises(OmnigentError) as refused:
        identities.update_identity(
            project_id, second, actor_user_id=OWNER, by_agent=True, instructions="Changed"
        )
    assert refused.value.code == ErrorCode.FORBIDDEN
    identities.delete_identity(project_id, first, actor_user_id=OWNER)
    project = projects.get(project_id, user_id=OWNER)
    assert project is not None
    stored = factory_settings(project.config)
    assert stored["reviewer_identity"] == second
    assert stored["extra_reviewer_identities"] == {"first": second, "ids": [third]}
    identities.delete_identity(project_id, third, actor_user_id=OWNER)
    project = projects.get(project_id, user_id=OWNER)
    assert project is not None
    assert "extra_reviewer_identities" not in factory_settings(project.config)


def test_work_rules_settings_validation_grid(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    from omnigent.factory.work_rules import (
        OWNER_CONFIRMATION_KEY,
        TicketKindChange,
        default_work_rules,
        project_work_rules,
        software_template,
        store_work_rules,
        validate_work_rules,
        work_rules_fingerprint,
    )

    project_id = uuid.uuid4().hex
    projects.create(project_id, "Rules", OWNER)
    original = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert original is not None
    assert project_work_rules(factory_settings(original.config)) == default_work_rules()
    assert default_work_rules().document() == {"format": 3, "kinds": [], "approvals": []}
    template = software_template().document()
    boundary = [{"id": f"kind_{i}", "name": str(i)} for i in range(32)]
    assert len(validate_work_rules({**template, "kinds": boundary, "approvals": []}).kinds) == 32
    for invalid in (
        {"format": 99},
        {"kinds": []},
        {"kinds": [*boundary, boundary[0]], "approvals": []},
        {"kinds": [{"id": "Feature", "name": "Feature"}], "approvals": []},
        {"kinds": [{"id": "feature", "name": " "}], "approvals": []},
        {
            "kinds": [{"id": "feature", "name": "Feature", "start": {"instructions": "é" * 257}}],
            "approvals": [],
        },
        {
            "kinds": [{**kind, "start": {"instructions": "x" * 512}} for kind in boundary],
            "approvals": [],
        },
        {
            "approvals": [
                {
                    "id": "approved",
                    "name": "Review",
                    "when": [{"no_kind": True, "kinds": ["feature"]}],
                }
            ]
        },
    ):
        with pytest.raises(OmnigentError):
            validate_work_rules({**template, **invalid})
    with pytest.raises(OmnigentError, match="Reload work rules before saving") as refused:
        settings.update(project_id, actor_user_id=OWNER, changes={"work_rules": template})
    assert refused.value.code == ErrorCode.CONFLICT
    unchanged = projects.get(project_id, user_id=OWNER)
    assert (
        unchanged
        and project_work_rules(factory_settings(unchanged.config)) == default_work_rules()
    )
    saved = settings.update(
        project_id,
        actor_user_id=OWNER,
        changes={"work_rules": template},
        expected_config='"' + work_rules_fingerprint({}) + '"',
    )
    assert saved and project_work_rules(factory_settings(saved.config)) == software_template()
    for stage_id in ("missing", "done"):
        invalid_stage = {
            **template,
            "approvals": [
                {
                    "id": "approved",
                    "name": "Review",
                    "when": [{"stages": [stage_id]}],
                }
            ],
        }
        with pytest.raises(OmnigentError, match="non-end stages"):
            store_work_rules({}, invalid_stage)
    stored = {"work_rules": template}
    with pytest.raises(OmnigentError, match="Product approval"):
        store_work_rules(stored, TicketKindChange(action="remove", value="feature"))
    store_work_rules(stored, TicketKindChange(action="remove", value="bug"))
    assert len(stored["work_rules"]["kinds"]) == 8
    # A Manager's first kind edit must preserve saved restrictions as explicit rules.
    from omnigent.factory.signoffs import pending_sign_offs

    saved_profiles = []
    for kind in template["kinds"]:
        key = kind["id"]
        saved_profiles.append(
            {
                **kind,
                "land": {
                    "owner": {"allowed": True, "requires": ["approved"]},
                    "non_owner": {
                        "allowed": key in ("feature", "fix", "perf", "ux"),
                        "requires": ["approved", "product-ok"]
                        if key == "feature"
                        else ["approved"],
                    },
                },
            }
        )
    saved_profiles.append(
        {
            "id": "brief",
            "name": "Brief",
            "land": {"owner": {"allowed": True, "requires": ["approved"]}, "non_owner": None},
        }
    )
    configured = {"work_rules": {"format": 1, "kinds": saved_profiles}}
    before = project_work_rules(configured).document()
    assert before
    store_work_rules(configured, TicketKindChange(action="add", value="Memo"), owner=False)
    assert configured["work_rules"]["approvals"] == before["approvals"]
    for key in ("bug", "brief"):
        assert pending_sign_offs(
            [{"key": "kind", "value": key}],
            requested_by=MANAGER,
            owner=OWNER,
            stage_id="open",
            settings=configured,
        ) == ["owner-ok"]
    configured = {"work_rules": {"format": 1, "kinds": saved_profiles}, "work_rules_approvals": []}
    explicit = project_work_rules(configured).document()
    assert explicit and explicit["approvals"][0]["id"]
    store_work_rules(configured, TicketKindChange(action="add", value="Memo"), owner=False)
    assert configured["work_rules"]["approvals"] == explicit["approvals"]
    # A full saved list still has room for the converted owner requirement.
    full = [
        {
            "key": f"{index:032x}",
            "name": f"Review {index}" if index else "Project owner confirmation",
            "required": True,
            "when": [{}],
        }
        for index in range(20)
    ]
    configured = {
        "work_rules": {"format": 1, "kinds": saved_profiles},
        "work_rules_approvals": full,
    }
    converted = project_work_rules(configured).document()
    assert converted
    assert [rule["id"] for rule in converted["approvals"][:-1]] == [rule["key"] for rule in full]
    confirmation = converted["approvals"][-1]
    assert confirmation["id"]
    assert "bug" in confirmation["when"][0]["kinds"]
    store_work_rules(configured, TicketKindChange(action="add", value="Memo"), owner=False)
    assert configured["work_rules"]["approvals"] == converted["approvals"]
    with pytest.raises(OmnigentError):
        validate_work_rules(
            {
                **template,
                "approvals": [
                    {"id": rule["key"], "name": rule["name"], "when": rule["when"]}
                    for rule in full
                ]
                + [{"id": "approved", "name": "Extra", "when": [{}]}],
            }
        )
    # New owner restrictions stay separate when merging would overflow the registry.
    for index, rule in enumerate(full):
        rule.update(name=f"{index}" + "é" * 77, required=True)
    full[0]["key"] = "owner-ok"
    for rule in full[1:3]:
        rule["when"] = [{} for _ in range(8)]
    configured = {
        "work_rules": {"format": 1, "kinds": saved_profiles},
        "work_rules_approvals": full,
    }
    store_work_rules(configured, TicketKindChange(action="add", value="Memo"), owner=False)
    approvals = configured["work_rules"]["approvals"]
    assert approvals[0]["id"] == "owner-ok" and len(approvals[0]["when"]) == 1
    assert len(approvals) == 21 and approvals[-1]["id"] == OWNER_CONFIRMATION_KEY
    assert "bug" in approvals[-1]["when"][0]["kinds"]
    # A saved registry must not lose explicit decisions or acquire fresh defaults.
    previous = {
        "work_rules": {
            "format": 1,
            "kinds": [
                {
                    "id": "feature",
                    "name": "Feature",
                    "file_by": "owner",
                    "land": {
                        "owner": {"allowed": True, "requires": ["approved"]},
                        "non_owner": {"allowed": True, "requires": ["approved", "product-ok"]},
                    },
                }
            ],
        }
    }
    assert project_work_rules(previous).document() == {**template, "kinds": template["kinds"][:1]}
    previous["work_rules_approvals"] = []
    assert project_work_rules(previous).document() == {
        **template,
        "kinds": template["kinds"][:1],
        "approvals": [],
    }
    previous["work_rules"]["kinds"].extend(
        [
            {"id": "removed", "name": "Removed kind"},
            {"id": "brief", "name": "feature", "land": previous["work_rules"]["kinds"][0]["land"]},
        ]
    )
    previous["work_rules_retired_kinds"] = ["removed"]
    previous["work_rules_approvals"] = [
        {
            "key": "product-ok",
            "name": "Product",
            "required": True,
            "when": [{"kinds": ["removed"]}],
        }
    ]
    reopened = project_work_rules(previous).document()
    assert reopened and not reopened["approvals"]
    assert [item["id"] for item in reopened["kinds"]] == ["feature", "brief"]
    store_work_rules(previous, reopened)
    assert project_work_rules(previous).document() == reopened
    assert project_work_rules({"work_rules": {"format": 99}}).error


class _CountingCipher(_XorCipher):
    """The test cipher, counting its decrypt calls."""

    def __init__(self) -> None:
        super().__init__()
        self.decrypts = 0

    def decrypt(self, metadata: dict[str, str], ciphertext: bytes) -> bytes:
        self.decrypts += 1
        return super().decrypt(metadata, ciphertext)


def test_a_cached_open_is_not_served_to_another_workspace(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    """Two workspaces hold byte-identical sealed settings; B opens its own, not A's cached copy."""
    cipher = _CountingCipher()
    set_envelope_cipher(cipher, domain=FACTORY_ENVELOPE_DOMAIN)
    try:
        mandate = "Identical sealed bytes in both workspaces."
        in_a, in_b = uuid.uuid4().hex, uuid.uuid4().hex
        with workspace_scope(1):
            projects.create(in_a, "Board", OWNER)
            settings.update(
                in_a, actor_user_id=OWNER, changes={"enabled": True, "mandate": mandate}
            )
        with workspace_scope(2):
            projects.create(in_b, "Board", OWNER)
            settings.update(
                in_b, actor_user_id=OWNER, changes={"enabled": True, "mandate": mandate}
            )
        with workspace_scope(1):
            sealed_in_a = projects.get(in_a, user_id=OWNER).config["factory"]
        with workspace_scope(2):
            sealed_in_b = projects.get(in_b, user_id=OWNER).config["factory"]
        assert sealed_in_a["sealed_settings"] == sealed_in_b["sealed_settings"]
        clear_opened_settings_cache()
        with workspace_scope(1):
            project = projects.get(in_a, user_id=OWNER)
            assert project is not None and factory_settings(project.config)["mandate"] == mandate
        assert cipher.decrypts == 1
        with workspace_scope(2):
            project = projects.get(in_b, user_id=OWNER)
            assert project is not None and factory_settings(project.config)["mandate"] == mandate
        assert cipher.decrypts == 2
    finally:
        set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)
        clear_opened_settings_cache()


def test_a_same_workspace_read_of_opened_settings_makes_no_key_call(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    """Within one workspace, a second read of the same sealed settings is served from the cache."""
    cipher = _CountingCipher()
    set_envelope_cipher(cipher, domain=FACTORY_ENVELOPE_DOMAIN)
    try:
        project_id = uuid.uuid4().hex
        with workspace_scope(1):
            projects.create(project_id, "Board", OWNER)
            settings.update(
                project_id,
                actor_user_id=OWNER,
                changes={"enabled": True, "mandate": "Warm reads stay local."},
            )
            clear_opened_settings_cache()
            for _ in range(2):
                project = projects.get(project_id, user_id=OWNER)
                assert project is not None
                assert factory_settings(project.config)["mandate"] == "Warm reads stay local."
        assert cipher.decrypts == 1
    finally:
        set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)
        clear_opened_settings_cache()


def test_a_creator_answer_opens_owner_only_keys_and_approval_edits_to_a_manager(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    """The creator answer, read before the transaction, lets a verified team's Manager change
    the owner's keys and approval rules; without it the Manager gets today's refusals."""
    from omnigent.factory.project_settings import factory_settings
    from omnigent.factory.work_rules import software_template, work_rules_fingerprint
    from omnigent.server.auth import LEVEL_MANAGE

    project_id = projects.create(uuid.uuid4().hex, "Team", OWNER).id
    enabled = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert enabled is not None
    fingerprint = f'"{work_rules_fingerprint(factory_settings(enabled.config))}"'
    for changes, refusal, etag in (
        ({"board_readers": []}, "Only the project owner can change board_readers", None),
        (
            {"work_rules": software_template().document()},
            "Only the project owner can edit approvals",
            fingerprint,
        ),
    ):
        manager = {"actor_user_id": "manager@example.com", "actor_level": LEVEL_MANAGE}
        with pytest.raises(OmnigentError, match=refusal):
            settings.update(project_id, changes=changes, expected_config=etag, **manager)
        saved = settings.update(
            project_id, changes=changes, expected_config=etag, creator_controls=True, **manager
        )
        assert saved is not None
    # ``landing`` acts as the owner, so the creator answer leaves it the owner's.
    with pytest.raises(OmnigentError, match="Only the project owner can change landing"):
        settings.update(project_id, changes={"landing": {}}, creator_controls=True, **manager)
    assert "landing" not in factory_settings(projects.get(project_id, user_id=OWNER).config)
    assert settings.update(project_id, actor_user_id=OWNER, changes={"landing": {}}) is not None

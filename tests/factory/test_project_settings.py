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
    return SqlAlchemyFactorySettingsStore(db_uri, approval_policies_enabled=lambda: True)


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
        project_id,
        "Board",
        OWNER,
        config={"model": "m1", "factory": {"enabled": True}, "factory_approval_history": True},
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
    # Guards atomic, fail-closed policy validation across schema, limits and owner authority.
    from copy import deepcopy

    from omnigent.factory.work_rules import (
        check_work_rules_change,
        default_work_rules,
        project_work_rules,
        validate_work_rules,
    )

    project_id = uuid.uuid4().hex
    projects.create(project_id, "Rules", OWNER)
    original = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert original is not None
    rules = default_work_rules()
    with pytest.raises(OmnigentError, match="Unknown work_rules kind"):
        rules.kind("not_configured")
    document = rules.document()
    boundary = document["kinds"] + [{"id": f"custom_{n}", "name": "Custom"} for n in range(24)]
    assert len(validate_work_rules({"format": 1, "kinds": boundary[:-1]}).kinds) == 32

    def changed_at(source: Any, path: tuple[Any, ...], value: Any) -> Any:
        changed = deepcopy(source)
        target = changed
        for part in path[:-1]:
            target = target[part]
        target[path[-1]] = value
        return changed

    invalid: list[tuple[tuple[Any, ...], Any]] = [
        (("format",), 2),
        (("format",), True),
        (("format",), "1"),
        (("approvers",), [MANAGER]),
        (("kinds",), []),
        (("kinds",), boundary),
        (("kinds",), document["kinds"] + [document["kinds"][0]]),
        (("kinds", 0, "id"), "Feature"),
        (("kinds", 0, "id"), "x" * 65),
        (("kinds", 0, "id"), None),
        (("kinds", 0, "id"), []),
        (("kinds", 0, "name"), " "),
        (("kinds", 0, "name"), "n" * 81),
        (("kinds", 0, "file_by"), "anyone"),
        (("kinds", 0, "start", "instructions"), "é" * 257),
        (("kinds", 0, "start", "mode"), "allowed"),
        (("kinds", 0, "land", "non_owner"), None),
        (("kinds", 0, "land", "owner", "allowed"), "true"),
        (("kinds", 0, "land", "owner", "requires"), ["product-ok"]),
        (("kinds", 0, "land", "owner", "requires"), ["approved", "push-ok"]),
        (("kinds", 0, "land", "owner", "requires"), ["approved", "approved"]),
        (("kinds", 0, "land", "non_owner", "requires"), ["approved"]),
    ]
    # Each entry fits its field limit, but their combined stored document is too large.
    oversized = deepcopy(document)
    oversized["kinds"] += [
        {"id": f"custom_{n}", "name": "Name", "start": {"instructions": "x" * 512}}
        for n in range(23)
    ]
    for path, value in invalid:
        changed = changed_at(document, path, value)
        with pytest.raises(OmnigentError) as refused:
            settings.update(project_id, actor_user_id=OWNER, changes={"work_rules": changed})
        assert refused.value.code == ErrorCode.INVALID_INPUT, (path, value)
        assert "work_rules" in str(refused.value)
        if path == ("kinds", 0, "land", "non_owner") and value is None:
            # Generic rejection does not protect the field-specific repair instructions.
            assert "kind feature" in str(refused.value) and "land.non_owner" in str(refused.value)
    with pytest.raises(OmnigentError, match="shorten") as too_large:
        settings.update(project_id, actor_user_id=OWNER, changes={"work_rules": oversized})
    assert too_large.value.code == ErrorCode.INVALID_INPUT
    assert projects.get(project_id, user_id=OWNER) == original
    for level in (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE):
        with pytest.raises(OmnigentError) as refused:
            settings.update(
                project_id,
                actor_user_id=MANAGER,
                actor_level=level,
                changes={"work_rules": document},
            )
        assert refused.value.code == ErrorCode.FORBIDDEN
    accepted = settings.update(project_id, actor_user_id=OWNER, changes={"work_rules": document})
    assert accepted is not None and project_work_rules(factory_settings(accepted.config)) == rules
    for bad_stored in (None, {}, {"format": 2, "kinds": []}):
        assert project_work_rules({"work_rules": bad_stored}).error

    # Each independent relaxation must fail even when every other repair safeguard holds.
    strict = deepcopy(document)
    requirements = ["approved", "product-ok", "risk-ok", "owner-ok"]
    for kind in strict["kinds"]:
        kind["file_by"] = "owner"
        kind["land"] = {
            who: {"allowed": False, "requires": requirements} for who in ("owner", "non_owner")
        }
    strict["kinds"].append({**deepcopy(strict["kinds"][0]), "id": "incident"})
    relaxations = [
        (("kinds", -1, "file_by"), "existing_editors"),
        (("kinds", -1, "land", "non_owner"), None),
        *((("kinds", -1, "land", who, "allowed"), True) for who in ("owner", "non_owner")),
        *(
            (
                ("kinds", -1, "land", who, "requires"),
                [key for key in requirements if key != removed],
            )
            for who in ("owner", "non_owner")
            for removed in requirements[1:]
        ),
    ]
    for before in ({"work_rules": strict}, {"work_rules": {}}):
        check_work_rules_change(before, strict)
        for path, value in relaxations:
            replacement = changed_at(strict, path, value)
            validate_work_rules(replacement)
            with pytest.raises(OmnigentError) as refused:
                check_work_rules_change(before, replacement)
            assert refused.value.code == ErrorCode.CONFLICT, (path, value)


@pytest.mark.parametrize(
    ("document", "status"),
    [
        (None, "invalid"),
        ({}, "invalid"),
        ([], "invalid"),
        ({"format": True}, "invalid"),
        ({"format": False}, "invalid"),
        ({"format": "1"}, "invalid"),
        ({"format": "2"}, "invalid"),
        ({"format": 1.0}, "invalid"),
        ({"format": 0}, "invalid"),
        ({"format": -1}, "invalid"),
        ({"format": 1, "kinds": []}, "invalid"),
        ({"format": 2, "requirements": []}, "invalid"),
        ({"format": 3}, "unsupported"),
    ],
)
def test_work_rules_state_never_invents_a_usable_policy(document: object, status: str) -> None:
    from copy import deepcopy

    from omnigent.factory.work_rules import inspect_work_rules

    settings = {"work_rules": document, "mandate": "Keep this setting"}
    before = deepcopy(settings)
    state = inspect_work_rules(settings)
    assert state.status == status
    assert state.rules is None
    assert state.error and "work_rules" in state.error
    assert settings == before


def test_work_rules_state_distinguishes_absent_from_saved_legacy_defaults() -> None:
    from copy import deepcopy

    from omnigent.factory.work_rules import (
        default_work_rules,
        inspect_work_rules,
        project_work_rules,
    )

    settings: dict[str, Any] = {"mandate": "Keep this setting"}
    absent = inspect_work_rules(settings)
    assert absent.status == "unconfigured"
    assert absent.rules is None and absent.error is None
    assert "work_rules" not in settings
    legacy = default_work_rules()
    assert project_work_rules(settings) == legacy

    settings["work_rules"] = legacy.document()
    before = deepcopy(settings)
    saved = inspect_work_rules(settings)
    assert saved.status == "legacy"
    assert saved.rules == legacy and saved.error is None
    assert project_work_rules(settings) == legacy
    assert settings == before


def test_absent_work_rules_preserve_the_legacy_kind_and_landing_contract() -> None:
    # Guards the nine-index/four-landing distinction, requester gates and legacy label spelling.
    from omnigent.factory.signoffs import land_gate, pending_sign_offs
    from omnigent.factory.ticket_kinds import project_kinds
    from omnigent.factory.work_rules import project_work_rules

    expected = {
        "feature": (True, True),
        "bug": (False, False),
        "chore": (False, False),
        "design": (False, False),
        "docs": (False, False),
        "ops": (False, False),
        "fix": (True, False),
        "perf": (True, False),
        "ux": (True, False),
    }
    assert project_kinds({}) == frozenset(expected)
    assert project_kinds({"factory": {"kinds": ["incident"]}}) == {"incident"}
    rules = project_work_rules({})
    # Display names are a public default independent of the kind-ID policy grid.
    assert rules.kind("ux").name == "UX"
    assert rules.kind(" FEATURE ").id == "feature"
    stage = default_stages().initial
    sha = "a" * 40
    for kind, (allowed, product) in expected.items():
        profile = rules.kind(kind).land.non_owner
        assert profile is not None
        assert (profile.allowed, "product-ok" in profile.requires) == (allowed, product)
        for requester in (OWNER, MANAGER, "github:contributor"):
            labels = [{"key": "kind", "value": kind}, {"key": "approved", "value": sha}]
            pending = pending_sign_offs(labels, requested_by=requester, owner=OWNER)
            assert ("product-ok" in pending) == (product and requester != OWNER)
            assert ("owner-ok" in pending) == requester.startswith("github:")
            decision = land_gate(labels, stage=stage, requested_by=requester, owner=OWNER)
            assert decision.may_land == (
                requester == OWNER or (requester == MANAGER and allowed and not product)
            )
    assert land_gate(
        [
            {"key": "kind", "value": " FEATURE "},
            {"key": "approved", "value": sha},
            {"key": "product-ok"},
        ],
        stage=stage,
        requested_by=MANAGER,
        owner=OWNER,
    ).may_land
    for kind in ("unknown prose", ""):
        labels = [{"key": "kind", "value": kind}, {"key": "approved", "value": sha}]
        assert land_gate(labels, stage=stage, requested_by=OWNER, owner=OWNER).may_land
        assert not land_gate(labels, stage=stage, requested_by=MANAGER, owner=OWNER).may_land
    assert land_gate(
        [{"key": "approved", "value": sha}], stage=stage, requested_by=None, owner=None
    ).may_land

    # Preserve legacy decisions, asks and guidance across default-policy inputs.
    import dataclasses
    import hashlib
    import itertools

    from omnigent.factory import asks, role_guidance
    from omnigent.factory.ticket_kinds import DEFAULT_KINDS

    def read(labels: Any, options: Any, question: Any, settings: Any) -> list[Any]:
        return [
            pending_sign_offs(labels, **options, settings=settings),
            dataclasses.asdict(
                land_gate(labels, stage=default_stages().initial, **options, settings=settings)
            ),
            asks.open_ask(
                [*labels, {"key": "needs-human"}], None, **options, settings=settings
            ).payload(),
            asks.route_ask(
                labels,
                members={"owner@example.com": LEVEL_MANAGE, "editor@example.com": LEVEL_EDIT},
                asker=None,
                question=question,
                **options,
                settings=settings,
            ).payload(),
        ]

    saved_defaults = {"work_rules": rules.document()}
    rows = []
    for kind, spelling, requester, owner, risk, supplied, question in itertools.product(
        (*DEFAULT_KINDS, "unknown prose", ""),
        range(3),
        ("owner@example.com", "editor@example.com", "github:contributor", None),
        ("owner@example.com", None),
        (False, True),
        (False, True),
        (None, "product approval please", "@Editor which wording?"),
    ):
        value = (kind, kind.upper(), f" {kind.upper()} ")[spelling]
        labels = [{"key": "kind", "value": value}, {"key": "approved", "value": "a" * 40}]
        if risk:
            labels.append({"key": "risk", "value": "review needed"})
        if supplied:
            labels.extend(
                {"key": key, "value": "a" * 40} for key in ("product-ok", "risk-ok", "owner-ok")
            )
        options = {"requested_by": requester, "owner": owner}

        row = read(labels, options, question, None)
        assert row == read(labels, options, question, {})
        # Saving compatibility defaults must preserve human sign-offs and all ask bytes.
        saved = read(labels, options, question, saved_defaults)
        assert row == saved
        # Invalid stored policy must not drop human gates while landing remains blocked.
        for bad in (None, {}, {"format": 99, "kinds": []}):
            invalid = read(labels, options, question, {"work_rules": bad})
            assert [invalid[index] for index in (0, 2, 3)] == [row[index] for index in (0, 2, 3)]
            assert not invalid[1]["may_land"]
        rows.append(row)
    rows.append(
        [
            role_guidance.LEAD_SKILL,
            role_guidance.ROUTER_GUIDANCE,
            role_guidance.for_session(None, router_id=None),
        ]
    )
    digest = hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert digest == "f69dbd0b02b1cccfc03860a87d873570ce537bb92493850ef047fccab0836ed8"

    # Review/SHA diagnostics belong to landing, not the human question's routing.
    for approved in (None, "b" * 40):
        labels = [
            {"key": "kind", "value": "feature"},
            {"key": "owner-ok", "value": "a" * 40},
            {"key": "product-ok"},
        ]
        if approved:
            labels.append({"key": "approved", "value": approved})
        options = {"requested_by": "github:contributor", "owner": OWNER}
        before = read(labels, options, "@Editor which wording?", None)
        after = read(labels, options, "@Editor which wording?", saved_defaults)
        assert before == after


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


def test_explicit_approval_save_is_owner_only_concurrent_and_preserves_unrelated_settings(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    from omnigent.factory.work_rules import default_work_rules, work_rules_fingerprint

    project_id = uuid.uuid4().hex
    projects.create(project_id, "Approval policy", OWNER)
    original = settings.update(
        project_id, actor_user_id=OWNER, changes={"enabled": True, "mandate": "Keep this mandate"}
    )
    snapshot = factory_settings(original.config)
    document = default_work_rules().document()
    document.update(format=2, approvals=[], requirements=[])
    for kind in document["kinds"]:
        for profile in kind["land"].values():
            if profile is not None:
                profile.pop("requires")
    token = work_rules_fingerprint(snapshot)
    for actor, level in ((MANAGER, LEVEL_MANAGE), ("editor@example.test", LEVEL_EDIT)):
        with pytest.raises(OmnigentError) as denied:
            settings.update(
                project_id,
                actor_user_id=actor,
                actor_level=level,
                changes={"work_rules": document},
                expected_work_rules=token,
                confirm_approval_conversion=True,
            )
        assert denied.value.code == ErrorCode.FORBIDDEN
    for arguments in ({}, {"expected_work_rules": token}):
        with pytest.raises(OmnigentError) as unconfirmed:
            settings.update(
                project_id, actor_user_id=OWNER, changes={"work_rules": document}, **arguments
            )
        assert unconfirmed.value.code == ErrorCode.CONFLICT
    saved = settings.update(
        project_id,
        actor_user_id=OWNER,
        changes={"work_rules": document},
        expected_work_rules=token,
        confirm_approval_conversion=True,
    )
    current = factory_settings(saved.config)
    assert current["mandate"] == "Keep this mandate"
    assert current["work_rules"]["semantic_revision"] == 1
    assert current["work_rules"]["authority_generation"] == 1
    with pytest.raises(OmnigentError, match="changed"):
        settings.update(
            project_id,
            actor_user_id=OWNER,
            changes={"work_rules": document},
            expected_work_rules=token,
            confirm_approval_conversion=True,
        )
    with pytest.raises(OmnigentError, match="legacy overwrite"):
        settings.update(
            project_id,
            actor_user_id=OWNER,
            changes={"work_rules": default_work_rules().document()},
            expected_work_rules=work_rules_fingerprint(current),
        )
    saved = settings.update(
        project_id,
        actor_user_id=OWNER,
        changes={"work_rules": current["work_rules"]},
        expected_work_rules=work_rules_fingerprint(current),
    )
    final = factory_settings(saved.config)["work_rules"]
    assert final["save_revision"] == 2
    assert final["semantic_revision"] == 1


def test_approval_epoch_encoding_failure_keeps_the_locked_config_unchanged(monkeypatch) -> None:
    from omnigent.factory import work_rules
    from omnigent.factory.project_settings import advance_approval_authority_generation

    document = work_rules.default_work_rules().document()
    document.update(
        format=2,
        approvals=[],
        requirements=[],
        authority_generation=9,
        save_revision=1,
        semantic_revision=1,
        policy_lineage="a" * 32,
    )
    for kind in document["kinds"]:
        for profile in kind["land"].values():
            if profile is not None:
                profile.pop("requires")
    canonical = work_rules.validate_work_rules(document).document()
    row = SqlProject(
        id=uuid.uuid4().hex,
        user_id=OWNER,
        name="Epoch boundary",
        config=encode_config({"factory": {"work_rules": canonical}}),
    )
    before = row.config
    monkeypatch.setattr(
        work_rules, "WORK_RULES_MAX_STORED", len(json.dumps(canonical, separators=(",", ":")))
    )
    with pytest.raises(OmnigentError, match="stored characters"):
        advance_approval_authority_generation(row)
    assert row.config == before
    row.config = encode_config({"factory": {"work_rules": {"format": 3}}})
    before = row.config
    with pytest.raises(OmnigentError, match="generation is unavailable"):
        advance_approval_authority_generation(row)
    assert row.config == before


def test_access_removal_fences_all_grants_at_capacity_and_preserves_unknown_policy(
    monkeypatch,
) -> None:
    from omnigent.factory import work_rules
    from omnigent.factory.project_settings import advance_approval_authority_generation
    from omnigent.stores.project_store.sqlalchemy_store import decode_config

    document = work_rules.default_work_rules().document()
    document.update(
        format=2,
        approvals=[],
        requirements=[],
        authority_generation=9,
        save_revision=1,
        semantic_revision=1,
        policy_lineage="a" * 32,
    )
    for kind in document["kinds"]:
        for profile in kind["land"].values():
            if profile is not None:
                profile.pop("requires")
    canonical = work_rules.validate_work_rules(document).document()
    row = SqlProject(
        id=uuid.uuid4().hex,
        user_id=OWNER,
        name="Revocation at capacity",
        config=encode_config({"factory": {"work_rules": canonical}, "keep": "unrelated"}),
    )
    monkeypatch.setattr(
        work_rules, "WORK_RULES_MAX_STORED", len(json.dumps(canonical, separators=(",", ":")))
    )
    advance_approval_authority_generation(row, removing_access=True)
    changed = factory_settings(decode_config(row.config))["work_rules"]
    assert changed["authority_generation"] == 9
    assert changed["policy_lineage"] != canonical["policy_lineage"]
    assert work_rules.validate_work_rules(changed).authority_generation == 9
    assert decode_config(row.config)["keep"] == "unrelated"
    previous = changed["policy_lineage"]
    previous_length = len(row.config)
    advance_approval_authority_generation(row, removing_access=True)
    assert len(row.config) == previous_length
    assert factory_settings(decode_config(row.config))["work_rules"]["policy_lineage"] != previous

    raw = {"format": 3, "policy_lineage": "b" * 32, "future": {"must": "survive"}}
    row.config = encode_config({"factory": {"work_rules": raw}})
    advance_approval_authority_generation(row, removing_access=True)
    preserved = factory_settings(decode_config(row.config))["work_rules"]
    assert preserved["format"] == 3 and preserved["future"] == raw["future"]
    assert preserved["policy_lineage"] != raw["policy_lineage"]
    before = row.config
    with pytest.raises(OmnigentError, match="generation is unavailable"):
        advance_approval_authority_generation(row)
    assert row.config == before


def test_removal_keeps_nonobject_policy_unavailable_without_rewriting_it() -> None:
    from omnigent.factory.project_settings import advance_approval_authority_generation

    row = SqlProject(
        id=uuid.uuid4().hex,
        user_id=OWNER,
        name="Unreadable policy",
        config=encode_config({"factory": {"work_rules": []}}),
    )
    before = row.config
    advance_approval_authority_generation(row, removing_access=True)
    assert row.config == before

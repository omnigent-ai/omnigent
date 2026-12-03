"""A project's Factory settings in ``projects.config.factory``, and the owner's opt-in."""

from __future__ import annotations

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from omnigent.db.account_authority import account_checks_scope
from omnigent.db.db_models import (
    SqlProject,
    SqlProjectIdentity,
    current_workspace_id,
    workspace_scope,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import identity_store, project_settings, redaction, ticket_store
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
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
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore, encode_config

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


def test_first_enable_rolls_back_when_inserting_the_lead_fails(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = uuid.uuid4().hex
    before = projects.create(project_id, "Board", OWNER, config={"model": "m1"})
    insert_lead = project_settings.insert_lead_if_missing

    def fail_after_insert(session: Session, project_id: str) -> None:
        insert_lead(session, project_id)
        raise RuntimeError("Lead insertion failed")

    monkeypatch.setattr(project_settings, "insert_lead_if_missing", fail_after_insert)
    with pytest.raises(RuntimeError, match="Lead insertion failed"):
        settings.update(
            project_id, actor_user_id=OWNER, changes={"enabled": True, "mandate": "Ship it"}
        )

    unchanged = projects.get(project_id, user_id=OWNER)
    assert unchanged == before
    assert unchanged is not None and unchanged.config == {"model": "m1"}
    assert settings._identities.get_identity(project_id, LEAD_IDENTITY_UUID) is None
    assert not factory_turned_on(settings.snapshot(unchanged))


def test_writes_change_only_the_keys_they_name(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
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
def test_mandate_and_router_settings_need_manage_from_anyone_but_the_owner(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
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
        "retired_roles": LEVEL_MANAGE,
    }
    # No key needs more than MANAGE, so the owner's rights are only the owner-only keys.
    assert set(NON_OWNER_SETTINGS.values()) <= set(GRANTABLE_LEVELS)
    for change in ({"mandate": "Ship it."}, {"router_identity": LEAD_IDENTITY_UUID}):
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
        },
    )
    assert accepted is not None and factory_settings(accepted.config)["board_readers"] == [other]
    assert factory_settings(accepted.config)["review_stage"] == "code_review"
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
    ):
        with pytest.raises(OmnigentError) as refused:
            settings.update(project_id, actor_user_id=OWNER, changes=changes)
        assert refused.value.code == ErrorCode.INVALID_INPUT, changes
    current = projects.get(project_id, user_id=OWNER)
    assert current is not None and factory_settings(current.config) == factory_settings(
        accepted.config
    )


def _tickets_in(tickets: SqlAlchemyProjectTicketStore, project_id: str, stage: str) -> list[str]:
    return sorted(ticket.id for ticket in tickets.list_tickets(project_id, stage_id=stage).items)


def test_a_stage_edit_moves_the_tickets_of_removed_stages_with_the_document(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    tickets: SqlAlchemyProjectTicketStore,
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    reviewing = sorted(_ticket(tickets, project_id, "review") for _ in range(3))
    working = _ticket(tickets, project_id, "in_progress")
    edited = _stages("open", "in_progress", "done")
    stages = settings.update_stages(
        project_id, actor=EDITOR, actor_level=LEVEL_EDIT, document=edited, moves={"review": "done"}
    )
    assert stages is not None and [stage.id for stage in stages.stages] == [
        "open",
        "in_progress",
        "done",
    ]
    stored = projects.get(project_id, user_id=OWNER)
    assert stored is not None and project_stages(factory_settings(stored.config)) == stages
    assert _tickets_in(tickets, project_id, "done") == reviewing
    assert _tickets_in(tickets, project_id, "in_progress") == [working]
    moved = tickets.get_ticket(project_id, reviewing[0])
    assert moved is not None and moved.latest_update == "Moved to Done (stage removed)"
    event = tickets.latest_event(project_id, reviewing[0], "updated")
    assert event is not None and event.actor == EDITOR
    assert event.payload == {
        "changes": {"stage_id": "done"},
        "stage": {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
        "previous_stage": {"id": "review", "name": "Review", "is_complete": False},
        "reason": "stage_removed",
    }
    # An empty stage can go without a move.
    assert settings.update_stages(
        project_id, actor=OWNER_ACTOR, document=_stages("in_progress", "done"), moves={}
    )
    missing = uuid.uuid4().hex
    assert settings.update_stages(missing, actor=OWNER_ACTOR, document=edited, moves={}) is None
    assert settings.update_stages("nope", actor=OWNER_ACTOR, document=edited, moves={}) is None


@pytest.mark.parametrize("level", [None, LEVEL_READ, LEGACY_COMMENT_LEVEL])
def test_stage_edits_need_edit_from_anyone_but_the_owner(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore, level: int | None
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    with pytest.raises(OmnigentError) as refused:
        settings.update_stages(
            project_id, actor=EDITOR, actor_level=level, document=_stages("open"), moves={}
        )
    assert refused.value.code == ErrorCode.FORBIDDEN
    current = projects.get(project_id, user_id=OWNER)
    assert current is not None and "stages" not in factory_settings(current.config)


def test_a_stage_edit_that_would_strand_or_move_too_many_tickets_changes_nothing(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    tickets: SqlAlchemyProjectTicketStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(project_settings, "STAGE_EDIT_TICKET_MAX", 2)
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    reviewing = sorted(_ticket(tickets, project_id, "review") for _ in range(2))
    working = _ticket(tickets, project_id, "in_progress")
    for document, moves in (
        (_stages("open", "in_progress", "done"), {}),
        (_stages("open", "done"), {"review": "done", "in_progress": "done"}),
        (_stages("open", "done"), {"review": "done"}),
    ):
        with pytest.raises(OmnigentError) as refused:
            settings.update_stages(project_id, actor=OWNER_ACTOR, document=document, moves=moves)
        assert refused.value.code == ErrorCode.INVALID_INPUT
    assert _tickets_in(tickets, project_id, "review") == reviewing
    assert _tickets_in(tickets, project_id, "in_progress") == [working]
    current = projects.get(project_id, user_id=OWNER)
    assert current is not None and "stages" not in factory_settings(current.config)
    assert all(tickets.latest_event(project_id, ticket, "updated") is None for ticket in reviewing)


def test_a_ticket_with_a_full_history_still_moves_when_its_stage_is_removed(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    tickets: SqlAlchemyProjectTicketStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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


def test_end_stage_outcomes_are_stored_beside_the_stages_and_kept_by_edits_omitting_them(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    tickets: SqlAlchemyProjectTicketStore,
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    shipped = _ticket(tickets, project_id, "done")
    ends = [
        {"id": "merged", "name": "Merged", "is_complete": True, "outcome": "done"},
        {"id": "dropped", "name": "Dropped", "is_complete": True, "outcome": "cancelled"},
    ]
    document = {"stages": [*_stages("open", "review")["stages"], *ends]}
    settings.update_stages(
        project_id, actor=OWNER_ACTOR, document=document, moves={"done": "dropped"}
    )
    stored = projects.get(project_id, user_id=OWNER)
    assert stored is not None
    stored_settings = factory_settings(stored.config)
    assert all("outcome" not in stage for stage in stored_settings["stages"]["stages"])
    assert stored_settings["stage_outcomes"] == {"dropped": "cancelled"}
    event = tickets.latest_event(project_id, shipped, "updated")
    assert event is not None
    assert (event.payload["previous_stage"]["outcome"], event.payload["stage"]["outcome"]) == (
        "done",
        "cancelled",
    )
    # An edit that leaves the fields out, as an older client sends, keeps both end stages.
    plain = [{"id": stage["id"], "name": stage["name"]} for stage in document["stages"]]
    kept = settings.update_stages(
        project_id, actor=OWNER_ACTOR, document={"stages": plain}, moves={}
    )
    assert kept is not None
    assert [(stage.id, stage.outcome) for stage in kept.end_stages] == [
        ("merged", "done"),
        ("dropped", "cancelled"),
    ]
    # Only a stage edit writes the outcomes, and one without a cancelled stage clears them.
    with pytest.raises(OmnigentError) as refused:
        settings.update(project_id, actor_user_id=OWNER, changes={"stage_outcomes": {}})
    assert refused.value.code == ErrorCode.INVALID_INPUT
    settings.update_stages(
        project_id, actor=OWNER_ACTOR, document={"stages": plain[:3]}, moves={"dropped": "merged"}
    )
    stored = projects.get(project_id, user_id=OWNER)
    assert stored is not None and "stage_outcomes" not in factory_settings(stored.config)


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
    assert replaced is not None and replaced.config == {
        "model": "m2",
        "factory": {"enabled": True, "mandate": "M"},
    }
    cleared = projects.update(project_id, user_id=OWNER, config={})
    assert cleared is not None and cleared.config == {"factory": {"enabled": True, "mandate": "M"}}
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

    # Deleting an identity drops the settings that name it.
    other = identities.create_identity(project_id, actor_user_id=OWNER, name="Ops")
    settings.update(project_id, actor_user_id=OWNER, changes={"router_identity": other.id})
    for identity_id in (role.id, other.id):
        assert identities.delete_identity(project_id, identity_id, actor_user_id=OWNER)
    stored = projects.get(project_id, user_id=OWNER)
    assert stored is not None and stored.config["factory"] == {"enabled": True}


def test_a_retired_identity_keeps_its_name_and_slot_and_needs_room_to_be_recorded(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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


@pytest.mark.parametrize(
    ("enabled", "has_lead", "expected", "lookups"),
    [
        (None, False, False, 0),
        (False, True, False, 0),
        (True, False, False, 1),
        (True, True, True, 1),
    ],
)
def test_factory_opt_in_requires_the_lead_and_checks_it_once_per_snapshot(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    enabled: bool | None,
    has_lead: bool,
    expected: bool,
    lookups: int,
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    if has_lead:
        settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    config = {} if enabled is None else {"factory": {"enabled": enabled}}
    # Simulate a config accepted by an older server, without using the owner enable path.
    with projects._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProject)
            .where(SqlProject.workspace_id == 0, SqlProject.id == project_id)
            .values(config=encode_config(config))
        )
    project = projects.get(project_id, user_id=OWNER)
    assert project is not None
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if "FROM project_identities" in statement:
            statements.append(statement)

    sa.event.listen(projects._engine, "before_cursor_execute", record)
    try:
        snapshot = settings.snapshot(project)
        for _ in range(3):
            assert factory_turned_on(snapshot) is expected
        assert len(statements) == lookups
        # A fresh settings read gets its own lookup rather than a process-wide cache.
        assert factory_turned_on(settings.snapshot(project)) is expected
        assert len(statements) == 2 * lookups
    finally:
        sa.event.remove(projects._engine, "before_cursor_execute", record)
    assert all(
        f"project_identities.{key} =" in statement
        for statement in statements
        for key in ("workspace_id", "project_id", "id")
    )


def test_first_owner_enable_replaces_keys_left_by_an_older_server(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER, config={"model": "m1"})
    before = projects.get(project_id, user_id=OWNER)
    for changes in (
        {"mandate": "Saved"},
        {"enabled": False},
        {},
    ):
        with pytest.raises(OmnigentError) as refused:
            settings.update(project_id, actor_user_id=OWNER, changes=changes)
        assert refused.value.code == ErrorCode.CONFLICT
        assert str(refused.value) == (
            "Turn Factory on for the project before changing its Factory settings."
        )
        assert projects.get(project_id, user_id=OWNER) == before
        assert settings._identities.get_identity(project_id, LEAD_IDENTITY_UUID) is None
    first = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert first is not None and first.config == {"model": "m1", "factory": {"enabled": True}}

    # A separate project still needs cleanup of a namespace accepted by an older server.
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Legacy", OWNER, config={"model": "m1"})
    with projects._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProject)
            .where(SqlProject.workspace_id == 0, SqlProject.id == project_id)
            .values(
                config=encode_config(
                    {
                        "model": "m1",
                        "factory": {
                            "enabled": True,
                            "readers_v2": ["untrusted"],
                            "mandate": "old",
                        },
                    }
                )
            )
        )
    enabled = settings.update(
        project_id, actor_user_id=OWNER, changes={"enabled": True, "mandate": "Owner's choice"}
    )
    assert enabled is not None
    assert enabled.config == {
        "model": "m1",
        "factory": {"enabled": True, "mandate": "Owner's choice"},
    }
    assert factory_turned_on(settings.snapshot(enabled))


def test_get_lead_cannot_enable_settings_left_by_an_older_server(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Legacy", OWNER)
    config = {"factory": {"enabled": True, "mandate": "stale"}}
    with projects._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProject)
            .where(SqlProject.workspace_id == 0, SqlProject.id == project_id)
            .values(config=encode_config(config))
        )
    with pytest.raises(OmnigentError) as refused:
        settings._identities.get_lead(project_id, actor_user_id=OWNER)
    assert refused.value.code == ErrorCode.CONFLICT
    assert str(refused.value) == "Turn Factory on for the project first; that creates its Lead."
    assert settings._identities.get_identity(project_id, LEAD_IDENTITY_UUID) is None
    unchanged = projects.get(project_id, user_id=OWNER)
    assert unchanged is not None and unchanged.config == config
    assert not factory_turned_on(settings.snapshot(unchanged))

    enabled = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert enabled is not None and enabled.config == {"factory": {"enabled": True}}
    assert settings._identities.get_identity(project_id, LEAD_IDENTITY_UUID) is not None
    assert factory_turned_on(settings.snapshot(enabled))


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
    # A person-created role keeps the older server's agent-edit protection even
    # when that server ignores the extra-reviewer setting.
    with pytest.raises(OmnigentError) as refused:
        identities.update_identity(
            project_id, second, actor_user_id=OWNER, by_agent=True, instructions="Changed"
        )
    assert refused.value.code == ErrorCode.FORBIDDEN
    settings.update(
        project_id,
        actor_user_id=OWNER,
        changes={"extra_reviewer_identities": {"first": first, "ids": [second, third]}},
    )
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


def test_extra_reviewers_must_be_roles_created_by_people(
    db_uri: str, projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    first = identities.create_identity(project_id, actor_user_id=OWNER, name="First").id
    agent_role = identities.create_identity(
        project_id, actor_user_id=OWNER, name="Agent role", created_by_session_id=uuid.uuid4().hex
    ).id
    human_role = identities.create_identity(project_id, actor_user_id=OWNER, name="Human role").id
    settings.update(project_id, actor_user_id=OWNER, changes={"reviewer_identity": first})
    for extra, accepted in ((agent_role, False), (human_role, True)):
        changes = {"extra_reviewer_identities": {"first": first, "ids": [extra]}}
        if accepted:
            project = settings.update(project_id, actor_user_id=OWNER, changes=changes)
            assert project is not None
            assert identity_store.reviewer_identities(factory_settings(project.config)) == (
                first,
                extra,
            )
        else:
            with pytest.raises(OmnigentError, match="created by a person") as refused:
                settings.update(project_id, actor_user_id=OWNER, changes=changes)
            assert refused.value.code == ErrorCode.INVALID_INPUT
            project = projects.get(project_id, user_id=OWNER)
            assert project is not None
            assert "extra_reviewer_identities" not in factory_settings(project.config)
    for extra in (
        {"first": first, "ids": [human_role, human_role]},
        {"first": first, "ids": [first]},
        {"first": first, "ids": [uuid.uuid4().hex for _ in range(5)]},
        {"first": human_role, "ids": [first]},
    ):
        with pytest.raises(OmnigentError) as refused:
            settings.update(
                project_id, actor_user_id=OWNER, changes={"extra_reviewer_identities": extra}
            )
        assert refused.value.code == ErrorCode.INVALID_INPUT
        project = projects.get(project_id, user_id=OWNER)
        assert project is not None
        assert factory_settings(project.config)["extra_reviewer_identities"] == {
            "first": first,
            "ids": [human_role],
        }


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

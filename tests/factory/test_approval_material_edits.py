"""Material ticket edits share the approval state's monotonic transaction boundary."""

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory import tickets
from omnigent.factory.approval_actions import ticket_approval_action
from omnigent.factory.runtime import FactoryRuntime
from tests._helpers.statements import recorded_statements
from tests.factory.test_signoffs import (
    EDITOR,
    OWNER,
    _caller,
    _explicit_approval_policy,
)
from tests.factory.test_signoffs import (
    board as board,
)


def test_ticket_edit_restore_never_revives_acceptance_and_comments_preserve_it(
    board: tuple[FactoryRuntime, str],
    db_uri: str,
) -> None:
    _explicit_approval_policy(board)
    factory, project = board
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    ticket = tickets.create_ticket(
        factory,
        owner,
        title="Original",
        description="Plan",
        labels=[{"key": "kind", "value": "docs"}],
    )["id"]
    view = ticket_approval_action(factory, editor, ticket)
    granted = ticket_approval_action(
        factory, editor, ticket, action="approve", key="legal-review", snapshot=view["snapshot"]
    )
    assert granted["satisfied"]
    before = factory.tickets.list_events_of_kind(project, ticket, "approval_state").items
    with recorded_statements(db_uri) as comment_reads:
        tickets.update_ticket(factory, owner, ticket, comment="A conversational update")
    assert sum("FROM projects" in sql for sql in comment_reads) == 1
    assert ticket_approval_action(factory, editor, ticket)["satisfied"]
    assert factory.tickets.list_events_of_kind(project, ticket, "approval_state").items == before
    with recorded_statements(db_uri) as edit_reads:
        tickets.update_ticket(factory, owner, ticket, title="Changed")
    assert sum("FROM projects" in sql for sql in edit_reads) == 1
    assert ticket_approval_action(factory, editor, ticket)["requirements"][0]["status"] == "stale"
    with recorded_statements(db_uri) as restore_reads:
        tickets.update_ticket(factory, owner, ticket, title="Original")
    assert sum("FROM projects" in sql for sql in restore_reads) == 1
    restored = ticket_approval_action(factory, editor, ticket)
    assert not restored["satisfied"]
    assert restored["requirements"][0]["status"] == "stale"
    events = factory.tickets.list_events_of_kind(project, ticket, "approval_state").items
    assert len(events) == len(before) + 2
    assert events[0].payload["state"]["context_generation"] == 3
    current_ticket = factory.tickets.get_ticket(project, ticket)
    assert [
        item.id
        for item in factory.tickets.list_tickets(
            project, stage_id=current_ticket.stage_id, kind="docs"
        ).items
    ] == [ticket]


def test_explicit_policy_questions_route_to_named_people_independently_of_grants(
    board: tuple[FactoryRuntime, str],
) -> None:
    _explicit_approval_policy(board)
    factory, _project = board
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    ticket = tickets.create_ticket(factory, owner, title="A question")["id"]
    raised = tickets.update_ticket(
        factory,
        owner,
        ticket,
        add_labels=[{"key": "needs-human"}],
        comment=f"@{EDITOR} which wording should we use?",
    )
    assert raised["ask"]["reason"] == "question"
    assert raised["ask"]["responders"] == [EDITOR]
    answered = tickets.comment_on_ticket(factory, editor, ticket, text="Use the first wording")
    assert answered["ticket"]["ask"] is None
    assert not ticket_approval_action(factory, editor, ticket)["satisfied"]


def test_broken_legacy_policy_does_not_block_ordinary_ticket_edits(
    board: tuple[FactoryRuntime, str],
) -> None:
    from omnigent.db.db_models import SqlProject
    from omnigent.factory.project_settings import factory_settings
    from omnigent.factory.work_rules import default_work_rules
    from omnigent.stores.project_store.sqlalchemy_store import encode_config

    factory, project = board
    owner = _caller(board, OWNER)
    ticket = tickets.create_ticket(factory, owner, title="Original")["id"]
    config = dict(owner.project.config)
    settings = factory_settings(config)
    settings["work_rules"] = {**default_work_rules().document(), "unexpected": True}
    with factory.tickets._session_immediate("seed_broken_legacy_policy") as session:
        session.get(SqlProject, (0, project)).config = encode_config(
            {**config, "factory": settings}
        )
    updated = tickets.update_ticket(
        factory,
        _caller(board, OWNER),
        ticket,
        title="Changed",
        comment="Keep ordinary edits available",
    )
    assert updated["title"] == "Changed"


@pytest.mark.parametrize("enabled", [False, True])
def test_preconversion_caller_cannot_bypass_new_grants_or_resume_old_content(
    board: tuple[FactoryRuntime, str],
    enabled: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, project = board
    stale = _caller(board, OWNER)
    ticket = tickets.create_ticket(factory, stale, title="Before conversion")["id"]
    _explicit_approval_policy(board)
    editor = _caller(board, EDITOR)
    view = ticket_approval_action(factory, editor, ticket)
    signed = ticket_approval_action(
        factory, editor, ticket, action="approve", key="legal-review", snapshot=view["snapshot"]
    )
    assert signed["satisfied"]
    monkeypatch.setattr(factory, "_approval_policies_enabled", lambda: enabled)
    for title in ("Unprotected stale edit", "Before conversion"):
        with pytest.raises(OmnigentError, match="reload"):
            tickets.update_ticket(factory, stale, ticket, title=title)
    assert factory.tickets.get_ticket(project, ticket).title == "Before conversion"
    monkeypatch.setattr(factory, "_approval_policies_enabled", lambda: True)
    assert ticket_approval_action(factory, editor, ticket)["satisfied"]
    assert (
        tickets.update_ticket(factory, _caller(board, OWNER), ticket, title="Protected edit")[
            "title"
        ]
        == "Protected edit"
    )
    assert ticket_approval_action(factory, editor, ticket)["requirements"][0]["status"] == "stale"


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("move_stage", [False, True])
def test_legacy_label_edits_keep_only_mains_existing_project_locks(
    board: tuple[FactoryRuntime, str],
    enabled: bool,
    move_stage: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.dialects import postgresql

    from tests.factory.test_ticket_contracts import queries

    factory, project = board
    owner = _caller(board, OWNER)
    ticket = tickets.create_ticket(
        factory,
        owner,
        title="Legacy label edit",
        labels=[{"key": "kind", "value": "feature"}],
    )["id"]
    monkeypatch.setattr(factory, "_approval_policies_enabled", lambda: enabled)
    with queries(factory.tickets) as statements:
        changed = tickets.update_ticket(
            factory,
            owner,
            ticket,
            add_labels=[{"key": "note", "value": "progress"}],
            stage_id="in_progress" if move_stage else None,
        )
    compiled = [statement.compile(dialect=postgresql.dialect()) for statement in statements]
    assert sum("FROM projects" in str(statement) for statement in compiled) == 1
    project_locks = [
        str(statement)
        for statement in compiled
        if "FROM projects" in str(statement) and "FOR UPDATE" in str(statement)
    ]
    assert bool(project_locks) is move_stage
    assert not any(
        "FROM users" in str(statement) and "FOR UPDATE" in str(statement) for statement in compiled
    )
    assert not any(
        "FROM project_ticket_events" in str(statement) and statement.params.get("kind_1") == 6
        for statement in compiled
    )
    assert {"key": "note", "value": "progress"} in changed["labels"]
    assert [
        item.id
        for item in factory.tickets.list_tickets(
            project, stage_id=changed["stage_id"], kind="feature"
        ).items
    ] == [ticket]


def test_plain_store_material_drift_requires_fresh_approval_without_wedging_updates(
    board: tuple[FactoryRuntime, str],
) -> None:
    _explicit_approval_policy(board)
    factory, project = board
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    ticket = tickets.create_ticket(factory, owner, title="Drift recovery")["id"]
    view = ticket_approval_action(factory, editor, ticket)
    ticket_approval_action(
        factory, editor, ticket, action="approve", key="legal-review", snapshot=view["snapshot"]
    )
    factory.tickets.update_ticket(
        project, ticket, actor=owner.actor, labels=[{"key": "risk", "value": "Older writer edit"}]
    )
    before = factory.tickets.list_events_of_kind(project, ticket, "approval_state").items
    drifted = ticket_approval_action(factory, editor, ticket)
    assert not drifted["satisfied"] and drifted["requirements"][0]["status"] == "stale"
    assert factory.tickets.list_events_of_kind(project, ticket, "approval_state").items == before
    tickets.update_ticket(factory, owner, ticket, title="Authorized recovery")
    current = ticket_approval_action(factory, editor, ticket)
    assert current["requirements"][0]["status"] == "stale"
    accepted = ticket_approval_action(
        factory, editor, ticket, action="approve", key="legal-review", snapshot=current["snapshot"]
    )
    assert accepted["satisfied"]

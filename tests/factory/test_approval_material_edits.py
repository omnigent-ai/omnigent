"""Material ticket edits share the approval state's monotonic transaction boundary."""

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory import tickets
from omnigent.factory.approval_actions import ticket_approval_action
from omnigent.factory.runtime import FactoryRuntime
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
) -> None:
    _explicit_approval_policy(board)
    factory, project = board
    owner, editor = _caller(board, OWNER), _caller(board, EDITOR)
    ticket = tickets.create_ticket(factory, owner, title="Original", description="Plan")["id"]
    view = ticket_approval_action(factory, editor, ticket)
    granted = ticket_approval_action(
        factory, editor, ticket, action="approve", key="legal-review", snapshot=view["snapshot"]
    )
    assert granted["satisfied"]
    before = factory.tickets.list_events_of_kind(project, ticket, "approval_state").items
    tickets.update_ticket(factory, owner, ticket, comment="A conversational update")
    assert ticket_approval_action(factory, editor, ticket)["satisfied"]
    assert factory.tickets.list_events_of_kind(project, ticket, "approval_state").items == before
    tickets.update_ticket(factory, owner, ticket, title="Changed")
    assert ticket_approval_action(factory, editor, ticket)["requirements"][0]["status"] == "stale"
    tickets.update_ticket(factory, owner, ticket, title="Original")
    restored = ticket_approval_action(factory, editor, ticket)
    assert not restored["satisfied"]
    assert restored["requirements"][0]["status"] == "stale"
    events = factory.tickets.list_events_of_kind(project, ticket, "approval_state").items
    assert len(events) == len(before) + 2
    assert events[0].payload["state"]["context_generation"] == 3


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


def test_preconversion_caller_cannot_skip_account_prelock_on_a_converted_ticket(
    board: tuple[FactoryRuntime, str],
) -> None:
    factory, project = board
    stale = _caller(board, OWNER)
    ticket = tickets.create_ticket(factory, stale, title="Before conversion")["id"]
    _explicit_approval_policy(board)
    with pytest.raises(OmnigentError, match="reload"):
        tickets.update_ticket(factory, stale, ticket, title="Unprotected stale edit")
    assert factory.tickets.get_ticket(project, ticket).title == "Before conversion"
    assert (
        tickets.update_ticket(factory, _caller(board, OWNER), ticket, title="Protected edit")[
            "title"
        ]
        == "Protected edit"
    )

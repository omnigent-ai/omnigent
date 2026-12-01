"""The rollover handoff carries a Lead's unfinished work: board, workers and chat."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.entities.project_ticket import CreateTicket, TicketActor, UpdateTicket
from omnigent.server.persona_mentions import mention_message
from omnigent.server.project_orchestrator_rollover import _HANDOFF_MAX_CHARS, build_handoff
from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore


def _message(role: str, text: str, *, is_meta: bool = False) -> NewConversationItem:
    kind = "output_text" if role == "assistant" else "input_text"
    return NewConversationItem(
        type="message",
        response_id=uuid4().hex,
        data=MessageData(
            role=role,
            content=[{"type": kind, "text": text}],
            agent="lead" if role == "assistant" else None,
            is_meta=is_meta,
        ),
    )


async def test_the_handoff_carries_every_unfinished_ticket_worker_and_open_chat(db_uri) -> None:
    projects = SqlAlchemyProjectStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    tickets = ProjectTicketStore(db_uri)
    project = projects.create(uuid4().hex, "Board", "alice")
    owner = TicketActor("alice")
    lead = conversations.create_conversation(title="Lead", project_id=project.id)

    # The oldest 101 tickets are finished, so the first page of 100 holds no open work.
    for number in range(101):
        done = tickets.create(project.id, CreateTicket(title=f"Shipped {number}"), owner)
        tickets.update(project.id, done["id"], UpdateTicket(stage_id="done"), owner)
    queued = tickets.create(project.id, CreateTicket(title="Queue the export"), owner)
    asking = tickets.create(project.id, CreateTicket(title="Pick a theme"), owner)
    tickets.update(
        project.id,
        asking["id"],
        UpdateTicket(
            stage_id="in_progress", labels=[{"key": "needs-human", "value": "Light or dark?"}]
        ),
        owner,
    )
    reviewing = tickets.create(project.id, CreateTicket(title="Fix the login page"), owner)
    tickets.update(project.id, reviewing["id"], UpdateTicket(stage_id="review"), owner)

    # A role with no ticket link, a helper the Lead started, and a worker on a ticket.
    reviewer = conversations.create_conversation(title="Reviews", project_id=project.id)
    role = projects.create_identity(project.id, uuid4().hex, user_id="alice", name="Reviewer")
    projects.set_identity_session(
        project.id, role.id, reviewer.id, user_id="alice", expected_session_id=None
    )
    started_by_lead = {CREATED_BY_SESSION_LABEL_KEY: lead.id}
    helper = conversations.create_conversation(
        title="Survey the theme code", project_id=project.id, labels=started_by_lead
    )
    finished = conversations.create_conversation(
        title="Finished helper", project_id=project.id, labels=started_by_lead
    )
    conversations.update_conversation(finished.id, archived=True)
    unrelated = conversations.create_conversation(title="Someone's chat", project_id=project.id)
    worker = conversations.create_conversation(title="Login fix", project_id=project.id)
    tickets.link_session(
        project.id, reviewing["id"], worker.id, "attach", owner, involvement="fixes the login page"
    )

    conversations.append(
        lead.id,
        [
            _message("user", "Please add a dark mode toggle to the settings page."),
            _message("assistant", "I'll check the theme code and get back to you on dark mode."),
            _message(
                "user",
                "<task-notification><task-id>t1</task-id>timer fired</task-notification>",
                is_meta=True,
            ),
            _message("user", "[System: Reliability check]\nThe board looks quiet."),
            _message(
                "user",
                mention_message(project, reviewing, "@Lead see this", author_session_id=None),
            ),
            _message("user", "[Message from session s1]\nBranch ptb/login is ready."),
            _message("user", "Also, can you track the flaky login test?"),
        ],
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            project_ticket_notifications=SimpleNamespace(
                inputs=SimpleNamespace(conversations=conversations),
                projects=projects,
                tickets=tickets,
            )
        )
    )

    text, _ = await build_handoff(app, project, lead, notes=None, reason="it grew too large")

    assert len(text) <= _HANDOFF_MAX_CHARS
    board = text.split("## Live workers")[0]
    # Every unfinished ticket, nearest to done first, and the finished ones only counted.
    assert "Done: 101" in board and "Shipped" not in board
    assert board.index(reviewing["id"]) < board.index(asking["id"]) < board.index(queued["id"])
    asks = text.split("## Open human requests")[1].split("##")[0]
    assert asking["id"] in asks and "Light or dark?" in asks
    workers = text.split("## Live workers and helpers")[1].split("##")[0]
    assert f"`{reviewer.id}` Reviewer" in workers
    assert f"`{helper.id}` helper" in workers
    assert f"`{worker.id}` worker" in workers and "fixes the login page" in workers
    assert finished.id not in workers and unrelated.id not in workers and lead.id not in workers
    # Harness and server wake-ups aren't the owner's words; the newest is unanswered.
    owner_section = text.split("## Recent owner messages, newest first")[1].split("##")[0]
    assert "**Not answered yet:** Also, can you track the flaky login test?" in owner_section
    assert "- Please add a dark mode toggle" in owner_section
    assert "task-notification" not in owner_section and "board looks quiet" not in owner_section
    assert "addressed you" not in owner_section
    assert "Branch ptb/login is ready." in text.split("## Recent worker handoffs")[1]
    assert "get back to you on dark mode" in text.split("last replies")[1]

    # The previous Lead's own notes take room from the board, and the closing note survives.
    noted, _ = await build_handoff(app, project, lead, notes="x" * 9_000, reason="requested")
    assert len(noted) <= _HANDOFF_MAX_CHARS
    assert noted.rstrip().endswith("re-arm any you still need.")

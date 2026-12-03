"""The Factory runtime opens its stores with the session-id codec a deployment sets."""

from __future__ import annotations

from pathlib import Path

from omnigent.factory.ticket_store import EventActor
from tests.factory.test_project_settings import _stages
from tests.factory.test_session_ids import DECIMAL, OWNER, _project


def test_the_runtime_opens_its_stores_with_the_codec_set_after_create_app(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    from tests.server.test_factory_access import _app

    app, _provider = _app(db_uri, tmp_path, "factory")
    app.state.factory_session_ids = DECIMAL
    try:
        factory = app.state.factory
        project = _project(db_uri)
        actor = EventActor(user_id=OWNER, session_id="42")
        ticket = factory.tickets.create_ticket(
            project, title="Work", description="", stage_id="review", actor=actor
        )
        assert factory.tickets.latest_event(project, ticket.id, "created").actor.session_id == "42"
        factory.settings.update_stages(
            project,
            actor=actor,
            document=_stages("open", "done"),
            moves={"in_progress": "done", "review": "done"},
        )
        assert factory.tickets.latest_event(project, ticket.id, "updated").actor.session_id == "42"
        role = factory.identities.create_identity(
            project, actor_user_id=OWNER, name="Helper", created_by_session_id="42"
        )
        assert role.created_by_session_id == "42"
    finally:
        app.state.factory.close()

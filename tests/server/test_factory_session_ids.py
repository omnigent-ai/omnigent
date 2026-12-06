"""Factory keeps deployment ids across store creation and committed session deletion."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from omnigent.factory.ticket_store import EventActor
from tests.factory.test_project_settings import _stages
from tests.factory.test_session_ids import DECIMAL, OWNER, _project


@pytest.mark.parametrize("public_session_id", ["16", "42"])
def test_the_runtime_opens_its_stores_with_the_codec_set_after_create_app(
    runtime_init: None, db_uri: str, tmp_path: Path, public_session_id: str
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

        # The base store emits database ids; decimal ids expose rejected and double-encoded claims.
        stored_id = DECIMAL.to_stored(public_session_id)
        assert stored_id is not None
        store = factory.conversation_store
        assert store is not None
        from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

        session = store.create_conversation(
            conversation_id=stored_id,
            project_id=project,
            labels={PROJECT_IDENTITY_LABEL_KEY: role.id},
        )
        assert factory.identities.set_active_session(project, role.id, public_session_id)
        assert asyncio.run(store.delete_conversation(session.id))
        assert factory.identities.get_identity(project, role.id).active_session_id is None
    finally:
        app.state.factory.close()

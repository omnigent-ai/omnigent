"""Factory keeps deployment ids across store creation and committed session deletion."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from omnigent.factory.ticket_store import EventActor
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.factory.test_project_settings import _stages
from tests.factory.test_session_ids import DECIMAL, OWNER, _project
from tests.server.routes.test_factory_identity_sessions import (
    IDENTITY_AGENT_ID,
    _start,
    _use_role_form,
)
from tests.server.routes.test_factory_identity_sessions import (
    client_for as client_for,
)


class DecimalStore(SqlAlchemyConversationStore):
    """A deployment adapter with real SQL persistence and decimal public identifiers."""

    @staticmethod
    def _public(conversation):
        return (
            replace(
                conversation,
                id=DECIMAL.to_public(conversation.id),
                root_conversation_id=DECIMAL.to_public(conversation.root_conversation_id),
            )
            if conversation
            else None
        )

    def create_conversation(self, **kwargs):
        kwargs.pop("conversation_id", None)
        return self._public(super().create_conversation(**kwargs))

    def get_conversation(self, conversation_id, **kwargs):
        return self._public(super().get_conversation(DECIMAL.to_stored(conversation_id), **kwargs))

    def list_items(self, *, conversation_id, **kwargs):
        return super().list_items(conversation_id=DECIMAL.to_stored(conversation_id), **kwargs)

    def get_session_connectivity(self, conversation_ids):
        return {
            DECIMAL.to_public(key): value
            for key, value in super()
            .get_session_connectivity([DECIMAL.to_stored(key) for key in conversation_ids])
            .items()
        }

    def list_conversations(self, **kwargs):
        if kwargs.get("root_conversation_id") is not None:
            kwargs["root_conversation_id"] = DECIMAL.to_stored(kwargs["root_conversation_id"])
        page = super().list_conversations(**kwargs)
        page.data = [self._public(row) for row in page.data]
        return page

    def get_labels(self, conversation_id, keys):
        return super().get_labels(DECIMAL.to_stored(conversation_id), keys)

    def get_session_owner(self, conversation_id, **kwargs):
        return super().get_session_owner(DECIMAL.to_stored(conversation_id), **kwargs)

    def replace_label_if(self, conversation_id, *args, **kwargs):
        return super().replace_label_if(DECIMAL.to_stored(conversation_id), *args, **kwargs)

    async def delete_conversation(self, conversation_id, **kwargs):
        return await super().delete_conversation(DECIMAL.to_stored(conversation_id), **kwargs)


class DecimalPermissions(SqlAlchemyPermissionStore):
    """Deployment grants use the same public-id boundary as its conversation store."""

    def grant(self, user_id, conversation_id, level, **kwargs):
        return super().grant(user_id, DECIMAL.to_stored(conversation_id), level, **kwargs)

    def get(self, user_id, conversation_id):
        return super().get(user_id, DECIMAL.to_stored(conversation_id))


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["inprocess", "http"])
@pytest.mark.parametrize("public_session_id", ["16", "42"])
async def test_the_runtime_opens_its_stores_with_the_codec_set_after_create_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    public_session_id: str,
    form: str,
    client_for: Any,
) -> None:
    client = client_for(
        "factory", conversations=DecimalStore(db_uri), permissions=DecimalPermissions(db_uri)
    )
    app = client._transport.app
    _use_role_form(client, form)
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
            project,
            actor_user_id=OWNER,
            name="Helper",
            created_by_session_id="42",
        )
        assert role.created_by_session_id == "42"
        factory.identities.update_identity(
            project, role.id, actor_user_id=OWNER, agent_id=IDENTITY_AGENT_ID
        )

        # The base store emits database ids; decimal ids expose rejected and double-encoded claims.
        stored_id = DECIMAL.to_stored(public_session_id)
        assert stored_id is not None
        store = factory.conversation_store
        assert store is not None
        from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

        SqlAlchemyConversationStore(db_uri).create_conversation(
            conversation_id=stored_id,
            project_id=project,
            labels={PROJECT_IDENTITY_LABEL_KEY: role.id},
        )
        session = store.get_conversation(public_session_id)
        assert session is not None
        assert factory.identities.set_active_session(project, role.id, session.id)
        assert await store.delete_conversation(session.id)
        assert factory.identities.get_identity(project, role.id).active_session_id is None

        # The session store allocates; both transports must bind its returned decimal id.
        response = await _start(client, project, role.id, {"X-Forwarded-Email": OWNER})
        assert response.status_code == 200, response.text
        started_id = response.json()["session_id"]
        assert started_id.isdecimal() and DECIMAL.to_stored(started_id) is not None
        assert factory.identities.get_identity(project, role.id).active_session_id == started_id
        persisted = store.get_conversation(started_id)
        assert persisted is not None and persisted.project_id == project
        again = await _start(client, project, role.id, {"X-Forwarded-Email": OWNER})
        assert again.status_code == 200 and again.json()["session_id"] == started_id
    finally:
        app.state.factory.close()

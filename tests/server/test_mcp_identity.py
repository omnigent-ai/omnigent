"""Turn-opener attribution requires runner proof and preserves actor metadata."""

from __future__ import annotations

import pytest
from fastapi import FastAPI, Request

from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.factory.notifications import LEVEL_CAP_ACTOR_KEY
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.mcp_identity import mcp_policy_actor, mcp_turn_opener_actor
from omnigent.server.routes._sessions.common import (
    _TURN_ACTOR_LABEL,
    _TURN_LEVEL_CAP_LABEL,
    _session_active_response_cache,
    _session_response_opener_cache,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


@pytest.mark.parametrize("proof", ["bound-runner", "server-token", "unbound-token", "no-token"])
@pytest.mark.parametrize("author_has_access", [True, False])
async def test_turn_opener_actor_requires_runner_proof_and_live_author_access(
    db_uri: str, proof: str, author_has_access: bool
) -> None:
    alice, bob = "alice@example.test", "bob@example.test"
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    conversation = store.create_conversation(
        labels={_TURN_ACTOR_LABEL: bob, _TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)}
    )
    token = "test-turn-opener-runner"
    store.set_runner_id(conversation.id, token_bound_runner_id(token))
    conversation = store.get_conversation(conversation.id)
    assert conversation is not None
    if author_has_access:
        permissions.ensure_user(alice)
        permissions.grant(alice, conversation.id, LEVEL_EDIT)
    turn_id = "response-for-opening-input"
    [opening] = store.append(
        conversation.id,
        [
            NewConversationItem(
                type="message",
                response_id=turn_id,
                created_by=alice,
                data=MessageData(role="user", content=[]),
            )
        ],
    )
    _session_active_response_cache[conversation.id] = turn_id
    _session_response_opener_cache[conversation.id] = (turn_id, opening.id)
    app = FastAPI()
    app.state.runner_tunnel_tokens = frozenset({"test-server-token"})
    headers = {
        "X-Omnigent-Turn-Id": turn_id,
        "X-Omnigent-Turn-Item-Id": opening.id,
    }
    if proof != "no-token":
        headers[RUNNER_TUNNEL_TOKEN_HEADER] = {
            "bound-runner": token,
            "server-token": "test-server-token",
            "unbound-token": "test-unbound-token",
        }[proof]
    request = Request(
        {
            "type": "http",
            "app": app,
            "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
        }
    )
    try:
        actor = mcp_policy_actor(request, conversation, bob)
        resolved = await mcp_turn_opener_actor(
            request,
            conversation,
            actor,
            store,
            permissions,
            authorized_caller=bob,
        )
        trusted = proof in {"bound-runner", "server-token"}
        assert resolved == {
            "run_as": alice if trusted and author_has_access else bob,
            **({LEVEL_CAP_ACTOR_KEY: str(LEVEL_EDIT)} if trusted else {}),
        }
    finally:
        _session_active_response_cache.pop(conversation.id, None)
        _session_response_opener_cache.pop(conversation.id, None)

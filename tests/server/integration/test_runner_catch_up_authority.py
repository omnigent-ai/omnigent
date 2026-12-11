"""Guards catch-up reads: a delegated runner token stops reading when its authority ends."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from omnigent.entities import MessageData, NewConversationItem
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from tests.server.test_account_revocation import create_session
from tests.server.test_account_revocation import setup_app as setup_app

_CATCH_UP_PATH = "/v1/session-items/catch-up"


@pytest.mark.parametrize("revocation", ["host_deleted", "owner_deactivated"])
def test_a_delegated_runner_token_reads_nothing_once_its_authority_ends(
    setup_app: Any, revocation: str
) -> None:
    # Accounts mode: the runner's binding token alone stops reading once its host or owner is gone.
    admin, alice, stores, _ = setup_app
    created = create_session(alice)
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]
    binding = "delegated-catch-up-binding"
    host_id = uuid.uuid4().hex
    stores["host_store"].upsert_on_connect(host_id, "runner-host", "alice")
    conversations = stores["conversation_store"]
    conversations.set_host_id(session_id, host_id, workspace="/tmp/catch-up-workspace")
    conversations.replace_runner_id(session_id, token_bound_runner_id(binding))
    conversations.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_authority",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "transcript-0"}],
                    agent="worker",
                ),
            )
        ],
    )
    body = {"sessions": [{"session_id": session_id}], "limit": 100}
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: binding}
    runner = TestClient(admin.app)

    authorized = runner.post(_CATCH_UP_PATH, json=body, headers=headers)
    assert authorized.status_code == 200, authorized.text
    assert "transcript-0" in authorized.text

    if revocation == "host_deleted":
        stores["host_store"].delete_host(host_id)
    else:
        assert admin.delete("/auth/users/alice").status_code == 204
    refused = runner.post(_CATCH_UP_PATH, json=body, headers=headers)
    assert refused.status_code == 401
    assert "transcript-0" not in refused.text

"""Guards catch-up reads: the batch refuses exactly what the per-session item read refuses."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from omnigent.entities import MessageData, NewConversationItem
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from tests._helpers.statements import recorded_statements
from tests.server.test_account_revocation import create_session
from tests.server.test_account_revocation import setup_app as setup_app

_CATCH_UP_PATH = "/v1/session-items/catch-up"


def _transcript(text: str) -> NewConversationItem:
    return NewConversationItem(
        type="message",
        response_id="resp_authority",
        data=MessageData(
            role="assistant",
            content=[{"type": "output_text", "text": text}],
            agent="worker",
        ),
    )


@pytest.mark.parametrize("revocation", ["host_deleted", "owner_deactivated"])
def test_batch_serves_a_transcript_exactly_when_the_item_read_does(
    setup_app: Any, revocation: str
) -> None:
    # The same identity reads the session both ways in one run; the batch must agree with the GET.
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
    conversations.append(session_id, [_transcript("transcript-0")])
    body = {"sessions": [{"session_id": session_id}], "limit": 100}
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: binding}

    def batch_serves() -> bool:
        response = alice.post(_CATCH_UP_PATH, json=body, headers=headers)
        return response.status_code == 200 and "transcript-0" in response.text

    def item_read_serves() -> bool:
        response = alice.get(f"/v1/sessions/{session_id}/items")
        return response.status_code == 200 and "transcript-0" in response.text

    assert item_read_serves() and batch_serves()
    if revocation == "host_deleted":
        stores["host_store"].delete_host(host_id)
    else:
        assert admin.delete("/auth/users/alice").status_code == 204
    served_after = (batch_serves(), item_read_serves())
    print(f"AFTER {revocation}: batch={served_after[0]} item_read={served_after[1]}")
    assert served_after[0] == served_after[1]


def test_authenticated_batch_statements_grow_only_with_its_sessions(
    setup_app: Any, db_uri: str
) -> None:
    # With auth on, each session is checked once; no statement reads a runner's whole history.
    _admin, alice, stores, _ = setup_app
    binding = "statement-count-binding"
    counts: dict[int, int] = {}
    for total in (3, 33):
        session_ids = []
        for _ in range(total):
            created = create_session(alice)
            assert created.status_code == 201, created.text
            session_id = created.json()["session_id"]
            stores["conversation_store"].replace_runner_id(
                session_id, token_bound_runner_id(binding)
            )
            session_ids.append(session_id)
        body = {"sessions": [{"session_id": sid} for sid in session_ids], "limit": 100}
        with recorded_statements(db_uri) as statements:
            response = alice.post(
                _CATCH_UP_PATH, json=body, headers={RUNNER_TUNNEL_TOKEN_HEADER: binding}
            )
        assert response.status_code == 200, response.text
        assert len(response.json()["skipped"]) == 0
        counts[total] = len(statements)
        assert all(
            " IN (" in statement
            for statement in statements
            if "runner_id" in statement and "conversations" in statement
        )
    print(f"AUTHENTICATED BATCH STATEMENTS: {counts}")
    # About eight statements per added session; per-session work, never a per-history read.
    assert counts[33] - counts[3] <= 30 * 9


def test_an_anonymous_runner_token_gets_the_item_reads_refusal(setup_app: Any) -> None:
    # With auth on, a runner token alone is not a user: the batch refuses as the item read does.
    admin, alice, stores, _ = setup_app
    created = create_session(alice)
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]
    binding = "anonymous-catch-up-binding"
    stores["conversation_store"].replace_runner_id(session_id, token_bound_runner_id(binding))
    stores["conversation_store"].append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_anonymous",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "transcript-0"}],
                    agent="worker",
                ),
            )
        ],
    )
    anonymous = TestClient(admin.app)
    item_read = anonymous.get(f"/v1/sessions/{session_id}/items")
    batch = anonymous.post(
        _CATCH_UP_PATH,
        json={"sessions": [{"session_id": session_id}], "limit": 100},
        headers={RUNNER_TUNNEL_TOKEN_HEADER: binding},
    )
    assert item_read.status_code == 401
    assert batch.status_code == item_read.status_code
    assert "transcript-0" not in batch.text

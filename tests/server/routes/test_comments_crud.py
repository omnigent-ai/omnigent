"""Tests for the comments CRUD routes (``/v1/sessions/{id}/comments``)."""

from __future__ import annotations

import json
import random

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.db.db_models import SqlComment, current_workspace_id
from omnigent.db.utils import generate_agent_id
from omnigent.entities.conversation import humanize_mention_markers
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)


@pytest_asyncio.fixture()
async def session_id(db_uri: str) -> str:
    """Seed a test agent and conversation, return the session ID."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="comment-test-agent", bundle_location="test:///bundle")
    conv = conv_store.create_conversation(agent_id=agent_id)
    return conv.id


def _enable_comment_replies(app: FastAPI) -> None:
    app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: "comment_replies"})


def _comment_payload(**overrides: object) -> dict:
    """Build a valid AddCommentRequest payload."""
    base: dict = {
        "path": "src/App.tsx",
        "body": "Fix the import",
        "start_index": 0,
        "end_index": 10,
        "anchor_content": "import React",
    }
    base.update(overrides)  # type: ignore[arg-type]
    return base


# ── POST /sessions/{id}/comments ─────────────────────────────────────


async def test_add_comment(client: httpx.AsyncClient, session_id: str) -> None:
    """Adding a comment returns the serialized comment."""
    resp = await client.post(f"/v1/sessions/{session_id}/comments", json=_comment_payload())
    assert resp.status_code == 200
    body = resp.json()
    assert body["path"] == "src/App.tsx"
    assert body["body"] == "Fix the import"
    assert "id" in body


async def test_add_comment_negative_start_index(
    client: httpx.AsyncClient, session_id: str
) -> None:
    """Negative start_index is rejected with 422."""
    resp = await client.post(
        f"/v1/sessions/{session_id}/comments",
        json=_comment_payload(start_index=-1),
    )
    assert resp.status_code == 422


async def test_add_comment_end_before_start(client: httpx.AsyncClient, session_id: str) -> None:
    """end_index < start_index is rejected with 422."""
    resp = await client.post(
        f"/v1/sessions/{session_id}/comments",
        json=_comment_payload(start_index=10, end_index=5),
    )
    assert resp.status_code == 422


async def test_add_comment_nonexistent_session_returns_404_without_persisting(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """Adding a comment to a nonexistent single-user session returns 404."""
    missing_session_id = "1d0b12236c77f69f5073a53583de1a3f"

    resp = await client.post(
        f"/v1/sessions/{missing_session_id}/comments",
        json=_comment_payload(),
    )

    assert resp.status_code == 404
    assert SqlAlchemyCommentStore(db_uri).list_for_conversation(missing_session_id) == []


# ── GET /sessions/{id}/comments ──────────────────────────────────────


async def test_list_comments_empty(client: httpx.AsyncClient, session_id: str) -> None:
    """Empty comments list returns []."""
    resp = await client.get(f"/v1/sessions/{session_id}/comments")
    assert resp.status_code == 200
    assert resp.json() == []


async def test_list_comments_after_add(client: httpx.AsyncClient, session_id: str) -> None:
    """Comments appear in the list after adding."""
    add_resp = await client.post(f"/v1/sessions/{session_id}/comments", json=_comment_payload())
    comment_id = add_resp.json()["id"]

    resp = await client.get(f"/v1/sessions/{session_id}/comments")
    assert resp.status_code == 200
    ids = [c["id"] for c in resp.json()]
    assert comment_id in ids


async def test_list_comments_filter_by_path(client: httpx.AsyncClient, session_id: str) -> None:
    """Path filter returns only matching comments."""
    await client.post(f"/v1/sessions/{session_id}/comments", json=_comment_payload(path="a.py"))
    await client.post(f"/v1/sessions/{session_id}/comments", json=_comment_payload(path="b.py"))

    resp = await client.get(f"/v1/sessions/{session_id}/comments?path=a.py")
    assert resp.status_code == 200
    paths = {c["path"] for c in resp.json()}
    assert paths == {"a.py"}


# ── PATCH /sessions/{id}/comments/{comment_id} ───────────────────────


async def test_update_comment_status(client: httpx.AsyncClient, session_id: str) -> None:
    """Updating a comment's status returns the updated comment."""
    add_resp = await client.post(f"/v1/sessions/{session_id}/comments", json=_comment_payload())
    cid = add_resp.json()["id"]

    resp = await client.patch(
        f"/v1/sessions/{session_id}/comments/{cid}",
        json={"status": "addressed"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "addressed"


async def test_update_comment_not_found(client: httpx.AsyncClient, session_id: str) -> None:
    """Updating a nonexistent comment returns 404."""
    resp = await client.patch(
        f"/v1/sessions/{session_id}/comments/nonexistent_id",
        json={"status": "addressed"},
    )
    assert resp.status_code == 404


# ── DELETE /sessions/{id}/comments/{comment_id} ──────────────────────


async def test_delete_comment(client: httpx.AsyncClient, session_id: str) -> None:
    """Deleting a comment returns deleted: true."""
    add_resp = await client.post(f"/v1/sessions/{session_id}/comments", json=_comment_payload())
    cid = add_resp.json()["id"]

    resp = await client.delete(f"/v1/sessions/{session_id}/comments/{cid}")
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True

    # Verify it's gone
    list_resp = await client.get(f"/v1/sessions/{session_id}/comments")
    ids = [c["id"] for c in list_resp.json()]
    assert cid not in ids


async def test_delete_comment_not_found(client: httpx.AsyncClient, session_id: str) -> None:
    """Deleting a nonexistent comment returns 404."""
    resp = await client.delete(f"/v1/sessions/{session_id}/comments/nonexistent_id")
    assert resp.status_code == 404


# ── POST /sessions/{id}/comments/send ────────────────────────────────


async def test_send_comments(client: httpx.AsyncClient, session_id: str) -> None:
    """Sending comments returns formatted message and sent IDs."""
    add_resp = await client.post(f"/v1/sessions/{session_id}/comments", json=_comment_payload())
    cid = add_resp.json()["id"]

    resp = await client.post(
        f"/v1/sessions/{session_id}/comments/send",
        json={"comment_ids": [cid]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert cid in body["sent_comment_ids"]
    assert "formatted_message" in body
    assert "review comments" in body["formatted_message"].lower()


async def test_send_comments_not_found(client: httpx.AsyncClient, session_id: str) -> None:
    """Sending with a nonexistent comment ID returns 404."""
    resp = await client.post(
        f"/v1/sessions/{session_id}/comments/send",
        json={"comment_ids": ["nonexistent_id"]},
    )
    assert resp.status_code == 404


async def test_legacy_file_workflow_preserves_pr_rows(
    client: httpx.AsyncClient, session_id: str, db_uri: str
) -> None:
    """A reader-only application safely handles rows written by the PR feature."""
    anchor = {
        "pr_url": "https://github.com/acme/app/pull/1",
        "side": "LEFT",
        "line": 9,
        "start_line": 7,
        "head_sha": "a" * 40,
        "base_sha": "b" * 40,
    }
    store = SqlAlchemyCommentStore(db_uri)
    pr_comment = store.add(session_id, "src/App.tsx", "PR feedback", 0, 0)
    # Seed the compressed row format produced by the feature, without enabling its writer.
    with store._engine.begin() as connection:
        connection.execute(
            SqlComment.__table__.update()
            .where(
                SqlComment.workspace_id == current_workspace_id(),
                SqlComment.conversation_id == session_id,
                SqlComment.id == pr_comment.id,
            )
            .values(anchor_metadata=json.dumps(anchor))
        )
    file_response = await client.post(
        f"/v1/sessions/{session_id}/comments", json=_comment_payload()
    )
    assert file_response.status_code == 200
    file_id = file_response.json()["id"]
    for params in ({}, {"path": "src/App.tsx"}):
        listed = await client.get(f"/v1/sessions/{session_id}/comments", params=params)
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()] == [file_id]
    for ids in ([pr_comment.id], [file_id, pr_comment.id]):
        rejected = await client.post(
            f"/v1/sessions/{session_id}/comments/send", json={"comment_ids": ids}
        )
        assert rejected.status_code == 400
        assert store.get(pr_comment.id, session_id).status == "draft"
        assert store.get(file_id, session_id).status == "draft"
    sent = await client.post(
        f"/v1/sessions/{session_id}/comments/send", json={"comment_ids": [file_id]}
    )
    assert sent.status_code == 200
    assert sent.json()["sent_comment_ids"] == [file_id]
    edited = await client.patch(
        f"/v1/sessions/{session_id}/comments/{pr_comment.id}", json={"body": "Updated feedback"}
    )
    assert edited.status_code == 200
    assert edited.json()["anchor_metadata"] == anchor
    assert edited.json()["body"] == "Updated feedback"
    assert edited.json()["status"] == "draft"


async def test_local_pr_comment_round_trip(client: httpx.AsyncClient, session_id: str) -> None:
    """PR feedback stays separate from legacy Files reads and batch handoff."""
    anchor = {
        "pr_url": "https://github.com/acme/app/pull/1",
        "side": "LEFT",
        "line": 9,
        "start_line": 7,
        "head_sha": "a" * 40,
        "base_sha": "b" * 40,
    }
    oversized_anchor = {
        **anchor,
        "pr_url": "https://example.test/pull/" + random.Random(0).randbytes(1500).hex(),
    }
    rejected = await client.post(
        f"/v1/sessions/{session_id}/comments",
        json=_comment_payload(anchor_metadata=oversized_anchor, start_index=0, end_index=0),
    )
    assert rejected.status_code == 422
    assert "storage limit" in rejected.text
    empty = await client.get(
        f"/v1/sessions/{session_id}/comments", params={"include_pr_comments": "true"}
    )
    assert empty.status_code == 200
    assert empty.json()["comments"] == []
    response = await client.post(
        f"/v1/sessions/{session_id}/comments",
        json=_comment_payload(anchor_metadata=anchor, start_index=0, end_index=0),
    )
    assert response.status_code == 200
    comment = response.json()
    assert comment["anchor_metadata"] == anchor
    file_response = await client.post(
        f"/v1/sessions/{session_id}/comments", json=_comment_payload()
    )
    file_id = file_response.json()["id"]
    for params in ({}, {"path": "src/App.tsx"}):
        legacy = await client.get(f"/v1/sessions/{session_id}/comments", params=params)
        assert legacy.status_code == 200
        assert [item["id"] for item in legacy.json()] == [file_id]
        listed = await client.get(
            f"/v1/sessions/{session_id}/comments",
            params={**params, "include_pr_comments": "true"},
        )
        assert listed.status_code == 200
        assert listed.json()["next_cursor"] is None
        assert {item["id"] for item in listed.json()["comments"]} == {comment["id"], file_id}
        assert (
            next(item for item in listed.json()["comments"] if item["id"] == comment["id"])[
                "anchor_metadata"
            ]
            == anchor
        )

    ordered = sorted([comment, file_response.json()], key=lambda item: item["id"])
    for path in ("src/App.tsx", "missing.py"):
        params = {"include_pr_comments": "true", "limit": "1", "path": path}
        first = await client.get(f"/v1/sessions/{session_id}/comments", params=params)
        assert first.status_code == 200
        assert first.json() == {
            "comments": ordered[:1] if path == "src/App.tsx" else [],
            "next_cursor": ordered[0]["id"],
        }
        second = await client.get(
            f"/v1/sessions/{session_id}/comments",
            params={**params, "after": first.json()["next_cursor"]},
        )
        assert second.status_code == 200
        assert second.json() == {
            "comments": ordered[1:] if path == "src/App.tsx" else [],
            "next_cursor": None,
        }

    for ids in ([comment["id"]], [file_id, comment["id"]]):
        rejected = await client.post(
            f"/v1/sessions/{session_id}/comments/send", json={"comment_ids": ids}
        )
        assert rejected.status_code == 400
        assert "chat composer" in rejected.text
        unchanged = await client.get(
            f"/v1/sessions/{session_id}/comments", params={"include_pr_comments": "true"}
        )
        assert {item["status"] for item in unchanged.json()["comments"]} == {"draft"}

    sent = await client.post(
        f"/v1/sessions/{session_id}/comments/send", json={"comment_ids": [file_id]}
    )
    assert sent.status_code == 200
    assert sent.json()["sent_comment_ids"] == [file_id]
    assert "offset 0–10" in sent.json()["formatted_message"]
    listed = await client.get(
        f"/v1/sessions/{session_id}/comments", params={"include_pr_comments": "true"}
    )
    assert {item["id"]: item["status"] for item in listed.json()["comments"]} == {
        file_id: "addressed",
        comment["id"]: "draft",
    }


@pytest.mark.parametrize("params", [{"limit": "0"}, {"limit": "101"}, {"after": "invalid"}])
async def test_comment_page_rejects_invalid_bounds(
    client: httpx.AsyncClient, session_id: str, params: dict[str, str]
) -> None:
    """Page limits and continuation IDs are validated before querying."""
    response = await client.get(
        f"/v1/sessions/{session_id}/comments",
        params={"include_pr_comments": "true", **params},
    )
    assert response.status_code == 422


async def test_send_comments_includes_thread(
    client: httpx.AsyncClient, app: FastAPI, session_id: str, db_uri: str
) -> None:
    _enable_comment_replies(app)
    from omnigent.server.routes.comments import _format_message

    store = SqlAlchemyCommentStore(db_uri)
    parent = store.add(session_id, "file.py", "Why this way?", 0, 1)
    unchanged = _format_message([parent])
    assert unchanged == (
        "Please address the following review comments.\n\nFile: file.py\n"
        "• (offset 0–1): Why this way?"
    )
    for index in range(19):
        store.add_reply(parent.id, session_id, f"Old reply {index}")
    store.add_reply(
        parent.id,
        session_id,
        "Could you explain?\nSecond line",
        author_kind="user",
        created_by="a@example.test",
    )
    store.add_reply(parent.id, session_id, "It preserves order", author_kind="agent")
    response = await client.post(
        f"/v1/sessions/{session_id}/comments/send", json={"comment_ids": [parent.id]}
    )
    assert response.status_code == 200
    message = response.json()["formatted_message"]
    assert f"reply_to_comment(comment_id='{parent.id}'" in message
    assert "(1 earlier replies omitted; only the latest 20 are available)" in message
    assert "Old reply 0\n" not in message
    assert "User (a@example.test): Could you explain?\n    Second line" in message
    assert "Agent: It preserves order" in message
    assert message.index("User (a@example.test):") < message.index("Agent:")


async def test_send_comments_cards_and_status_choice(
    client: httpx.AsyncClient, app: FastAPI, session_id: str, db_uri: str
) -> None:
    _enable_comment_replies(app)
    from omnigent.server.routes.comments import COMMENT_THREAD_FENCE

    store = SqlAlchemyCommentStore(db_uri)
    # Relative and absolute attachment markers must survive the card's marker escaping.
    question = (
        "Why not\n```\nraise\n```? See [Attached: notes/a.md] and [Attached file: /tmp/b.png]"
    )
    parent = store.add(session_id, "file.py", question, 0, 1, anchor_content="x = 1")
    for index in range(20):
        store.add_reply(parent.id, session_id, f"Old {index}")
    answer = "Line one\n```python\nprint('```')\n```"
    store.add_reply(parent.id, session_id, answer, created_by="a@example.test")
    url = f"/v1/sessions/{session_id}/comments/send"
    response = await client.post(
        url, json={"comment_ids": [parent.id], "format": "cards", "mark_addressed": False}
    )
    assert response.status_code == 200
    message = response.json()["formatted_message"]
    header, fenced = message.split("\n\n", 1)
    assert header == "Please address the following review comments."
    assert fenced.startswith(f"{COMMENT_THREAD_FENCE}\n") and fenced.endswith("\n```")
    # Bodies stay inside JSON strings, so the only line-leading fence closes the block.
    assert [line for line in fenced.splitlines() if line.startswith("```")] == [
        COMMENT_THREAD_FENCE,
        "```",
    ]
    assert "[Attached" not in fenced
    assert humanize_mention_markers(message) == message
    card = json.loads(fenced[len(COMMENT_THREAD_FENCE) : -len("```")])
    assert card["v"] == 1
    assert card["comment"] == {
        "id": parent.id,
        "path": "file.py",
        "anchor_content": "x = 1",
        "start_index": 0,
        "end_index": 1,
        "body": question,
        "created_by": None,
        "status": "draft",
    }
    assert len(card["replies"]) == 20 and card["omitted"] == 1
    assert card["replies"][0]["body"] == "Old 1"
    assert card["replies"][-1] == {
        "author_kind": "user",
        "created_by": "a@example.test",
        "created_at": store.recent_replies(parent.id, session_id, limit=1)[0].created_at,
        "body": answer,
    }
    assert card["instruction"] == (
        "If reply_to_comment is available, answer in-thread with "
        f"reply_to_comment(comment_id='{parent.id}', body=...)."
    )
    assert store.get(parent.id, session_id).status == "draft"
    # The default request keeps the text format and marks the comment addressed.
    default = (await client.post(url, json={"comment_ids": [parent.id]})).json()
    assert COMMENT_THREAD_FENCE not in default["formatted_message"]
    assert '• "x = 1" (offset 0–1)' in default["formatted_message"]
    assert store.get(parent.id, session_id).status == "addressed"

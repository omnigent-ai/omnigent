"""Tests for comment entity dataclasses."""

from __future__ import annotations

from omnigent.entities.comment import Comment

# ── Comment ───────────────────────────────────────────


def test_comment_construction() -> None:
    comment = Comment(
        id="a1b2c3d4-0000-0000-0000-000000000000",
        conversation_id="conv_abc123",
        path="src/App.tsx",
        start_index=100,
        end_index=200,
        body="This needs a null check.",
        status="draft",
        created_at=1700000000,
        updated_at=1700000000_000000,
    )
    assert comment.id == "a1b2c3d4-0000-0000-0000-000000000000"
    assert comment.conversation_id == "conv_abc123"
    assert comment.path == "src/App.tsx"
    assert comment.start_index == 100
    assert comment.end_index == 200
    assert comment.body == "This needs a null check."
    assert comment.status == "draft"
    assert comment.anchor_content is None
    assert comment.created_by is None

"""Native ``/clear`` replacement sessions keep the cleared session's title and project."""

from __future__ import annotations

import httpx
import pytest

from omnigent.entities.conversation import USER_SESSION_TITLE_MAX_CHARS
from omnigent.native._native_supersession import (
    clear_replacement_create_body,
    unfiled_clear_replacement_body,
)


@pytest.mark.parametrize(
    ("title", "expected_title"),
    [
        ("x" * (USER_SESSION_TITLE_MAX_CHARS + 20), "x" * USER_SESSION_TITLE_MAX_CHARS),
        ("", None),
        (None, None),
    ],
)
def test_clear_replacement_title_fits_the_create_limit(
    title: str | None, expected_title: str | None
) -> None:
    body = clear_replacement_create_body({"title": title}, agent_id="ag", labels={})

    assert body.get("title") == expected_title
    assert "project_id" not in body
    assert "workspace" not in body


def test_clear_replacement_does_not_carry_subagent_ids() -> None:
    """A /clear create carries no sub-agent ids; its bridge id still carries."""
    labels = {
        "omnigent.claude_native.bridge_id": "bridge_abc",
        "omnigent.subagent.dispatch_id": "subagent_a1b2c3d4e5f6",
        "omnigent.subagent.delivered_id": "subagent_a1b2c3d4e5f6",
    }

    body = clear_replacement_create_body({}, agent_id="ag", labels=labels)

    assert body["labels"] == {"omnigent.claude_native.bridge_id": "bridge_abc"}


@pytest.mark.parametrize(
    ("status_code", "old_session", "retries"),
    [
        (404, {"project_id": "proj_alpha"}, True),
        (403, {"project_id": "proj_alpha"}, False),
        (500, {"project_id": "proj_alpha"}, False),
        (404, {}, False),
    ],
)
def test_clear_replacement_retries_unfiled_only_after_project_not_found(
    status_code: int, old_session: dict[str, object], retries: bool
) -> None:
    create_body = clear_replacement_create_body(
        {**old_session, "title": "Fix login flow"}, agent_id="ag", labels={"k": "v"}
    )

    retry_body = unfiled_clear_replacement_body(create_body, httpx.Response(status_code))

    if retries:
        assert retry_body == {"agent_id": "ag", "labels": {"k": "v"}, "title": "Fix login flow"}
    else:
        assert retry_body is None


def test_clear_replacement_keeps_client_and_continuation_labels_only() -> None:
    """Server-owned labels, Otto's identity included, never ride a /clear create."""
    labels = {
        "omnigent.claude_native.bridge_id": "bridge_abc",
        "omnigent.client_surface": "desktop",
        "omnigent.role_continuation_source": "conv_role",
        "omnigent.project_identity_id": "identity_1",
        "omnigent.last_context_tokens": "1200",
        "omnigent.last_task_error_code": "boom",
        "omnigent.assistant": "1",
        "omnigent.closed": "true",
        "team": "ml",
    }

    body = clear_replacement_create_body({}, agent_id="ag", labels=labels)

    assert body["labels"] == {
        "omnigent.claude_native.bridge_id": "bridge_abc",
        "omnigent.client_surface": "desktop",
        "omnigent.role_continuation_source": "conv_role",
        "omnigent.project_identity_id": "identity_1",
        "team": "ml",
    }

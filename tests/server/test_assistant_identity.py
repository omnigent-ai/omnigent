"""One person has one Otto, however their identity is written."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.server import auth
from omnigent.server.assistant_sessions import assistant_owner_id
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.conversation_store import ASSISTANT_LABEL_KEY
from tests.server.assistant_support import build_app, fake_session_create, person


def test_the_local_owner_is_used_without_a_user() -> None:
    assert assistant_owner_id(None, None) == RESERVED_USER_LOCAL


async def test_letter_case_variants_of_one_person_share_one_otto(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Sign-in identities are canonical under OIDC and accounts, which lowercase them.
    monkeypatch.setattr(auth, "auth_mode", lambda provider: "oidc")
    app = build_app(db_uri, tmp_path)
    created: list[dict[str, object]] = []
    fake_session_create(app, created=created)

    async with person(app, "Alice@Example.com") as mixed:
        first = (await mixed.get("/v1/assistant")).json()
    async with person(app, "alice@example.com") as lower:
        second = (await lower.get("/v1/assistant")).json()

    assert first["session_id"] is not None
    assert second["session_id"] == first["session_id"]
    assert len(created) == 1
    profiles = AssistantProfileStore(db_uri)
    assert profiles.get("alice@example.com") is not None
    assert profiles.get("Alice@Example.com") is None
    conversation = app.state.test_conversations.get_conversation(first["session_id"])
    assert conversation is not None
    assert conversation.labels[ASSISTANT_LABEL_KEY] == "alice@example.com"


async def test_the_owner_check_accepts_a_canonical_owner_grant(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The owner grant is stored as the sign-in wrote it, not in canonical case.
    monkeypatch.setattr(auth, "auth_mode", lambda provider: "oidc")
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])

    async with person(app, "Alice@Example.com") as mixed:
        session_id = (await mixed.get("/v1/assistant")).json()["session_id"]

    assert app.state.assistant_sessions.owner_of(session_id) == "alice@example.com"

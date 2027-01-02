"""The owner's saved system prompts reach their sessions' instructions when they start."""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from omnigent.entities import Conversation
from omnigent.runner.session_init_protocol import (
    SESSION_INIT_PAYLOAD_KEY,
    build_runner_session_init_payload,
)
from omnigent.server import session_instructions
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.owner_system_prompt import (
    DEFAULT_SYSTEM_PROMPT_HEADING,
    PROJECT_SYSTEM_PROMPT_HEADING,
    PROJECT_SYSTEM_PROMPT_KEY,
    OwnerSystemPromptProvider,
)
from omnigent.server.session_instructions import with_session_instructions
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.user_settings_store import UserSettingsStore
from tests._helpers.statements import recorded_statements
from tests.server.test_project_access_provider import _build_app

ALICE = "alice@example.com"
BOB = "bob@example.com"
DEFAULT_ROUTE = "/v1/settings/default-system-prompt"


@pytest.mark.parametrize("features", ["default_system_prompt", ""], ids=["on", "off"])
async def test_saved_prompts_reach_the_session_init_only_while_the_flag_is_on(
    runtime_init: None, db_uri: str, tmp_path: Path, features: str
) -> None:
    app = _build_app(db_uri, tmp_path, None, features)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        headers = {"X-Forwarded-Email": ALICE}
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await client.put(DEFAULT_ROUTE, json={"instructions": " Be terse. "}, headers=headers)
            created = await client.post(
                "/v1/projects",
                json={"name": "Board", "config": {PROJECT_SYSTEM_PROMPT_KEY: "Use French."}},
                headers=headers,
            )
        conversation = SqlAlchemyConversationStore(db_uri).create_conversation(
            agent_id=uuid.uuid4().hex,
            runner_id=uuid.uuid4().hex,
            project_id=created.json()["id"],
        )
        SqlAlchemyPermissionStore(db_uri).ensure_user(ALICE)
        SqlAlchemyPermissionStore(db_uri).grant(ALICE, conversation.id, LEVEL_OWNER)
        payload = build_runner_session_init_payload(conversation, server_version="1.0")
        with recorded_statements(db_uri) as statements:
            body = await with_session_instructions(payload, conversation)

    envelope = body[SESSION_INIT_PAYLOAD_KEY]
    if features:
        expected = "\n\n".join(
            (
                f"{DEFAULT_SYSTEM_PROMPT_HEADING}\n\nBe terse.",
                f"{PROJECT_SYSTEM_PROMPT_HEADING}\n\nUse French.",
            )
        )
        assert envelope["session_instructions"] == expected
        assert envelope["sdk_session_instructions"] == expected
    else:
        assert envelope["session_instructions"] == ""
        assert "sdk_session_instructions" not in envelope
        assert not [s for s in statements if re.search(r"\b(preferences|projects)\b", s)]
    assert not session_instructions.has_session_instructions_providers()


@pytest.fixture()
def stores(db_uri: str) -> SimpleNamespace:
    return SimpleNamespace(
        settings=UserSettingsStore(db_uri),
        conversations=SqlAlchemyConversationStore(db_uri),
        permissions=SqlAlchemyPermissionStore(db_uri),
        projects=SqlAlchemyProjectStore(db_uri),
    )


def _session(
    stores: SimpleNamespace, *, owner: str | None = None, **kwargs: object
) -> Conversation:
    conversation = stores.conversations.create_conversation(
        agent_id=uuid.uuid4().hex, runner_id=uuid.uuid4().hex, **kwargs
    )
    if owner is not None:
        stores.permissions.ensure_user(owner)
        stores.permissions.grant(owner, conversation.id, LEVEL_OWNER)
    return conversation


class _FlagOffForEveryone(FeatureFlags):
    def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
        return False


def test_the_session_owner_and_flag_decide_which_prompts_a_session_gets(
    stores: SimpleNamespace,
) -> None:
    def provider(flags: FeatureFlags) -> OwnerSystemPromptProvider:
        return OwnerSystemPromptProvider(
            stores.settings,
            stores.conversations,
            stores.projects,
            single_user=False,
            feature_flags=lambda: flags,
        )

    enabled = provider(FeatureFlags(enabled_features=frozenset({Feature.DEFAULT_SYSTEM_PROMPT})))
    project = stores.projects.create(
        uuid.uuid4().hex, "Alice board", ALICE, {PROJECT_SYSTEM_PROMPT_KEY: "Alice project."}
    )
    stores.settings.save_default_system_prompt("Alice default.", user_id=ALICE)
    stores.settings.save_default_system_prompt("Bob default.", user_id=BOB)
    alices = _session(stores, owner=ALICE, project_id=project.id)
    alices_sub_agent = _session(stores, parent_conversation_id=alices.id)
    bobs_in_alices_project = _session(stores, owner=BOB, project_id=project.id)
    unowned = _session(stores)
    alice_default = f"{DEFAULT_SYSTEM_PROMPT_HEADING}\n\nAlice default."

    # A sub-agent takes its root session's owner, so it gets Alice's default prompt.
    assert enabled.current_instructions(alices_sub_agent) == alice_default
    assert enabled.current_instructions(alices) == "\n\n".join(
        (alice_default, f"{PROJECT_SYSTEM_PROMPT_HEADING}\n\nAlice project.")
    )
    # Bob's session filed under Alice's project gets only Bob's default, never her project.
    assert enabled.current_instructions(bobs_in_alices_project) == (
        f"{DEFAULT_SYSTEM_PROMPT_HEADING}\n\nBob default."
    )
    assert enabled.current_instructions(unowned) is None

    # The flag is read for the owner, so a per-owner "off" gives None even where it applies.
    off = provider(_FlagOffForEveryone())
    assert off.applies(alices)
    assert off.current_instructions(alices) is None

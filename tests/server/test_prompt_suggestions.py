"""Next prompts are hints scoped to an owned, completed reply."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from omnigent.entities.conversation import MessageData
from omnigent.server.routes.sessions import routes_ui


def message(role, text, **kw):
    return SimpleNamespace(
        id=role,
        created_at=int(time.time()),
        status="completed",
        data=MessageData(
            role=role,
            agent="agent" if role == "assistant" else None,
            content=[{"type": "text", "text": text}],
            **kw,
        ),
    )


@pytest.fixture
def scenario(monkeypatch):
    store = Mock()
    store.list_items.return_value.data = [
        message("assistant", "Shall I test it?"),
        message("user", "Make a change"),
    ]
    store.get_conversation.return_value.parent_conversation_id = None
    router = APIRouter()
    runners = Mock()
    post = AsyncMock()
    post.return_value = Mock()
    post.return_value.json.return_value = {"status": "generated", "title": "Run the tests"}
    runners.client_for_existing_conversation.return_value.client.post = post
    auth = AsyncMock(return_value=SimpleNamespace(conversation=None))
    monkeypatch.setattr(routes_ui, "require_access_and_level", auth)
    monkeypatch.setattr(routes_ui, "get_user_id", lambda *_: "owner")
    routes_ui.register_ui_routes(router, conversation_store=store, runner_router=runners)
    app = FastAPI()
    app.state.feature_flags = Mock()
    app.state.feature_flags.enabled.return_value = True
    app.include_router(router)

    async def predict():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.post(
                "/sessions/conv_test/ui/prompt-suggestion", json={"reply_id": "assistant"}
            )

    return SimpleNamespace(
        flags=app.state.feature_flags,
        predict=predict,
        post=post,
        auth=auth,
        items=store.list_items.return_value.data,
    )


async def test_disabled_before_session_access(scenario):
    scenario.flags.enabled.return_value = False
    assert (await scenario.predict()).json() == {"text": None}
    scenario.auth.assert_not_called()
    scenario.post.assert_not_called()


async def test_shared_request_and_no_client_prompt(scenario):
    a, b = await asyncio.gather(scenario.predict(), scenario.predict())
    assert a.json() == b.json() == {"text": "Run the tests"}
    scenario.post.assert_awaited_once()
    assert "Shall I test it?" in scenario.post.call_args.kwargs["json"]["prompt"]
    assert scenario.post.call_args.kwargs["json"]["purpose"] == "prompt_suggestion"
    assert scenario.auth.call_args.args[2] == routes_ui.LEVEL_OWNER
    scenario.auth.side_effect = HTTPException(403)
    assert (await scenario.predict()).status_code == 403


@pytest.mark.parametrize(
    "newer",
    [
        message("user", "Already sent"),
        message("assistant", "Partial", interrupted=True),
        message("assistant", "Working", phase="commentary"),
    ],
)
async def test_ineligible_turn(scenario, newer):
    scenario.items.insert(0, newer)
    assert (await scenario.predict()).json() == {"text": None}
    scenario.post.assert_not_awaited()


async def test_timeout_is_silent(scenario):
    scenario.post.side_effect = TimeoutError
    assert (await scenario.predict()).json() == {"text": None}


@pytest.mark.parametrize("raw", ["NONE", " ", "/clear", "!ls", "line\nbreak", "x" * 200, None])
def test_reject_non_drafts(raw):
    from omnigent.server.prompt_suggestions import clean_prediction

    assert clean_prediction(raw) is None


async def test_reopen_latest_reply(scenario):
    scenario.items[0].created_at -= 3 * 3600
    assert (await scenario.predict()).json() == {"text": "Run the tests"}


async def test_retry_after_runner_recovers(scenario):
    scenario.post.side_effect = TimeoutError
    assert (await scenario.predict()).json() == {"text": None}
    scenario.post.side_effect = None
    assert (await scenario.predict()).json() == {"text": "Run the tests"}


async def test_cache_model_abstention(scenario):
    scenario.post.return_value.json.return_value["title"] = "NONE"
    for _ in range(2):
        assert (await scenario.predict()).json() == {"text": None}
    scenario.post.assert_awaited_once()

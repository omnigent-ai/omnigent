"""The resolve route refuses an ``accept`` that carries no answer to an agent question."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.errors import OmnigentError
from omnigent.runtime import pending_elicitations
from omnigent.server.routes.sessions import routes_elicitations
from omnigent.server.schemas import ElicitationRequestEvent, ElicitationRequestParams

_SESSION = "conv_question_resolve"
_QUESTION_ELICITATION = "elicit_question_resolve"
_PLAIN_ELICITATION = "elicit_plain_resolve"
_QUESTIONS = {
    "questions": [
        {"question": "Which fix?", "options": [{"label": "A"}], "multiSelect": False},
        {"question": "Which files?", "options": [{"label": "x"}], "multiSelect": True},
    ]
}


def _publish(elicitation_id: str, ask_user_question: dict[str, Any] | None) -> None:
    pending_elicitations.record_publish(
        _SESSION,
        ElicitationRequestEvent(
            type="response.elicitation_request",
            elicitation_id=elicitation_id,
            params=ElicitationRequestParams(
                mode="form",
                message="Agent asks",
                requestedSchema=None,
                url=None,
                phase="pre_tool_use",
                policy_name="test_policy",
                ask_user_question=ask_user_question,
            ),
        ).model_dump(),
    )


@pytest.fixture
def resolved(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record what reaches the shared resolver instead of resolving anything."""
    calls: list[dict[str, Any]] = []

    async def _resolve(
        _session: str, data: dict[str, Any], *_args: object, **_kwargs: object
    ) -> None:
        calls.append(data)

    async def _no_writes(*_args: object) -> None:
        return None

    monkeypatch.setattr(routes_elicitations, "_resolve_elicitation", _resolve)
    monkeypatch.setattr(routes_elicitations, "_apply_pending_policy_ask_writes", _no_writes)
    return calls


@pytest.fixture
def client(resolved: list[dict[str, Any]]) -> Iterator[TestClient]:
    router = APIRouter(prefix="/v1")
    routes_elicitations.register_elicitations_routes(
        router, conversation_store=MagicMock(), agent_store=MagicMock()
    )
    app = FastAPI()
    app.include_router(router)

    @app.exception_handler(OmnigentError)
    async def _handler(_request: object, exc: OmnigentError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=exc.http_status)

    _publish(_QUESTION_ELICITATION, _QUESTIONS)
    _publish(_PLAIN_ELICITATION, None)
    yield TestClient(app)
    pending_elicitations.resolve(_SESSION, _QUESTION_ELICITATION)
    pending_elicitations.resolve(_SESSION, _PLAIN_ELICITATION)


def _resolve(client: TestClient, body: dict[str, Any], elicitation_id: str | None = None) -> Any:
    eid = elicitation_id or _QUESTION_ELICITATION
    return client.post(f"/v1/sessions/{_SESSION}/elicitations/{eid}/resolve", json=body)


@pytest.mark.parametrize("body", [{"action": "accept"}, {"action": "accept", "content": {}}])
def test_accept_without_answer_content_is_rejected(
    client: TestClient, resolved: list[dict[str, Any]], body: dict[str, Any]
) -> None:
    response = _resolve(client, body)

    assert response.status_code == 400
    assert "Which fix?" in response.json()["error"]
    assert "Which files?" in response.json()["error"]
    assert resolved == []


@pytest.mark.parametrize(
    "content",
    [
        {"Which fix?": "A", "Which files?": ["x"]},
        {"answer": "typed text"},
    ],
)
def test_accept_with_any_content_resolves(
    client: TestClient, resolved: list[dict[str, Any]], content: dict[str, Any]
) -> None:
    """Harnesses answer in their own shapes, so any non-empty content passes."""
    response = _resolve(client, {"action": "accept", "content": content})

    assert response.status_code == 202
    assert resolved[0]["content"] == content


@pytest.mark.parametrize("action", ["decline", "cancel"])
def test_decline_and_cancel_need_no_answer(
    client: TestClient, resolved: list[dict[str, Any]], action: str
) -> None:
    assert _resolve(client, {"action": action}).status_code == 202
    assert resolved[0]["action"] == action


def test_accept_without_content_still_resolves_a_plain_approval(
    client: TestClient, resolved: list[dict[str, Any]]
) -> None:
    assert _resolve(client, {"action": "accept"}, _PLAIN_ELICITATION).status_code == 202
    assert resolved[0]["action"] == "accept"

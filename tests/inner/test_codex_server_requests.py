"""Codex SDK answers app-server requests so a turn never waits on them."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from omnigent.inner.codex_executor import _CodexAppServerSession

USER_INPUT_REQUEST: dict[str, Any] = {
    "id": 7,
    "method": "item/tool/requestUserInput",
    "params": {
        "threadId": "thread-1",
        "turnId": "turn-1",
        "itemId": "item-1",
        "questions": [
            {
                "id": "framework",
                "header": "Framework",
                "question": "Which framework?",
                "options": [
                    {"label": "React", "description": "Component library"},
                    {"label": "Vue", "description": "Progressive framework"},
                ],
            }
        ],
    },
}


def _session(ask_question_handler: Any = None) -> _CodexAppServerSession:
    session = _CodexAppServerSession(
        codex_path="codex",
        cwd=".",
        env={},
        tool_executor=None,
        ask_question_handler=ask_question_handler,
    )
    session._send_message = AsyncMock()  # type: ignore[method-assign]
    return session


async def _reply_to(session: _CodexAppServerSession, message: dict[str, Any]) -> list[Any]:
    session._start_server_request_reply(message)
    await asyncio.gather(*session._server_request_tasks)
    return [call.args[0] for call in session._send_message.await_args_list]  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_user_input_request_is_answered_by_question_handler() -> None:
    seen: list[dict[str, Any]] = []

    async def handler(tool_input: dict[str, Any]) -> dict[str, Any]:
        seen.append(tool_input)
        return {**tool_input, "answers": {"Which framework?": "Vue"}}

    replies = await _reply_to(_session(handler), USER_INPUT_REQUEST)

    assert replies == [{"id": 7, "result": {"answers": {"framework": {"answers": ["Vue"]}}}}]
    assert seen[0]["questions"][0]["question"] == "Which framework?"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["The user dismissed the question without answering.", None])
async def test_declined_user_input_still_replies_with_no_answers(outcome: Any) -> None:
    async def handler(_tool_input: dict[str, Any]) -> Any:
        return outcome

    replies = await _reply_to(_session(handler), USER_INPUT_REQUEST)

    assert replies == [{"id": 7, "result": {"answers": {}}}]


@pytest.mark.asyncio
async def test_failing_or_missing_handler_still_replies_with_no_answers() -> None:
    async def failing(_tool_input: dict[str, Any]) -> Any:
        raise RuntimeError("boom")

    for session in (_session(failing), _session(None)):
        replies = await _reply_to(session, USER_INPUT_REQUEST)
        assert replies == [{"id": 7, "result": {"answers": {}}}]


@pytest.mark.asyncio
async def test_unknown_server_request_gets_method_not_found() -> None:
    replies = await _reply_to(
        _session(), {"id": "req-9", "method": "item/somethingNew/request", "params": {}}
    )

    assert replies == [
        {
            "id": "req-9",
            "error": {"code": -32601, "message": "Unsupported request: item/somethingNew/request"},
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        {"method": "turn/started", "params": {}},
        {"id": 3, "method": "item/tool/call", "params": {}},
    ],
)
async def test_notifications_and_dynamic_tool_calls_are_not_answered(
    message: dict[str, Any],
) -> None:
    assert await _reply_to(_session(), message) == []


class _FakeProcess:
    returncode = None


@pytest.mark.parametrize(
    ("tools", "disable_native_tools"),
    [
        ([], False),
        ([{"name": "sys_os_shell", "description": "Shell"}], False),
        ([], True),
    ],
)
def test_thread_start_enables_question_tool(
    tools: list[dict[str, str]], disable_native_tools: bool
) -> None:
    async def thread_start_params() -> dict[str, Any]:
        session = _CodexAppServerSession(
            codex_path="codex",
            cwd=".",
            env={},
            tool_executor=None,
            disable_native_tools=disable_native_tools,
        )
        session.start = AsyncMock()  # type: ignore[method-assign]
        session._proc = _FakeProcess()  # type: ignore[assignment]
        session._request = AsyncMock(  # type: ignore[method-assign]
            side_effect=[
                {"result": {"thread": {"id": "thread-1"}}},
                {"result": {"turn": {"id": "turn-1"}}},
            ]
        )

        async def complete() -> None:
            await asyncio.sleep(0.01)
            session._events.put_nowait(
                {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}
            )

        completion = asyncio.create_task(complete())
        _ = [
            event
            async for event in session.run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=tools,  # type: ignore[arg-type]
                system_prompt="",
                model="test-model",
                cwd=".",
                sandbox="workspace-write",
            )
        ]
        await completion
        method, params = session._request.await_args_list[0].args[:2]  # type: ignore[attr-defined]
        assert method == "thread/start"
        return params

    config = asyncio.run(thread_start_params())["config"]

    assert config["features.default_mode_request_user_input"] is True
    assert ("features.unified_exec" in config) is bool(tools or disable_native_tools)

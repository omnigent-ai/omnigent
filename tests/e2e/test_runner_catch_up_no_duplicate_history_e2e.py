"""A server restart must not make a non-native runner re-append its own turns.

The runner records each turn's items in its in-memory history as they happen.
After the tunnel reconnects (server restart, deploy, blip), its catch-up scan
fetches the server's items after a cursor that only moves on history loads, so
it used to append every item of the runner's own recent turns a second time and
the next LLM request carried the duplicated conversation. The scan must add
only what the runner missed, such as a message stored while it was offline.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
from collections import Counter
from pathlib import Path

import httpx
import pytest

from omnigent.entities import MessageData, NewConversationItem
from omnigent.runner._entry import _RUNNER_VERSION, _on_tunnel_reconnect, create_app
from omnigent.runner.app import _session_histories_ref
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from omnigent.runner.transports.ws_tunnel.serve import serve_tunnel
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.live_server import isolated_process_env, terminate_process
from tests._helpers.polling import poll_until, poll_until_async
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    configure_mock_llm,
    get_mock_requests,
    poll_session_until_terminal,
    send_user_message_to_session,
)

_MISSED = "MISSED_WHILE_SERVER_WAS_DOWN"
_AFTER = "Turn after the restart"
_TURNS = ("Turn one", "Turn two reads the inbox", "Turn three")


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(str(block.get("text", "")) for block in content if isinstance(block, dict))


def _key(item: object) -> str | None:
    """Identify a message by role and text, a tool item by type and call id."""
    if not isinstance(item, dict):
        return None
    item_type = item.get("type", "message" if "role" in item else None)
    if item_type == "message":
        return f"{item.get('role')}: {_text(item.get('content'))[:80]}"
    if item_type in ("function_call", "function_call_output"):
        return f"{item_type}: {item.get('call_id')}"
    return None


def _duplicates(items: list[dict]) -> dict[str, int]:
    """Report the messages and tool items present more than once."""
    keys = Counter(key for key in map(_key, items) if key is not None)
    return {key: n for key, n in keys.items() if n > 1}


def _readded(before: list[dict], added: list[dict]) -> list[str]:
    """Items appended after *before* that *before* already held."""
    held = {key for key in map(_key, before) if key is not None}
    return [key for key in map(_key, added) if key is not None and key in held]


def _user_texts(items: list[dict]) -> list[str]:
    return [
        _text(item.get("content"))
        for item in items
        if isinstance(item, dict) and item.get("role") == "user"
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(240)
async def test_server_restart_catch_up_adds_only_missed_items(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock = isolated_mock_llm_server_url
    model = "catch-up-history-model"
    configure_mock_llm(
        mock,
        [
            {"text": "REPLY_ONE"},
            {
                "tool_calls": [
                    {
                        "call_id": "call_catch_up_inbox",
                        "name": "sys_read_inbox",
                        "arguments": "{}",
                    }
                ]
            },
            {"text": "REPLY_TWO"},
            {"text": "REPLY_THREE"},
            {"text": "REPLY_MISSED"},
            {"text": "REPLY_AFTER"},
        ],
        key=model,
    )
    bundle = bundle_files(
        {
            "agent.yaml": json.dumps(
                {
                    "name": "catch-up-history",
                    "prompt": "Return the configured answer.",
                    "executor": {
                        "harness": "openai-agents",
                        "model": model,
                        "auth": {
                            "type": "api_key",
                            "api_key": "mock-key",
                            "base_url": f"{mock}/v1",
                        },
                    },
                }
            ).encode()
        }
    )
    cleanup = {"OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP": "1"}
    token = secrets.token_urlsafe(24)
    with server_runner(tmp_path / "stack", server_env=cleanup, binding_token=token) as stack:
        env = isolated_process_env(
            stack.runner_home,
            {
                **cleanup,
                "RUNNER_SERVER_URL": stack.base_url,
                "OMNIGENT_RUNNER_ID": stack.runner_id,
                "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN": token,
                "OMNIGENT_RUNNER_WORKSPACE": str(stack.workspace),
            },
            None,
        )
        for key in list(os.environ):
            if key.startswith("OMNIGENT") or key == "RUNNER_SERVER_URL":
                monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        app = create_app(auth_resolved=True)
        reconnected = asyncio.Event()
        reconnect = _on_tunnel_reconnect(app.state.catch_up_scan)

        async def catch_up() -> None:
            await reconnect()
            reconnected.set()

        async with app.router.lifespan_context(app):
            tunnel = asyncio.create_task(
                serve_tunnel(
                    app,
                    server_url=stack.base_url,
                    runner_id=stack.runner_id,
                    runner_version=_RUNNER_VERSION,
                    tunnel_token=token,
                    on_reconnect=catch_up,
                )
            )
            try:
                await asyncio.to_thread(stack._wait_ready, runner=True)
                with httpx.Client(
                    base_url=stack.base_url,
                    headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
                    timeout=60,
                ) as client:
                    created = await asyncio.to_thread(
                        post_session_bundle, client.post, "/v1/sessions", bundle
                    )
                    created.raise_for_status()
                    session_id = created.json()["session_id"]
                    await asyncio.to_thread(
                        bind_session_runner,
                        client.patch,
                        stack.base_url,
                        session_id,
                        stack.runner_id,
                    )

                    async def turn(text: str) -> None:
                        response_id = await asyncio.to_thread(
                            send_user_message_to_session,
                            client,
                            session_id=session_id,
                            content=text,
                        )
                        result = await asyncio.to_thread(
                            poll_session_until_terminal,
                            client,
                            session_id=session_id,
                            response_id=response_id,
                            timeout=60,
                        )
                        assert result["status"] == "completed", result
                        await poll_until_async(lambda: session_id not in app.state.active_turns)

                    for text in _TURNS:
                        await turn(text)
                    before = list(_session_histories_ref[session_id])
                    assert any(item.get("type") == "function_call" for item in before), before

                    # Restart the server; while it is down, store a message the runner never sees.
                    store = SqlAlchemyConversationStore(stack.database_uri)

                    def assistant_replies() -> list[str]:
                        return [
                            _text(item.data.content)
                            for item in store.list_items(session_id, limit=100).data
                            if item.type == "message"
                            and getattr(item.data, "role", None) == "assistant"
                        ]

                    replies_before = len(assistant_replies())
                    reconnected.clear()
                    await asyncio.to_thread(terminate_process, stack.server)
                    store.append(
                        session_id,
                        [
                            NewConversationItem(
                                type="message",
                                response_id="resp_missed",
                                data=MessageData(
                                    role="user",
                                    content=[{"type": "input_text", "text": _MISSED}],
                                ),
                            )
                        ],
                    )
                    await asyncio.to_thread(stack.start_server)
                    await asyncio.wait_for(reconnected.wait(), timeout=60)
                    after_catch_up = list(_session_histories_ref[session_id])
                    print(
                        "CATCH-UP HISTORY: "
                        + json.dumps(
                            {
                                "before_restart": len(before),
                                "after_reconnect": len(after_catch_up),
                                "re_added": _readded(before, after_catch_up[len(before) :]),
                            }
                        )
                    )
                    # The missed message is caught up and answered once.
                    await asyncio.to_thread(
                        poll_until,
                        lambda: len(assistant_replies()) >= replies_before + 1,
                        timeout_s=60,
                        interval_s=0.1,
                    )
                    await poll_until_async(lambda: session_id not in app.state.active_turns)
                    await turn(_AFTER)

                    history = list(_session_histories_ref[session_id])
                    requests = await asyncio.to_thread(get_mock_requests, mock, key=model)
                    last_input = requests[-1].get("input") or []
                    print(
                        "AFTER-RESTART TURN: "
                        + json.dumps(
                            {
                                "history_items": len(history),
                                "history_re_added": _readded(before, history[len(before) :]),
                                "llm_input_items": len(last_input),
                                "llm_user_messages": _user_texts(last_input),
                                "llm_duplicated": _duplicates(last_input),
                            }
                        )
                    )
                    # The runner's history keeps its pre-restart items as they were and
                    # gains only new ones: the missed message and the turns after it.
                    assert history[: len(before)] == before
                    assert _readded(before, history[len(before) :]) == []
                    assert _duplicates(last_input) == {}
                    users = _user_texts(last_input)
                    for expected in (*_TURNS, _MISSED, _AFTER):
                        assert sum(expected in text for text in users) == 1, (expected, users)
                    assert sum(_MISSED in text for text in _user_texts(history)) == 1
                    assert "REPLY_MISSED" in assistant_replies()
            finally:
                tunnel.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await tunnel

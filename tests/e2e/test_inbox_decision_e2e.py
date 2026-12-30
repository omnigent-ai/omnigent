"""An answer to an Inbox question reaches the session that asked, even after its host was away.

The agent asks with ``sys_user_inbox_ask`` and its turn ends. The user answers while the
session's host is stopped; the server restarts too. When the host returns, the session
runs again with the answer as its next message, once. The server, host and runner are real
processes; the model is scripted.

    pytest tests/e2e/test_inbox_decision_e2e.py -v
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import httpx
import psutil
import pytest

from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests.e2e.conftest import (
    configure_mock_llm,
    get_mock_requests,
    lookup_agent_id,
    register_inline_agent,
    send_user_message_to_session,
)

_QUESTION = "Which database should carts use?"


@pytest.mark.timeout(300)
def test_an_answer_given_while_the_host_was_away_resumes_the_session(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock = isolated_mock_llm_server_url
    model_env = {"OPENAI_BASE_URL": f"{mock}/v1", "OPENAI_API_KEY": "mock-key"}
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ask, resumed = f"ASK_{uuid.uuid4().hex}", f"RESUMED_{uuid.uuid4().hex}"
    arguments = {
        "title": "Cart storage",
        "context_md": "The cart service needs a store before I write its schema.",
        "questions": [
            {
                "question": _QUESTION,
                "header": "Database",
                "options": [{"label": "Postgres"}, {"label": "Redis"}],
                "recommended": "Postgres",
            }
        ],
    }
    call = {
        "call_id": "call_ask",
        "name": "sys_user_inbox_ask",
        "arguments": json.dumps(arguments),
    }
    with (
        server_runner(
            tmp_path / "stack", server_env={"OMNIGENT_FEATURES": "inbox_decisions"}
        ) as stack,
        httpx.Client(base_url=stack.base_url, timeout=60, trust_env=False) as client,
    ):
        stack.start_host(env=model_env)

        name = register_inline_agent(
            client,
            name=f"asks-{uuid.uuid4().hex[:6]}",
            harness="openai-agents",
            model="gpt-5.4",
            profile="",
            prompt="Follow the user's instruction exactly.",
            mock_llm_base_url=f"{mock}/v1",
        )
        created = client.post(
            "/v1/sessions",
            json={
                "agent_id": lookup_agent_id(client, name),
                "host_id": stack.host_id,
                "workspace": str(workspace),
                "title": "carts",
            },
        )
        created.raise_for_status()
        session_id = created.json()["id"]
        configure_mock_llm(
            mock,
            [{"tool_calls": [call]}, {"text": "I asked; ending my turn."}, {"text": resumed}],
            match=ask,
        )
        send_user_message_to_session(client, session_id=session_id, content=f"{ask} the user.")

        def session() -> dict:
            return client.get(f"/v1/sessions/{session_id}").json()

        def open_items() -> list[dict]:
            return client.get("/v1/inbox/items", params={"status": "unread"}).json()["data"]

        poll_until(lambda: open_items() and session()["status"] == "idle", timeout_s=90)
        [item] = open_items()
        assert (item["kind"], item["source_session_id"]) == ("decision", session_id)

        # A machine that goes to sleep takes the host's runner with it.
        assert stack.host is not None
        family = [stack.host, *psutil.Process(stack.host.pid).children(recursive=True)]
        for process in family:
            process.kill()
        stack.host.wait(timeout=10)
        stack.host = None
        poll_until(lambda: not (session()["runner_online"] or session()["host_online"]))
        answered = client.post(
            f"/v1/sessions/{session_id}/inbox-items/{item['id']}/answer",
            json={"answers": {_QUESTION: "Postgres"}},
        )
        answered.raise_for_status()
        assert answered.json()["delivery"] == "saved"
        assert open_items() == []

        stack.restart_server()
        stack.start_host(env=model_env)

        def transcript() -> str:
            return client.get(f"/v1/sessions/{session_id}/items", params={"limit": 200}).text

        poll_until(lambda: resumed in transcript(), timeout_s=90)
        poll_until(lambda: session()["status"] == "idle")

    answers = [
        request
        for request in get_mock_requests(mock)
        if "[Answer to your Inbox question" in json.dumps(request)
    ]
    assert len(answers) == 1, "the answer started more than one turn"

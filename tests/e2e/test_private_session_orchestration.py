"""Real local host/server/SDK and Codex processes; scripted model, no cloud sandbox."""

import json
import os
import shutil
import tempfile
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import yaml

from dev.repro_env.runtime import write_model_config
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from tests._helpers.native_session import create_native_session
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import (
    bind_session_runner,
    bundle_files,
    create_sub_agent_sessions,
    post_session_bundle,
    send_user_text,
)
from tests.e2e.conftest import (
    configure_mock_llm,
    create_runner_bound_session,
    get_mock_requests,
    lookup_agent_id,
    register_inline_agent,
    set_fallback_mock_llm,
)

_REPO = Path(__file__).resolve().parents[2]


@pytest.mark.min_runner_version("0.28.0")
def test_sibling_requests_a_direct_reply(http_client, live_runner_id, mock_llm_server_url):
    """A worker asks its sibling a question, and the sibling explicitly messages it back."""
    marker = uuid4().hex
    agent = register_inline_agent(
        http_client,
        name=f"peer-{marker[:8]}",
        harness="openai-agents",
        model=f"mock-peer-{marker}",
        profile="",
        prompt="Share relevant findings with the requesting worker.",
        mock_llm_base_url=f"{mock_llm_server_url}/v1",
    )
    parent = create_runner_bound_session(http_client, agent_name=agent, runner_id=live_runner_id)
    asker, peer = create_sub_agent_sessions(
        http_client, agent_id=lookup_agent_id(http_client, agent), parent_id=parent, count=2
    )
    for session in (asker, peer):
        bind_session_runner(http_client.patch, "", session, live_runner_id)

    question = f"Which endpoint serves orders? {marker}"
    answer = f"Use /orders. {marker}"
    for trigger, args in [
        (f"Ask {marker}", {"session_id": peer, "message": question, "request_reply": True}),
        (question, {"session_id": asker, "message": answer}),
    ]:
        call = {
            "name": "sys_session_message",
            "arguments": json.dumps(args),
            "call_id": uuid4().hex,
        }
        configure_mock_llm(
            mock_llm_server_url,
            [{"tool_calls": [call]}, {"text": "Sent"}],
            match=trigger,
            required_tools=["sys_session_message"],
        )
    configure_mock_llm(mock_llm_server_url, [{"text": "Received"}], match=answer)
    send_user_text(http_client, session_id=asker, text=f"Ask {marker}")

    def incoming(session, sender):
        response = http_client.get(f"/v1/sessions/{session}/items")
        response.raise_for_status()
        for item in response.json()["data"]:
            if item.get("role") != "user":
                continue
            for block in item["content"]:
                text = block.get("text", "")
                if text.startswith(f"[Message from session {sender}]\n"):
                    return text
        return None

    poll_until(lambda: incoming(asker, peer), timeout_s=45)
    asked = incoming(peer, asker)
    assert asked and question in asked and f'session_id="{asker}"' in asked
    assert incoming(asker, peer) == f"[Message from session {peer}]\n{answer}"


def _tool_output_payload(output, harness):
    """Parse the JSON payload a tool returned, from the harness's function_call_output format."""
    if harness == "codex-native":
        # Codex wraps MCP content in timing text, and the payload stays JSON-escaped inside it.
        if isinstance(output, list):
            output = "\n".join(part.get("text", "") for part in output)
        content = json.loads(output.split("\nOutput:\n", 1)[-1])
        return json.loads(content[0]["text"]) if isinstance(content, list) else content
    # The openai-agents harness sends each tool result as JSON text.
    return json.loads(output)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("harness", ["openai-agents", "codex-native"])
@pytest.mark.parametrize("orchestration_enabled", [True, False], ids=["default", "kill-switch"])
def test_private_manager_launch_send_read_and_sharing(
    tmp_path, isolated_mock_llm_server_url, harness, orchestration_enabled
):
    if harness == "codex-native" and any(shutil.which(cmd) is None for cmd in ("codex", "tmux")):
        pytest.skip("requires Codex and tmux")
    mock = isolated_mock_llm_server_url
    config = tmp_path / "config"
    write_model_config(config, mock, "claude-sonnet-4-20250514", "gpt-4o")
    base_env = {k: v for k, v in os.environ.items() if k in {"PATH", "LANG", "TMPDIR"}}
    with tempfile.TemporaryDirectory(prefix="orch-native-", dir="/tmp") as native_state:
        env = {
            "OMNIGENT_FEATURES": "sibling_sessions",
            "OMNIGENT_CONFIG_HOME": str(config),
            "OMNIGENT_CODEX_NATIVE_STATE_DIR": native_state,
            "OMNIGENT_DISABLE_CATALOG_LOOKUP": "1",
            "OMNIGENT_NO_UPDATE_CHECK": "1",
            "OMNIGENT_HARNESS_STDERR_ENABLED": "1",
            "OMNIGENT_AUTH_PROVIDER": "header",
            "OMNIGENT_LOCAL_SINGLE_USER": "1",
        }
        with server_runner(
            tmp_path / "stack", server_cwd=_REPO, server_env=env, base_env=base_env
        ) as stack:
            # The server's kill switch must work even when the runner opts in.
            host_features = None if orchestration_enabled else "session_orchestration"
            stack.start_host(env={**env, "OMNIGENT_FEATURES": host_features}, cwd=_REPO)
            with httpx.Client(base_url=stack.base_url, timeout=60, trust_env=False) as client:
                poll_until(
                    lambda: [
                        h
                        for h in client.get("/v1/hosts").json().get("hosts", [])
                        if h.get("status") == "online"
                    ],
                    timeout_s=45,
                )
                host_id = client.get("/v1/hosts").json()["hosts"][0]["host_id"]
                set_fallback_mock_llm(
                    mock, key="_policy_llm_", text='{"action":"allow","reason":""}'
                )
                set_fallback_mock_llm(
                    mock,
                    key="codex-auto-review",
                    text=(
                        '{"risk_level":"low","user_authorization":"high",'
                        '"outcome":"allow","rationale":"Isolated test"}'
                    ),
                )

                def configure(marker, responses):
                    configure_mock_llm(
                        mock,
                        responses,
                        match=marker,
                        required_tools=[
                            "mcp__omnigent" if harness == "codex-native" else "sys_session_message"
                        ],
                    )

                def tool(name, args, call_id):
                    result = {"name": name, "arguments": json.dumps(args), "call_id": call_id}
                    if harness == "codex-native":
                        result["namespace"] = "mcp__omnigent"
                    return result

                def tool_results(call_id):
                    return [
                        entry
                        for request in get_mock_requests(mock)
                        for entry in request.get("input", request.get("messages", []))
                        if isinstance(entry, dict)
                        and (
                            (
                                entry.get("type") == "function_call_output"
                                and entry.get("call_id") == call_id
                            )
                            or (
                                entry.get("role") == "tool"
                                and entry.get("tool_call_id") == call_id
                            )
                        )
                    ]

                def items(session):
                    response = client.get(f"/v1/sessions/{session}/items", params={"limit": 100})
                    response.raise_for_status()
                    return response.json()["data"]

                def wait_text(session, text):
                    return poll_until(lambda: text in json.dumps(items(session)), timeout_s=90)

                def send(session, text):
                    response = client.post(
                        f"/v1/sessions/{session}/events",
                        json={
                            "type": "message",
                            "data": {
                                "role": "user",
                                "content": [{"type": "input_text", "text": text}],
                            },
                        },
                    )
                    assert response.status_code == 202, response.text

                def wait_for_omnigent_tools(session, label):
                    # Codex can take a turn before its omnigent MCP tools are listed. The probe
                    # has no mock queue, so it cannot shadow later scripted matches.
                    if harness != "codex-native":
                        return
                    probe = f"OMNIGENT_TOOLS_PROBE_{label}"
                    send(session, probe)
                    seen_requests = 0

                    def tools_ready():
                        nonlocal seen_requests
                        snapshot = client.get(f"/v1/sessions/{session}").json()
                        if snapshot["status"] != "idle" or snapshot.get("pending_inputs"):
                            return False
                        requests = [r for r in get_mock_requests(mock) if probe in json.dumps(r)]
                        if any(
                            t.get("name") == "mcp__omnigent"
                            for r in requests
                            for t in r.get("tools", [])
                        ):
                            return True
                        if len(requests) > seen_requests:
                            seen_requests = len(requests)
                            send(session, probe)
                        return False

                    poll_until(tools_ready, timeout_s=90)

                sessions = []
                for title in ("Manager", "Worker"):
                    metadata = {
                        "title": title,
                        "host_id": host_id,
                        "workspace": str(stack.workspace),
                    }
                    if harness == "codex-native":
                        # Codex's own default asks before each Omnigent tool call;
                        # the mocked automatic reviewer approves them instead.
                        metadata["terminal_launch_args"] = PERMISSION_LAUNCH_ARGS["codex-native"][
                            "approve-for-me"
                        ]
                        created = create_native_session(
                            client,
                            stack.base_url,
                            harness="codex",
                            model="gpt-4o",
                            metadata=metadata,
                        )
                    else:
                        spec = {
                            "name": title.lower(),
                            "prompt": "Coordinate session work.",
                            "spawn": True,
                            "executor": {
                                "harness": harness,
                                "model": "gpt-4o",
                                "auth": {
                                    "type": "api_key",
                                    "api_key": "mock-key",
                                    "base_url": f"{mock}/v1",
                                },
                            },
                            "skills_filter": "none",
                        }
                        response = post_session_bundle(
                            client.post,
                            "/v1/sessions",
                            bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
                            metadata=metadata,
                        )
                        response.raise_for_status()
                        created = response.json()
                    sessions.append(created["session_id"])
                manager, worker = sessions
                wait_for_omnigent_tools(manager, "MANAGER")
                wait_for_omnigent_tools(worker, "WORKER")
                if not orchestration_enabled:
                    configure("BEFORE_SWITCH_TASK", [{"text": "BEFORE_SWITCH_RESULT"}])
                    configure(
                        "MANAGER_BEFORE_SWITCH",
                        [
                            {
                                "tool_calls": [
                                    tool(
                                        "sys_session_message",
                                        {"session_id": worker, "message": "BEFORE_SWITCH_TASK"},
                                        "before-switch",
                                    )
                                ]
                            },
                            {"text": "BEFORE_SWITCH_SENT"},
                        ],
                    )
                    send(manager, "MANAGER_BEFORE_SWITCH")
                    wait_text(manager, "BEFORE_SWITCH_SENT")
                    wait_text(worker, "BEFORE_SWITCH_RESULT")
                    manager_runner = client.get(f"/v1/sessions/{manager}").json()["runner_id"]
                    stack.restart_server(
                        env={"OMNIGENT_FEATURES": "sibling_sessions,-session_orchestration"}
                    )
                    poll_until(
                        lambda: (
                            client.get(f"/v1/runners/{manager_runner}/status").json().get("online")
                        ),
                        timeout_s=45,
                    )
                    agent = client.get(f"/v1/sessions/{worker}").json()["agent_id"]
                    calls = [
                        tool(
                            "sys_session_message",
                            {"session_id": worker, "message": "MUST_NOT_DELIVER"},
                            "disabled-message",
                        ),
                        tool(
                            "sys_session_create",
                            {"agent_id": agent, "placement": "same_host"},
                            "disabled-same-host",
                        ),
                        tool(
                            "sys_session_create",
                            {"agent_id": agent, "placement": "managed"},
                            "disabled-managed",
                        ),
                        tool("sys_session_get_info", {"session_id": worker}, "allowed-read"),
                    ]
                    configure(
                        "MANAGER_BEFORE_SWITCH_KILL_SWITCH",
                        [{"tool_calls": [call]} for call in calls]
                        + [{"text": "KILL_SWITCH_CHECKED"}],
                    )
                    send(manager, "MANAGER_BEFORE_SWITCH_KILL_SWITCH")
                    wait_text(manager, "KILL_SWITCH_CHECKED")
                    for call_id in ("disabled-message", "disabled-same-host", "disabled-managed"):
                        assert "Session orchestration is disabled" in json.dumps(
                            tool_results(call_id)
                        )
                    read = json.dumps(tool_results("allowed-read"))
                    assert worker in read and "session_id" in read
                    assert "MUST_NOT_DELIVER" not in json.dumps(items(worker))
                    rows = client.get("/v1/sessions", params={"visibility": "mine"}).json()["data"]
                    assert {row["id"] for row in rows} == {manager, worker}
                    return
                shared = client.put(
                    f"/v1/sessions/{worker}/permissions",
                    json={"user_id": "editor@example.test", "level": 2},
                )
                assert shared.status_code == 200, shared.text
                configure("WORKER_TASK", [{"text": "WORKER_RESULT"}])
                configure(
                    "MANAGER_SEND",
                    [
                        {
                            "tool_calls": [
                                tool(
                                    "sys_session_message",
                                    {"session_id": worker, "message": "WORKER_TASK"},
                                    "send",
                                )
                            ]
                        },
                        {"text": "MANAGER_SENT"},
                    ],
                )
                send(manager, "MANAGER_SEND")
                wait_text(manager, "MANAGER_SENT")
                wait_text(worker, "WORKER_RESULT")
                assert "WORKER_RESULT" not in json.dumps(items(manager)), (
                    "No automatic reply forwarding"
                )
                configure(
                    "MANAGER_SEND_READ",
                    [
                        {
                            "tool_calls": [
                                tool(
                                    "sys_session_get_history", {"conversation_id": worker}, "read"
                                )
                            ]
                        },
                        {"text": "MANAGER_READ"},
                    ],
                )
                send(manager, "MANAGER_SEND_READ")
                wait_text(manager, "MANAGER_READ")
                assert "WORKER_RESULT" in json.dumps(get_mock_requests(mock)), (
                    "History reaches the model"
                )

                agent = client.get(f"/v1/sessions/{worker}").json()["agent_id"]
                # A session the manager starts is filed beside it, in its project.
                project = client.post("/v1/projects", json={"name": "Orchestration"})
                assert project.status_code == 200, project.text
                project_id = project.json()["id"]
                filed = client.patch(f"/v1/sessions/{manager}", json={"project_id": project_id})
                assert filed.status_code == 200, filed.text
                configure("NEW_WORKER_TASK", [{"text": "NEW_WORKER_RESULT"}])
                configure(
                    "MANAGER_SEND_READ_CREATE",
                    [
                        {
                            "tool_calls": [
                                tool(
                                    "sys_session_create",
                                    {
                                        "agent_id": agent,
                                        "placement": "same_host",
                                        "title": "Independent worker",
                                        "message": "NEW_WORKER_TASK",
                                    },
                                    "create",
                                )
                            ]
                        },
                        {"text": "MANAGER_CREATED"},
                    ],
                )
                send(manager, "MANAGER_SEND_READ_CREATE")
                wait_text(manager, "MANAGER_CREATED")
                rows = client.get("/v1/sessions", params={"visibility": "mine"}).json()["data"]
                created = next(row for row in rows if row["title"] == "Independent worker")
                created = client.get(f"/v1/sessions/{created['id']}").json()
                assert created["parent_session_id"] is None
                assert created["labels"]["omnigent.created_by_session_id"] == manager
                assert created["project_id"] == project_id
                assert created["host_id"] == host_id
                wait_text(created["id"], "NEW_WORKER_RESULT")
                grants = client.get(f"/v1/sessions/{created['id']}/permissions").json()[
                    "permissions"
                ]
                assert [g["user_id"] for g in grants] == ["local"]

                configure(
                    "MANAGER_SEND_READ_CREATE_FIND",
                    [
                        {"tool_calls": [tool("sys_session_list", {}, "creator-list")]},
                        {
                            "tool_calls": [
                                tool(
                                    "sys_session_get_info",
                                    {"session_id": created["id"]},
                                    "creator-info",
                                )
                            ]
                        },
                        {"text": "CREATOR_FOUND"},
                    ],
                )
                send(manager, "MANAGER_SEND_READ_CREATE_FIND")
                wait_text(manager, "CREATOR_FOUND")
                for call_id in ("creator-list", "creator-info"):
                    results = tool_results(call_id)
                    assert results
                    output = results[-1].get("output", results[-1].get("content"))
                    payload = _tool_output_payload(output, harness)
                    discovered_worker = (
                        next(
                            row
                            for row in payload["sessions"]
                            if row["session_id"] == created["id"]
                        )
                        if call_id == "creator-list"
                        else payload
                    )
                    assert discovered_worker["session_id"] == created["id"]
                    assert discovered_worker["created_by_session_id"] == manager

                before_managed = {
                    row["id"]
                    for row in client.get("/v1/sessions", params={"visibility": "mine"}).json()[
                        "data"
                    ]
                }
                configure(
                    "MANAGER_SEND_READ_CREATE_MANAGED",
                    [
                        {
                            "tool_calls": [
                                tool(
                                    "sys_session_create",
                                    {"agent_id": agent, "placement": "managed"},
                                    "managed",
                                )
                            ]
                        },
                        {"text": "MANAGED_UNAVAILABLE"},
                    ],
                )
                send(manager, "MANAGER_SEND_READ_CREATE_MANAGED")
                wait_text(manager, "MANAGED_UNAVAILABLE")
                assert "Managed sandboxes are unavailable" in json.dumps(get_mock_requests(mock))
                assert {
                    row["id"]
                    for row in client.get("/v1/sessions", params={"visibility": "mine"}).json()[
                        "data"
                    ]
                } == before_managed

                # An editor can already steer the manager, so its messages reach workers too.
                shared = client.put(
                    f"/v1/sessions/{manager}/permissions",
                    json={"user_id": "bob", "level": 2},
                )
                assert shared.status_code == 200, shared.text
                configure(
                    "MANAGER_SEND_READ_CREATE_MANAGED_BLOCK",
                    [
                        {
                            "tool_calls": [
                                tool(
                                    "sys_session_message",
                                    {"session_id": worker, "message": "EDITOR_MESSAGE_DELIVERS"},
                                    "delivered",
                                )
                            ]
                        },
                        {"text": "MANAGER_EDITOR_SENT"},
                    ],
                )
                send(manager, "MANAGER_SEND_READ_CREATE_MANAGED_BLOCK")
                wait_text(manager, "MANAGER_EDITOR_SENT")
                # The editor's send is accepted: its own result is queued or has an item.
                delivered_results = tool_results("delivered")
                assert delivered_results
                delivered = _tool_output_payload(
                    delivered_results[-1].get("output", delivered_results[-1].get("content")),
                    harness,
                )
                assert delivered.get("queued") is True or "item_id" in delivered
                model_requests = json.dumps(get_mock_requests(mock))
                # No owner-private refusal reached the model.
                # Compare a short list, so a failure doesn't diff the whole request log.
                refusals = [
                    phrase
                    for phrase in ("private tools or data", "access cannot send messages")
                    if phrase in model_requests
                ]
                assert refusals == []

                configure(
                    "SCHEDULED_MANAGER_TASK",
                    [
                        {
                            "tool_calls": [
                                tool(
                                    "sys_session_message",
                                    {
                                        "session_id": worker,
                                        "message": "SCHEDULED_DELIVERED",
                                    },
                                    "scheduled-message",
                                )
                            ]
                        },
                        {
                            "tool_calls": [
                                tool(
                                    "sys_session_create",
                                    {"agent_id": agent, "placement": "same_host"},
                                    "scheduled-create",
                                )
                            ]
                        },
                        {"text": "SCHEDULED_MANAGER_DONE"},
                    ],
                )
                response = client.post(
                    "/v1/scheduled-tasks",
                    json={
                        "name": "Scheduled worker",
                        "prompt": "SCHEDULED_MANAGER_TASK",
                        "rrule": "FREQ=DAILY",
                        "timezone": "UTC",
                        "agent_id": agent,
                        "host_id": host_id,
                        "workspace": str(stack.workspace),
                        # Nobody watches an automation's turn, so Codex's own
                        # default would park on the first Omnigent tool call.
                        **(
                            {"permission_mode": "approve-for-me"}
                            if harness == "codex-native"
                            else {}
                        ),
                    },
                )
                assert response.status_code == 200, response.text
                task_id = response.json()["id"]
                response = client.post(f"/v1/scheduled-tasks/{task_id}/run")
                assert response.status_code == 202, response.text
                poll_until(
                    lambda: (
                        client.get(f"/v1/scheduled-tasks/{task_id}")
                        .json()
                        .get("last_run_conversation_id")
                    ),
                    timeout_s=60,
                )
                scheduled = client.get(f"/v1/scheduled-tasks/{task_id}").json()[
                    "last_run_conversation_id"
                ]
                # An automation run messages the owner's worker and starts one of its own.
                wait_text(scheduled, "SCHEDULED_MANAGER_DONE")
                wait_text(worker, "SCHEDULED_DELIVERED")
                after_scheduled = {
                    row["id"]
                    for row in client.get("/v1/sessions", params={"visibility": "mine"}).json()[
                        "data"
                    ]
                }
                assert scheduled in after_scheduled
                assert len(after_scheduled - before_managed - {scheduled}) == 1

                fork = client.post(
                    f"/v1/sessions/{manager}/fork",
                    json={"side_chat": True, "title": "Private side chat"},
                )
                assert fork.status_code == 201, fork.text
                side_chat = fork.json()["id"]
                grants = client.get(f"/v1/sessions/{side_chat}/permissions").json()["permissions"]
                assert [g["user_id"] for g in grants] == ["local"]
                bound = client.patch(
                    f"/v1/sessions/{side_chat}",
                    json={"runner_id": client.get(f"/v1/sessions/{manager}").json()["runner_id"]},
                )
                assert bound.status_code == 200, bound.text
                configure(
                    "MANAGER_SEND_READ_CREATE_MANAGED_BLOCK_SIDE_CHAT",
                    [
                        {
                            "tool_calls": [
                                tool(
                                    "sys_session_message",
                                    {
                                        "session_id": worker,
                                        "message": "SIDE_CHAT_MESSAGE_DELIVERS",
                                    },
                                    "side-chat-message",
                                )
                            ]
                        },
                        {"text": "SIDE_CHAT_SENT"},
                    ],
                )
                send(side_chat, "MANAGER_SEND_READ_CREATE_MANAGED_BLOCK_SIDE_CHAT")
                wait_text(side_chat, "SIDE_CHAT_SENT")
                # Native tool results reach the model without entering the UI transcript.
                side_chat_results = tool_results("side-chat-message")
                assert any(
                    _tool_output_payload(entry["output"], harness).get("queued") is True
                    for entry in side_chat_results
                )

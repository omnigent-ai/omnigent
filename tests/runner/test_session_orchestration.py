"""Tool wire contracts, native discovery, and uncertain delivery handling."""

import asyncio
import errno
import json
import socket
import struct
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from omnigent.host.frames import CAP_LONG_SESSION_MESSAGES, HOST_CAPABILITIES
from omnigent.runner import tool_dispatch
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.session_message import (
    _MIN_ATTEMPT_S,
    SESSION_MESSAGE_SEND_BUDGET_S,
    execute_message_tool,
)
from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas, execute_tool
from omnigent.session_host import SessionRoutingTransport
from omnigent.spec.types import AgentSpec
from omnigent.tools.builtins.session_message import (
    LAUNCH_FAILED_MESSAGE_PREFIX,
    LEGACY_SESSION_MESSAGE_MAX_CHARS,
    PEER_SEND_WAKE_WAIT_S,
    SESSION_MESSAGE_MAX_CHARS,
)
from omnigent.util import http_retry


@pytest.mark.parametrize("spec", [AgentSpec(spec_version=1), None])
@pytest.mark.parametrize("runner_features", [None, "peer_session_messaging"])
def test_native_message_schema(spec, runner_features, monkeypatch):
    if runner_features is None:
        monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_FEATURES", runner_features)
    schemas = build_native_relay_tool_schemas(spec)
    schema = next(s for s in schemas if s["name"] == "sys_session_message")
    assert schema["parameters"]["required"] == ["session_id", "message"]
    assert schema["parameters"]["properties"]["message"]["maxLength"] == SESSION_MESSAGE_MAX_CHARS


def test_hosts_advertise_long_session_messages():
    # Automation forms allow long instructions only on hosts with this token.
    assert SESSION_MESSAGE_MAX_CHARS == 32_000
    assert CAP_LONG_SESSION_MESSAGES in HOST_CAPABILITIES


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["lead", "orchestrator"])
@pytest.mark.parametrize("registered", [False, True])
async def test_message_alias_is_resolved_by_server_and_preserves_unsupported_result(
    alias, registered
):
    requests = []
    invalid = "Provide a valid session_id (UUID or numeric managed ID)"

    def respond(request):
        requests.append(request)
        if registered:
            return httpx.Response(202, json={"queued": True})
        return httpx.Response(400, json={"error": {"code": "invalid_input", "message": invalid}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_message",
                arguments=json.dumps({"session_id": alias, "message": "Slack request"}),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert [str(request.url) for request in requests] == [
        f"http://server/v1/sessions/{alias}/events"
    ]
    assert requests[0].headers[ORCHESTRATION_SOURCE_HEADER] == "manager"
    assert result == (
        {"queued": True} if registered else {"error": invalid, "delivery": "refused"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "acknowledgement",
    [
        {"queued": True, "delivery_state": "buffered_pending_approval"},
        {"queued": True},
    ],
    ids=["delivery-state", "older-server"],
)
async def test_message_tool_preserves_acknowledgement_and_older_server_shape(acknowledgement):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(202, json=acknowledgement)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_message_tool(
                {"session_id": uuid4().hex, "message": "Work"}, client, "manager"
            )
        )

    assert result == acknowledgement
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "details",
    [None, {"item_id": "stored-message"}],
    ids=["older-server-no-details", "older-server-item-id-only"],
)
async def test_message_tool_surfaces_persisted_runner_offline_acknowledgement(details):
    item_id = "stored-message"

    def respond(request):
        error = {
            "code": "runner_unavailable",
            "message": (
                "Runner is unreachable; message was persisted but could not be delivered."
            ),
        }
        if details is not None:
            error["details"] = details
        return httpx.Response(503, json={"error": error})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_message_tool(
                {"session_id": uuid4().hex, "message": "Work"}, client, "manager"
            )
        )

    assert result["queued"] is True
    assert result["delivery_state"] == "queued_runner_offline"
    assert result["detail"] == "Queued for delivery when the session reconnects"
    assert result.get("item_id") == (item_id if details is not None else None)


@pytest.mark.asyncio
async def test_buffer_full_refusal_with_persisted_item_id_is_not_retried():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            429,
            json={
                "error": {
                    "code": "rate_limited",
                    "message": "The runner message buffer is full.",
                    "details": {"item_id": "stored-message", "reason": "buffer_full"},
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_message_tool(
                {"session_id": uuid4().hex, "message": "Work"}, client, "manager"
            )
        )

    assert result["delivery"] == "unconfirmed"
    assert result["item_id"] == "stored-message"
    assert "do not resend" in result["detail"]
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["lead", "orchestrator"])
async def test_alias_routing_refusal_retries_without_caching_a_destination(alias):
    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER

    requests = []

    def respond(request):
        requests.append((str(request.url), request.headers.get(OMNIGENT_SLICE_KEY_HEADER)))
        if len(requests) % 2:
            return httpx.Response(
                400, json={"error": {"code": "wrong_replica", "slice_key": "router-host"}}
            )
        return httpx.Response(202, json={"queued": True})

    async with httpx.AsyncClient(
        transport=SessionRoutingTransport(transport=httpx.MockTransport(respond)),
        base_url="http://server",
    ) as client:
        for _ in range(2):
            result = json.loads(
                await execute_tool(
                    tool_name="sys_session_message",
                    arguments=json.dumps({"session_id": alias, "message": "Slack request"}),
                    server_client=client,
                    conversation_id="manager",
                )
            )
            assert result == {"queued": True}
    assert requests == [
        (f"http://server/v1/sessions/{alias}/events", key)
        for key in (None, "router-host", None, "router-host")
    ]


def test_create_schema_exposes_project_name_and_permission_mode():
    schemas = build_native_relay_tool_schemas(AgentSpec(spec_version=1, spawn=True))
    schema = next(s for s in schemas if s["name"] == "sys_session_create")
    # The schema forbids unlisted properties, so each argument must be declared.
    assert schema["parameters"]["additionalProperties"] is False
    assert schema["parameters"]["properties"]["project_name"]["type"] == "string"
    assert schema["parameters"]["properties"]["permission_mode"]["type"] == "string"
    assert schema["parameters"]["properties"]["project_id"]["type"] == "string"
    assert schema["parameters"]["properties"]["workflow_id"]["type"] == "string"


@pytest.mark.asyncio
# None is an older server, which omits the field.
@pytest.mark.parametrize("advertised", [True, False, None])
async def test_create_sends_permission_mode_only_to_a_server_that_applies_it(advertised):
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/v1/info":
            info = {} if advertised is None else {"session_create_permission_modes": advertised}
            return httpx.Response(200, json=info)
        return httpx.Response(201, json={"id": "conv_worker", "agent_id": "worker"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {
                        "agent_id": "worker",
                        "placement": "same_host",
                        "permission_mode": "approve-for-me",
                    }
                ),
                server_client=client,
                conversation_id="manager",
            )
        )

    posts = [request for request in requests if request.method == "POST"]
    if advertised:
        assert result["conversation_id"] == "conv_worker", result
        assert json.loads(posts[0].content)["permission_mode"] == "approve-for-me"
    else:
        # An older server would drop the field and start the session in its default mode.
        assert "can't set a new session's permission_mode" in result["error"]
        assert posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({"agent_id": "worker", "permission_mode": ""}, "nonempty string"),
        ({"agent_id": "worker", "permission_mode": 1}, "nonempty string"),
        ({"config_path": "agent.yaml", "permission_mode": "auto"}, "requires agent_id"),
        ({"agent_id": "worker", "workflow_id": " "}, "nonempty string"),
        ({"agent_id": "worker", "workflow_id": 1}, "nonempty string"),
        ({"config_path": "agent.yaml", "workflow_id": uuid4().hex}, "requires agent_id"),
    ],
)
async def test_create_refuses_unusable_permission_mode_or_workflow_id(arguments, error):
    def unexpected(request):
        pytest.fail("A refused option must not reach the server")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unexpected), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(arguments),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert error in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["child", "same_host"])
# None is an older server, which omits the capability.
@pytest.mark.parametrize(
    ("advertised", "workflows", "error"),
    [
        (True, True, None),
        (None, True, "can't start a session as a workflow run"),
        (True, False, "Workflows are disabled"),
    ],
)
async def test_create_sends_workflow_id_only_to_a_server_that_starts_the_run(
    placement, advertised, workflows, error
):
    requests = []
    workflow_id = uuid4().hex

    def respond(request):
        requests.append(request)
        if request.url.path == "/v1/info":
            info = {"features": {"workflows": workflows}}
            if advertised is not None:
                info["session_create_workflow_id"] = advertised
            return httpx.Response(200, json=info)
        return httpx.Response(201, json={"id": "conv_worker", "agent_id": "worker"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {"agent_id": "worker", "placement": placement, "workflow_id": workflow_id}
                ),
                server_client=client,
                conversation_id="manager",
            )
        )

    posts = [request for request in requests if request.method == "POST"]
    if error is None:
        assert result["conversation_id"] == "conv_worker", result
        assert json.loads(posts[0].content)["workflow_id"] == workflow_id
    else:
        assert error in result["error"]
        assert posts == []


@pytest.mark.parametrize("spec", [AgentSpec(spec_version=1), None])
def test_runner_can_hide_native_message_tool(spec, monkeypatch):
    monkeypatch.setenv("OMNIGENT_FEATURES", "-peer_session_messaging")
    names = {s["name"] for s in build_native_relay_tool_schemas(spec)}
    assert "sys_session_message" not in names
    assert "sys_session_get_info" in names


@pytest.mark.asyncio
@pytest.mark.parametrize("own_child", [False, True])
async def test_runner_disabled_message_never_contacts_server(monkeypatch, own_child):
    from omnigent.runner import subagent_work

    monkeypatch.setenv("OMNIGENT_FEATURES", "-peer_session_messaging")
    target = uuid4().hex
    if own_child:
        # A direct child would otherwise get a dispatch before the send.
        subagent_work.register_child_session(
            target,
            parent_session_id="manager",
            title="worker:task",
            tool="worker",
            session_name="task",
        )

    def unexpected(request):
        pytest.fail("Disabled peer messaging must not send an HTTP request")

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(unexpected), base_url="http://server"
        ) as client:
            result = json.loads(
                await execute_tool(
                    tool_name="sys_session_message",
                    arguments=json.dumps({"session_id": target, "message": "Work"}),
                    server_client=client,
                    conversation_id="manager",
                )
            )
    finally:
        subagent_work.unregister_child_session(target)
    assert subagent_work.get_subagent_work(target) is None
    assert result == {
        "error": "Messaging other sessions is disabled on this runner",
        "delivery": "refused",
    }


@pytest.mark.asyncio
async def test_cancelled_message_to_own_child_ends_its_hold():
    """A send cancelled mid-post holds no later report and tracks no turn, as on the peer path."""
    from omnigent.runner import subagent_work

    child_id = uuid4().hex
    posted = asyncio.Event()
    subagent_work.register_child_session(
        child_id,
        parent_session_id="manager",
        title="worker:task",
        tool="worker",
        session_name="task",
    )

    async def respond(request):
        if request.method == "POST":
            posted.set()
            await asyncio.Event().wait()
        return httpx.Response(200, json={})

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond), base_url="http://server"
        ) as client:
            send = asyncio.ensure_future(
                execute_tool(
                    tool_name="sys_session_message",
                    arguments=json.dumps({"session_id": child_id, "message": "Work"}),
                    server_client=client,
                    conversation_id="manager",
                )
            )
            await asyncio.wait_for(posted.wait(), timeout=5.0)
            send.cancel()
            with pytest.raises(asyncio.CancelledError):
                await send
        assert child_id not in subagent_work._message_send_holds
        assert subagent_work.get_subagent_work(child_id) is None
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work.unregister_child_session(child_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("placement", "profile", "capability", "numeric_id"),
    [
        *[
            (placement, profile, "enabled", False)
            for placement in ("child", "same_host", "managed")
            for profile in (
                None,
                {
                    "sandbox_provider": "company",
                    "sandbox_profile_id": "build",
                    "sandbox_profile_revision": "v1",
                },
                {"sandbox_profile_revision": "v1"},
                {"sandbox_provider": ""},
                {"sandbox_profile_id": " "},
                {"sandbox_profile_revision": ""},
            )
        ],
        *[
            ("managed", {"sandbox_profile_id": "build"}, capability, False)
            for capability in (
                "enabled",
                "missing",
                "disabled",
                "malformed",
                "non_bool",
                "timeout",
                "unavailable",
                "invalid_json",
            )
        ],
        *[
            ("managed", {"sandbox_provider": "company"}, capability, False)
            for capability in ("missing", "disabled")
        ],
        pytest.param("same_host", None, "enabled", True, id="same-host-managed-id"),
    ],
)
async def test_create_placement(placement, monkeypatch, profile, capability, numeric_id):
    from omnigent.runner import subagent_work

    session_id = "1234567890123456" if numeric_id else uuid4().hex
    register = Mock()
    monkeypatch.setattr(subagent_work, "register_child_session", register)
    register_work = Mock()
    monkeypatch.setattr(subagent_work, "register_subagent_work", register_work)
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/v1/info":
            if capability == "timeout":
                raise httpx.ReadTimeout("Capability lookup timed out")
            if capability == "unavailable":
                return httpx.Response(503)
            if capability == "invalid_json":
                return httpx.Response(200, text="Unavailable")
            info = {"request_managed_sandbox_host_id": True, "sibling_sessions": True}
            if capability != "missing":
                info["features"] = {
                    "enabled": {"sandbox_profiles": True},
                    "disabled": {"sandbox_profiles": False},
                    "malformed": [],
                    "non_bool": {"sandbox_profiles": "true"},
                }[capability]
            return httpx.Response(200, json=info)
        if request.url.path.endswith("/events"):
            return httpx.Response(202, json={"queued": True})
        if request.method == "GET":
            return httpx.Response(200, json={"id": session_id, "parent_session_id": "manager"})
        return httpx.Response(
            201, json={"id": session_id, "agent_id": "worker", "family": {"id": "manager"}}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {
                        "agent_id": "worker",
                        "placement": placement,
                        "message": "Start",
                        "title": "Worker task",
                        **(profile or {}),
                    }
                ),
                server_client=client,
                conversation_id="manager",
            )
        )
    if profile and placement != "managed":
        assert "requires placement='managed'" in result["error"]
        assert requests == []
        return
    if profile and any(not value.strip() for value in profile.values()):
        assert "nonempty strings" in result["error"]
        assert requests == []
        return
    if profile and "sandbox_profile_revision" in profile and "sandbox_profile_id" not in profile:
        assert "requires sandbox_profile_id" in result["error"]
        assert requests == []
        return
    if profile and profile.get("sandbox_profile_id") and capability != "enabled":
        assert "error" in result, result
        assert [(request.method, request.url.path) for request in requests] == [
            ("GET", "/v1/info")
        ]
        register.assert_not_called()
        return
    assert "error" not in result, result
    requests = [request for request in requests if request.url.path != "/v1/info"]
    assert result["conversation_id"] == session_id
    body = json.loads(requests[0].content)
    assert not {"project_id", "workspace", "git"} & body.keys()
    if placement == "child":
        assert [(request.method, request.url.path) for request in requests] == [
            ("POST", "/v1/sessions"),
            ("GET", "/v1/sessions/manager"),
            ("GET", f"/v1/sessions/{session_id}"),
            ("PATCH", f"/v1/sessions/{session_id}"),
            ("POST", f"/v1/sessions/{session_id}/events"),
        ]
        assert body["parent_session_id"] == "manager"
        assert register.call_args.kwargs["parent_session_id"] == "manager"
        assert register_work.call_args.kwargs["parent_session_id"] == "manager"
    else:
        assert requests[0].url.path == "/v1/sessions/orchestrated"
        assert "parent_session_id" not in body
        assert requests[0].headers[ORCHESTRATION_SOURCE_HEADER] == "manager"
        assert result["kind"] == "default"
        assert result["family"] == {"id": "manager"}
        assert result["agent_id"] == "worker"
        assert len(requests) == (2 if placement == "same_host" else 1)
        assert result["title"] == "Worker task"
        assert result["project_id"] is None
        assert result["project_name"] is None
        register.assert_not_called()
    if placement == "managed":
        if profile:
            assert all(body[key] == value for key, value in profile.items())
        else:
            assert "sandbox_provider" not in body
        assert body["host_type"] == "managed"
        assert len(body["host_id"]) == 32
        assert body["initial_input"]["data"]["content"][0]["text"] == "Start"
        assert "initial_items" not in body
    elif placement == "child":
        assert "initial_items" not in body
        assert json.loads(requests[-1].content)["data"]["content"][0]["text"] == "Start"
    else:
        assert "initial_items" not in body
        assert requests[1].url.path == f"/v1/sessions/{session_id}/events"
        assert json.loads(requests[1].content)["data"]["message"] == "Start"
        assert result["initial_message"] == {"queued": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["same_host", "managed"])
@pytest.mark.parametrize("status", [404, 405])
async def test_independent_creation_does_not_fall_back_on_unsupported_server(placement, status):
    requests = []

    def unsupported(request):
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"sibling_sessions": True})
        requests.append(request)
        return httpx.Response(status, json={"detail": "Unsupported route"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unsupported), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": "worker", "placement": placement}),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert "unavailable on this server" in result["error"]
    assert [r.url.path for r in requests] == ["/v1/sessions/orchestrated"]


@pytest.mark.asyncio
async def test_managed_creation_respects_current_host_policy_before_posting():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "sibling_sessions": True,
                "sibling_session_destinations": "current_host",
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": "worker", "placement": "managed"}),
                server_client=client,
                conversation_id="manager",
            )
        )

    assert "only allows Add nested agent on the current host" in result["error"]
    assert [(request.method, request.url.path) for request in requests] == [("GET", "/v1/info")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["timeout", "non_json", "null", "list", "empty", "non_bool", 408, 503]
)
@pytest.mark.parametrize("after_routing", [False, True])
async def test_message_timeout_is_not_retried(failure, after_routing):
    requests = []

    def timeout(request):
        if request.method == "GET":
            return httpx.Response(200, json={"host_id": "worker"})
        requests.append(request)
        if after_routing and len(requests) == 1:
            return httpx.Response(400, json={"error": {"code": "wrong_replica"}})
        if failure == "non_json":
            return httpx.Response(202, text="Accepted")
        if failure in ("null", "list"):
            return httpx.Response(202, text="null" if failure == "null" else "[]")
        if failure in ("empty", "non_bool"):
            return httpx.Response(202, json={} if failure == "empty" else {"queued": 1})
        if isinstance(failure, int):
            return httpx.Response(failure)
        raise httpx.ReadTimeout("uncertain")

    async with httpx.AsyncClient(
        transport=SessionRoutingTransport(transport=httpx.MockTransport(timeout)),
        base_url="http://server",
    ) as client:
        result = await execute_tool(
            tool_name="sys_session_message",
            arguments=json.dumps({"session_id": uuid4().hex, "message": "Work"}),
            server_client=client,
            conversation_id="manager",
        )
    assert json.loads(result) == {
        "error": "Delivery could not be confirmed; do not automatically resend",
        "delivery": "unconfirmed",
    }
    assert len(requests) == (2 if after_routing else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 502, "policy_denied", "runner_disabled"])
async def test_same_host_first_task_failure_returns_created_session(status, monkeypatch):
    if status == "runner_disabled":
        monkeypatch.setenv("OMNIGENT_FEATURES", "-peer_session_messaging")
    session_id = uuid4().hex
    requests = []

    def respond(request):
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"sibling_sessions": True})
        requests.append(request)
        if request.url.path.endswith("/events"):
            assert status != "runner_disabled", "Disabled messaging must not contact the server"
            if status == "policy_denied":
                return httpx.Response(
                    202, json={"queued": False, "denied": True, "reason": "Task needs approval"}
                )
            return httpx.Response(status, text="First task unavailable")
        return httpx.Response(201, json={"id": session_id})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {"agent_id": "worker", "placement": "same_host", "message": "Start"}
                ),
                server_client=client,
                conversation_id=uuid4().hex,
            )
        )
    assert result["conversation_id"] == session_id
    assert result["status"] == "created_initial_message_failed"
    assert "Session created" in result["error"]
    assert "do not automatically resend" in result["error"]
    assert result["initial_message"]["error"]
    if status == "policy_denied":
        assert "Task needs approval" in result["error"]
        assert result["initial_message"]["denied"] is True
    if status == "runner_disabled":
        assert "disabled on this runner" in result["initial_message"]["error"]
    expected_delivery = "unconfirmed" if status == 502 else "refused"
    assert result["initial_message"]["delivery"] == expected_delivery
    assert len(requests) == (1 if status == "runner_disabled" else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "placement,reserves_host", [("same_host", False), ("managed", False), ("managed", True)]
)
@pytest.mark.parametrize(
    "failure",
    ["timeout", "non_json", "null", "list", "missing_id", "invalid_id", 408, 503],
)
async def test_independent_creation_uncertain_result_is_not_retried(
    placement, reserves_host, failure
):
    requests = []

    def respond(request):
        if request.url.path == "/v1/info":
            return httpx.Response(
                200,
                json={"request_managed_sandbox_host_id": reserves_host, "sibling_sessions": True},
            )
        requests.append(request)
        assert request.url.path == "/v1/sessions/orchestrated"
        if isinstance(failure, int):
            return httpx.Response(failure)
        if failure == "timeout":
            raise httpx.ReadTimeout("Response lost after creation")
        bodies = {
            "non_json": "Created",
            "null": "null",
            "list": "[]",
            "missing_id": "{}",
            "invalid_id": '{"id": 123}',
        }
        return httpx.Response(201, text=bodies[failure])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {
                        "agent_id": "worker",
                        "placement": placement,
                        "message": "Start",
                        "title": "Review worker",
                    }
                ),
                server_client=client,
                conversation_id=uuid4().hex,
            )
        )
    assert "creation could not be confirmed" in result["error"]
    assert "inspect your sessions before creating another" in result["error"]
    assert "do not automatically retry" in result["error"]
    assert "sys_session_list" in result["error"]
    assert "sys_session_get_info" in result["error"]
    assert result["agent_id"] == "worker"
    assert result["title"] == "Review worker"
    if reserves_host:
        assert result["host_id"] == json.loads(requests[0].content)["host_id"]
    else:
        assert "host_id" not in result
    assert "conversation_id" not in result
    assert len(requests) == 1
    # A create outwaits a slow server before calling the result uncertain.
    assert requests[0].extensions["timeout"]["read"] == 120.0


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["child", "same_host", "managed"])
@pytest.mark.parametrize("persistent", [False, True])
async def test_rate_limited_create_waits_out_the_limit(placement, persistent, monkeypatch):
    # A rate limiter refuses before the server takes the create, so re-sending can't
    # make a second session.
    clock = SimpleNamespace(now=0.0, pauses=[])

    async def pause(seconds):
        clock.pauses.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(tool_dispatch, "_create_retry_clock", lambda: clock.now)
    monkeypatch.setattr(tool_dispatch, "_create_retry_sleep", pause)
    monkeypatch.setattr(http_retry.random, "uniform", lambda low, high: high / 2)
    creates = []

    def respond(request):
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"sibling_sessions": True})
        creates.append(request)
        if persistent or len(creates) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(201, json={"id": "conv_new", "status": "created"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": "worker", "placement": placement}),
                server_client=client,
                conversation_id=uuid4().hex,
            )
        )
    assert 2 <= clock.pauses[0] <= 2.5
    if persistent:
        assert result["error"].startswith("Session creation was rate limited and not accepted")
        assert "no session was created" in result["error"]
        assert len(creates) == len(clock.pauses) + 1
        assert clock.now < 60
    else:
        assert result.get("conversation_id") == "conv_new"
        assert len(creates) == 2


@pytest.mark.asyncio
async def test_managed_create_info_failure_does_not_attempt_creation():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(503)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": "worker", "placement": "managed"}),
                server_client=client,
                conversation_id=uuid4().hex,
            )
        )
    assert "sys_session_create failed" in result["error"]
    assert "could not be confirmed" not in result["error"]
    assert [r.url.path for r in requests] == ["/v1/info"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        "success",
        "lookup_http_error",
        "lookup_timeout",
        "lookup_invalid_json",
        "send_timeout",
        "hop_limit",
    ],
)
async def test_message_routing_lookup_and_keyless_delivery(outcome):
    requests = []
    lookups = []

    def respond(request):
        if request.method == "GET":
            lookups.append(request)
            if outcome == "lookup_http_error":
                return httpx.Response(503)
            if outcome == "lookup_timeout":
                raise httpx.ReadTimeout("Lookup failed")
            if outcome == "lookup_invalid_json":
                return httpx.Response(200, text="Not a snapshot")
            return httpx.Response(
                200,
                json={"labels": None, "parent_session_id": uuid4().hex}
                if outcome == "hop_limit"
                else {"labels": None},
            )
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(400, json={"error": {"code": "wrong_replica"}})
        if outcome in {"send_timeout", "hop_limit"}:
            raise httpx.ReadTimeout("Keyless delivery is uncertain")
        return httpx.Response(202, json={"queued": True})

    async with httpx.AsyncClient(
        transport=SessionRoutingTransport(transport=httpx.MockTransport(respond)),
        base_url="http://server",
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_message",
                arguments=json.dumps({"session_id": uuid4().hex, "message": "Start"}),
                server_client=client,
                conversation_id=uuid4().hex,
            )
        )
    # One lookup after the refusal; hop_limit walks 16 parent hops. A failed lookup
    # falls back to one keyless attempt, which a timeout leaves uncertain.
    assert len(lookups) == (16 if outcome == "hop_limit" else 1)
    assert len(requests) == 2
    if outcome in {"send_timeout", "hop_limit"}:
        assert "do not automatically resend" in result["error"]
    else:
        assert result == {"queued": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spelling",
    [
        "hex",
        "dashed",
        "legacy",
        "managed",
        "invalid",
        "query",
        "fragment",
        "unicode",
        "non_text",
        "empty",
        "path",
        "managed_query",
        "padded_managed",
        "whitespace",
    ],
)
async def test_message_destination_accepts_supported_session_ids(spelling):
    destination = uuid4()
    supplied = {
        "hex": destination.hex,
        "dashed": str(destination),
        "legacy": f"conv_{destination.hex}",
        "managed": "1234567890123456",
        "invalid": "not-a-session-id",
        "query": f"{destination.hex}?unexpected",
        "fragment": f"{destination.hex}#unexpected",
        "unicode": "１２３４",
        "non_text": 1234567890123456,
        "empty": "",
        "path": "1234567890123456/events",
        "managed_query": "1234567890123456?unexpected",
        "padded_managed": "1234567890123456" + " " * 16,
        "whitespace": " " * 32,
    }[spelling]
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(202, json={"queued": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_message",
                arguments=json.dumps({"session_id": supplied, "message": "Work"}),
                server_client=client,
                conversation_id="manager",
            )
        )
    if spelling in ("hex", "dashed", "legacy", "managed"):
        assert result == {"queued": True}
        expected_id = supplied if spelling == "managed" else destination.hex
        assert [str(r.url) for r in requests] == [
            f"http://server/v1/sessions/{expected_id}/events"
        ]
    else:
        assert result == {
            "error": "Provide a valid session_id (UUID or numeric managed ID)",
            "delivery": "refused",
        }
        assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [None, 123, "", " ", "a" * (SESSION_MESSAGE_MAX_CHARS + 1)],
    ids=["missing", "non_text", "empty", "blank", "oversize"],
)
async def test_message_content_validation_is_distinct_from_invalid_id(message):
    def unexpected(request):
        pytest.fail("Invalid message must not send an HTTP request")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unexpected), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_message",
                arguments=json.dumps({"session_id": "1234567890123456", "message": message}),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert result == {
        "error": f"Provide a non-blank message of 1–{SESSION_MESSAGE_MAX_CHARS} characters",
        "delivery": "refused",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("target_kind", ["root", "child", "side_chat"])
async def test_managed_message_resolves_host_after_wrong_replica(target_kind, monkeypatch):
    from omnigent import session_host
    from omnigent.session_host import REQUEST_HOST_EXTENSION

    monkeypatch.setattr(session_host, "_session_hosts", {})
    destination = "1234567890123456"
    parent = "1234567890123457"
    requests = []

    def respond(request):
        requests.append(request)
        if request.method == "GET":
            if request.url.path.endswith(parent) or target_kind == "root":
                return httpx.Response(200, json={"host_id": "worker", "runner_id": "runner"})
            snapshot = {"runner_id": "runner", "parent_session_id": parent}
            if target_kind == "side_chat":
                snapshot = {
                    "runner_id": "runner",
                    "labels": {"omnigent.side_chat": "1", "omnigent.side_chat.source_id": parent},
                }
            return httpx.Response(200, json=snapshot)
        if len(requests) == 1:
            return httpx.Response(400, json={"error": {"code": "wrong_replica"}})
        assert request.extensions[REQUEST_HOST_EXTENSION] == "worker"
        return httpx.Response(202, json={"queued": True})

    async with httpx.AsyncClient(
        transport=SessionRoutingTransport(transport=httpx.MockTransport(respond)),
        base_url="http://server",
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_message",
                arguments=json.dumps({"session_id": destination, "message": "Work"}),
                server_client=client,
                conversation_id=parent,
            )
        )
    assert result == {"queued": True}
    lookup_ids = [destination] if target_kind == "root" else [destination, parent]
    assert [(r.method, r.url.path) for r in requests] == [
        ("POST", f"/v1/sessions/{destination}/events"),
        *[("GET", f"/v1/sessions/{session_id}") for session_id in lookup_ids],
        ("POST", f"/v1/sessions/{destination}/events"),
    ]
    assert requests[-1].headers[ORCHESTRATION_SOURCE_HEADER] == parent
    assert json.loads(requests[-1].content) == {
        "type": "session_message",
        "data": {"message": "Work"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["same_host", "managed"])
@pytest.mark.parametrize(
    "message",
    [" ", "a" * (SESSION_MESSAGE_MAX_CHARS + 1), 123],
    ids=["blank", "oversize", "non_text"],
)
async def test_independent_initial_message_is_validated_before_creation(placement, message):
    def unexpected(request):
        pytest.fail("Invalid first task must not create a worker")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unexpected), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {"agent_id": "worker", "placement": placement, "message": message}
                ),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert f"initial message of 1–{SESSION_MESSAGE_MAX_CHARS} characters" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_info", "server_max_chars"),
    [
        ({}, LEGACY_SESSION_MESSAGE_MAX_CHARS),
        ({"session_message_max_chars": 8_000}, 8_000),
        ({"session_message_max_chars": SESSION_MESSAGE_MAX_CHARS}, None),
    ],
    ids=["older_server", "old_limit", "current_server"],
)
async def test_long_first_task_needs_a_server_that_delivers_it(server_info, server_max_chars):
    session_id = uuid4().hex
    message = "a" * (LEGACY_SESSION_MESSAGE_MAX_CHARS + 1)
    posts = []

    def respond(request):
        if request.url.path == "/v1/info":
            return httpx.Response(200, json=server_info)
        posts.append(request)
        if request.url.path.endswith("/events"):
            return httpx.Response(202, json={"queued": True})
        return httpx.Response(
            201, json={"id": session_id, "agent_id": "worker", "family": {"id": "manager"}}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {"agent_id": "worker", "placement": "same_host", "message": message}
                ),
                server_client=client,
                conversation_id="manager",
            )
        )
    if server_max_chars is not None:
        assert result["error"] == (
            f"This server accepts initial messages of up to {server_max_chars} characters; "
            "no session was created"
        )
        assert not posts
        return
    assert [request.url.path for request in posts] == [
        "/v1/sessions/orchestrated",
        f"/v1/sessions/{session_id}/events",
    ]
    assert json.loads(posts[1].content)["data"]["message"] == message
    assert result["initial_message"] == {"queued": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("supported", [False, True])
async def test_managed_create_routes_to_reserved_host_through_auth_retry(monkeypatch, supported):
    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER, open_server_client
    from omnigent.runner._entry import _RunnerDatabricksAuth

    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "1")
    monkeypatch.setenv("OMNIGENT_RUNNER_SLICE_KEY", "sender-host")
    requests = []

    def respond(request):
        if request.url.path == "/v1/info":
            return httpx.Response(
                200, json={"request_managed_sandbox_host_id": supported, "sibling_sessions": True}
            )
        requests.append((dict(request.headers), json.loads(request.content)))
        if len(requests) == 1:
            return httpx.Response(401)
        return httpx.Response(201, json={"id": uuid4().hex})

    async with open_server_client(
        "http://sharded",
        auth=_RunnerDatabricksAuth(lambda: "test-token", "http://sharded"),
        transport=httpx.MockTransport(respond),
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": "worker", "placement": "managed"}),
                server_client=client,
                conversation_id=uuid4().hex,
            )
        )
        assert client.headers[OMNIGENT_SLICE_KEY_HEADER] == "sender-host"
    assert "error" not in result, result
    assert len(requests) == 2
    assert requests[0] == requests[1]
    headers, body = requests[-1]
    assert headers.get(OMNIGENT_SLICE_KEY_HEADER.lower()) == body.get("host_id")
    assert ("host_id" in body) is supported


@pytest.mark.asyncio
async def test_managed_create_caches_the_new_session_host_for_its_first_message(monkeypatch):
    from omnigent import session_host
    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER, open_server_client

    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "1")
    monkeypatch.setenv("OMNIGENT_RUNNER_SLICE_KEY", "sender-host")
    monkeypatch.setattr(session_host, "_session_hosts", {})
    child = uuid4().hex
    created_hosts: list[str] = []
    message_keys: list[tuple[str, str | None]] = []

    def respond(request):
        if request.url.path == "/v1/info":
            return httpx.Response(
                200, json={"request_managed_sandbox_host_id": True, "sibling_sessions": True}
            )
        if request.method == "POST" and request.url.path == "/v1/sessions/orchestrated":
            host_id = json.loads(request.content)["host_id"]
            created_hosts.append(host_id)
            return httpx.Response(201, json={"id": child, "host_id": host_id})
        key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
        message_keys.append((request.url.path, key))
        if key != created_hosts[0]:
            return httpx.Response(400, json={"error": {"code": "wrong_replica"}})
        return httpx.Response(202, json={"queued": True})

    async with open_server_client("http://sharded", transport=httpx.MockTransport(respond)) as c:
        created = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": "worker", "placement": "managed"}),
                server_client=c,
                conversation_id=uuid4().hex,
            )
        )
        message = json.loads(
            await execute_tool(
                tool_name="sys_session_message",
                arguments=json.dumps({"session_id": child, "message": "Work"}),
                server_client=c,
                conversation_id=uuid4().hex,
            )
        )
    assert created["conversation_id"] == child, created
    assert message == {"queued": True}
    assert message_keys == [(f"/v1/sessions/{child}/events", created_hosts[0])]


_PROJECT_ID = "ab" * 16


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["same_host", "managed"])
@pytest.mark.parametrize("named_by", ["existing_name", "new_name"])
@pytest.mark.parametrize(
    "server_info",
    [
        {},
        {
            "sibling_sessions": True,
            "sibling_other_project_standalone": True,
            "sibling_session_destinations": "any_host",
        },
    ],
    ids=["standalone_server", "nested_server"],
)
async def test_independent_create_files_a_named_project(placement, named_by, server_info):
    session_id = uuid4().hex
    requests = []

    def respond(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1/info":
            return httpx.Response(200, json=server_info)
        if path == f"/v1/projects/{_PROJECT_ID}":
            return httpx.Response(200, json={"id": _PROJECT_ID, "name": "Triage"})
        if path == "/v1/projects" and request.method == "GET":
            found = [{"id": _PROJECT_ID, "name": "Triage"}] if named_by == "existing_name" else []
            return httpx.Response(200, json={"data": [{"id": "other", "name": "Other"}, *found]})
        if path == "/v1/projects":
            return httpx.Response(200, json={"id": _PROJECT_ID, "name": "Triage"})
        project_id = json.loads(request.content).get("project_id")
        return httpx.Response(201, json={"id": session_id, "project_id": project_id})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {"agent_id": "worker", "placement": placement, "project_name": "Triage"}
                ),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert "error" not in result, result
    lookup = {
        "existing_name": [("GET", "/v1/projects")],
        "new_name": [("GET", "/v1/projects"), ("POST", "/v1/projects")],
    }[named_by]
    calls = [(r.method, r.url.path) for r in requests if r.url.path != "/v1/info"]
    # The handle's project name is read by id after the create.
    name_read = ("GET", f"/v1/projects/{_PROJECT_ID}")
    assert calls == [*lookup, ("POST", "/v1/sessions/orchestrated"), name_read]
    # The project is resolved after the capability read.
    assert requests[0].url.path == "/v1/info"
    if named_by == "new_name":
        # The server checks the calling session before it creates the project.
        created = next(r for r in requests if r.method == "POST" and r.url.path == "/v1/projects")
        assert created.headers[ORCHESTRATION_SOURCE_HEADER] == "manager"
    create = next(r for r in requests if r.url.path == "/v1/sessions/orchestrated")
    body = json.loads(create.content)
    assert body["agent_id"] == "worker"
    assert body["project_id"] == _PROJECT_ID
    # Explicit nulls stop the named project's defaults from changing the placement.
    assert "workspace" in body and body["workspace"] is None
    assert "git" in body and body["git"] is None
    assert result["project_id"] == _PROJECT_ID
    assert result["project_name"] == "Triage"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        (
            {"placement": "same_host", "project_id": _PROJECT_ID, "project_name": "T"},
            "Provide only one of project_name or project_id",
        ),
        ({"project_id": _PROJECT_ID}, "project_id requires an independent placement"),
        ({"project_name": "T"}, "project_name requires an independent placement"),
        (
            {"placement": "child", "project_name": "T"},
            "project_name requires an independent placement",
        ),
        ({"placement": "managed", "project_name": ""}, "nonempty string"),
        ({"placement": "managed", "project_name": 123}, "nonempty string"),
        ({"placement": "managed", "project_name": "  "}, "nonempty string"),
        (
            {"agent_id": None, "config_path": "agent.yaml", "project_name": "T"},
            "project_name requires an independent placement",
        ),
    ],
)
async def test_project_arguments_are_refused_before_any_request(arguments, error):
    requests = []

    def unexpected(request):
        requests.append(request)
        return httpx.Response(500)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unexpected), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": "worker", **arguments}),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert error in result.get("error", ""), result
    assert requests == []


@pytest.mark.asyncio
async def test_a_refused_managed_create_resolves_no_project():
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"features": {"sandbox_profiles": False}})
        return httpx.Response(500)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {
                        "agent_id": "worker",
                        "placement": "managed",
                        "sandbox_profile_id": "build",
                        "project_name": "New project",
                    }
                ),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert "sandbox profile support" in result["error"]
    # The project is resolved last, so this refusal creates no project.
    assert [r.url.path for r in requests] == ["/v1/info"]


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["same_host", "managed"])
@pytest.mark.parametrize(
    ("info", "error"),
    [
        ({"sibling_sessions": True}, "does not accept project_name"),
        (
            {"sibling_sessions": True, "sibling_other_project_standalone": False},
            "does not accept project_name",
        ),
        (500, "sys_session_create failed"),
    ],
    ids=["older_nested_server", "flag_false", "unreadable_info"],
)
async def test_project_name_needs_a_server_that_files_other_projects(placement, info, error):
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/v1/info":
            if info == 500:
                return httpx.Response(500)
            return httpx.Response(200, json={**info, "sibling_session_destinations": "any_host"})
        return httpx.Response(201, json={"id": uuid4().hex})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {"agent_id": "worker", "placement": placement, "project_name": "Triage"}
                ),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert error in result.get("error", ""), result
    # No project is found or created, and no session is sent.
    assert [r.url.path for r in requests] == ["/v1/info"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"placement": "same_host", "project_id": None, "project_name": None},
        {"project_name": None},
        {"placement": "managed", "project_name": None},
    ],
)
async def test_null_project_arguments_count_as_absent(arguments):
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={})
        if request.url.path == "/v1/projects/inherited":
            return httpx.Response(200, json={"id": "inherited", "name": "Creator's project"})
        return httpx.Response(201, json={"id": uuid4().hex, "project_id": "inherited"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": "worker", **arguments}),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert "error" not in result, result
    creates = [r for r in requests if r.url.path in ("/v1/sessions", "/v1/sessions/orchestrated")]
    assert len(creates) == 1
    assert not {"project_id", "workspace", "git"} & json.loads(creates[0].content).keys()
    if arguments.get("placement") == "same_host":
        # Without a project name, a same_host create needs no capability read.
        assert "/v1/info" not in [r.url.path for r in requests]
    if arguments.get("placement") in ("same_host", "managed"):
        # The handle reports the project the server filed the session in, here the creator's.
        assert result["project_id"] == "inherited"
        assert result["project_name"] == "Creator's project"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, "connect_error"])
async def test_a_failed_project_lookup_creates_no_session(status):
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={})
        if request.url.path.startswith("/v1/projects"):
            if status == "connect_error":
                raise httpx.ConnectError("Server unreachable")
            return httpx.Response(status, json={"detail": "Project not found"})
        return httpx.Response(201, json={"id": uuid4().hex})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {"agent_id": "worker", "placement": "same_host", "project_name": "Triage"}
                ),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert "Could not resolve project_name" in result.get("error", ""), result
    # No create was sent, so the agent is not told to look for a session that may exist.
    assert "could not be confirmed" not in result["error"]
    assert "/v1/sessions/orchestrated" not in [r.url.path for r in requests]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, "connect_error"])
async def test_an_unreadable_project_name_keeps_the_created_session(status):
    session_id = uuid4().hex

    def respond(request):
        if request.url.path == "/v1/projects/inherited":
            if status == "connect_error":
                raise httpx.ConnectError("Server unreachable")
            return httpx.Response(status, json={"detail": "Project not found"})
        return httpx.Response(201, json={"id": session_id, "project_id": "inherited"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": "worker", "placement": "same_host"}),
                server_client=client,
                conversation_id="manager",
            )
        )
    # The session exists, so a failed name read leaves only the name unknown.
    assert "error" not in result, result
    assert result["conversation_id"] == session_id
    assert result["project_id"] == "inherited"
    assert result["project_name"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["same_host", "managed"])
@pytest.mark.parametrize("capability", [None, False, True])
async def test_independent_creation_supports_disabled_or_missing_sibling_capability(
    placement, capability
):
    paths = []
    session_id = uuid4().hex
    family = {"id": "manager"} if capability is True else None

    def handle(request):
        paths.append(request.url.path)
        if request.url.path == "/v1/info":
            info = {"sibling_session_destinations": "current_host"}
            if capability is not None:
                info["sibling_sessions"] = capability
            if capability is True:
                info["sibling_session_destinations"] = "any_host"
            return httpx.Response(200, json=info)
        assert request.url.path == "/v1/sessions/orchestrated"
        assert request.headers[ORCHESTRATION_SOURCE_HEADER] == "manager"
        assert "parent_session_id" not in json.loads(request.content)
        return httpx.Response(201, json={"id": session_id, "family": family})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": "worker", "placement": placement}),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert "error" not in result, result
    assert result["conversation_id"] == session_id
    assert result["kind"] == "default"
    assert result["family"] == family
    assert paths.count("/v1/sessions/orchestrated") == 1
    assert "/v1/sessions" not in paths


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "supported,project_field,placement",
    [
        (True, "project_id", "host"),
        (True, "project_name", "host"),
        (False, "project_id", "host"),
        (None, "project_id", "host"),
        (False, "project_id", "same_host"),
        (None, "project_id", "same_host"),
    ],
)
async def test_explicit_host_create_preserves_worktree_and_project(
    supported, project_field, placement
):
    requests = []
    destination = uuid4().hex
    session = uuid4().hex

    def respond(request):
        requests.append(request)
        if request.url.path == "/v1/info":
            return httpx.Response(
                200, json={} if supported is None else {"scripted_sessions": supported}
            )
        if request.url.path == "/v1/projects":
            return httpx.Response(200, json={"data": [{"id": _PROJECT_ID, "name": "Triage"}]})
        if request.url.path.startswith("/v1/projects/"):
            return httpx.Response(200, json={"id": _PROJECT_ID, "name": "Triage"})
        if request.url.path.endswith("/events"):
            return httpx.Response(202, json={"queued": True})
        return httpx.Response(201, json={"id": session, "project_id": _PROJECT_ID})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {
                        "agent_id": "worker",
                        "placement": placement,
                        **(
                            {
                                "host_id": destination,
                                "workspace": "/repos/example",
                                "git": {"branch_name": "review", "base_branch": "main"},
                            }
                            if placement == "host"
                            else {}
                        ),
                        project_field: _PROJECT_ID if project_field == "project_id" else "Triage",
                        "message": "Review the change",
                    }
                ),
                server_client=client,
                conversation_id="manager",
            )
        )
    posts = [r for r in requests if r.method == "POST"]
    if supported is not True:
        assert "unavailable" in result["error"]
        assert not posts
        return
    body = json.loads(posts[0].content)
    assert posts[0].url.path == "/v1/sessions/orchestrated/host"
    assert body["host_id"] == destination
    assert body["workspace"] == "/repos/example"
    assert body["git"] == {"branch_name": "review", "base_branch": "main"}
    assert body["project_id"] == _PROJECT_ID
    assert "parent_session_id" not in body
    assert posts[0].extensions["omnigent_host_id"] == destination
    assert posts[0].headers[ORCHESTRATION_SOURCE_HEADER] == "manager"
    assert result["conversation_id"] == session
    assert result["initial_message"]["queued"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"placement": "host"},
        {"placement": "same_host", "host_id": "host"},
        {"workspace": "/repo"},
        {"placement": "host", "host_id": "host", "workspace": "/repo", "git": {}},
    ],
)
async def test_invalid_host_options_do_not_create(arguments):
    def unexpected(request):
        pytest.fail("Invalid placement must be rejected before any request")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unexpected), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": "worker", **arguments}),
                server_client=client,
                conversation_id="manager",
            )
        )
    assert "error" in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,supported,explicit_target,host_routing",
    [
        ("attach", True, False, "host"),
        ("remove", True, False, "host"),
        ("attach", True, True, "host"),
        ("attach", True, True, "legacy"),
        ("attach", True, False, "hostless"),
        ("remove", True, False, "hostless"),
        ("attach", False, False, "host"),
        ("attach", None, False, "host"),
    ],
)
async def test_pr_link_routes_to_target_and_requires_capability(
    monkeypatch, action, supported, explicit_target, host_routing
):
    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER, open_server_client
    from omnigent.runner._entry import _RunnerDatabricksAuth

    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "1")
    monkeypatch.setenv("OMNIGENT_RUNNER_SLICE_KEY", "source-route")
    requests = []
    sent_keys = []
    delivered = []
    source = uuid4().hex
    target = uuid4().hex if explicit_target else source
    host = None if host_routing == "hostless" else uuid4().hex
    legacy_host = host_routing == "legacy"

    def respond(request):
        requests.append(request)
        if request.url.path == "/v1/info":
            return httpx.Response(
                200, json={} if supported is None else {"scripted_sessions": supported}
            )
        if request.method == "GET":
            assert request.url.path == f"/v1/sessions/{target}"
            return httpx.Response(200, json={"host_id": host})
        # The owning replica serves its host's key; a legacy one serves only unkeyed requests.
        # Record the key as sent: a retry re-addresses the same request object.
        key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
        sent_keys.append(key)
        accepted = key is None if legacy_host else key == (host or "source-route")
        if not accepted:
            return httpx.Response(400, json={"error": {"code": "wrong_replica"}})
        delivered.append(request)
        return httpx.Response(200, json={"prs": []})

    async with open_server_client(
        "http://sharded",
        auth=_RunnerDatabricksAuth(lambda: "test-token", "http://sharded"),
        transport=httpx.MockTransport(respond),
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_link_pr",
                arguments=json.dumps(
                    {
                        "url": "https://github.com/example/repo/pull/1",
                        "action": action,
                        **({"session_id": target} if explicit_target else {}),
                    }
                ),
                server_client=client,
                conversation_id=source,
            )
        )
        assert client.headers[OMNIGENT_SLICE_KEY_HEADER] == "source-route"
    posts = [r for r in requests if r.method == "POST"]
    if supported is not True:
        assert "unavailable" in result["error"]
        assert not posts
        return
    url = "https://github.com/example/repo/pull/1"
    linked = {"linked": url} if action == "attach" else {"unlinked": url}
    assert result == {**linked, "linked_count": 0}
    assert len(delivered) == 1
    # The first attempt uses the runner's key. A refusal re-resolves the host, and a
    # legacy replica takes the unkeyed retry.
    if host is None:
        assert sent_keys == ["source-route"]
    elif legacy_host:
        assert sent_keys == ["source-route", host, None]
    else:
        assert sent_keys == ["source-route", host]
    assert all(r.headers[ORCHESTRATION_SOURCE_HEADER] == source for r in posts)
    assert all(r.headers["Authorization"] == "Bearer test-token" for r in posts)
    assert posts[0].url.path == f"/v1/sessions/{target}/resources/github/prs/orchestrated"
    assert posts[0].headers[ORCHESTRATION_SOURCE_HEADER] == source
    assert json.loads(posts[0].content)["action"] == action


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["timeout", "server_error", "invalid_json", "invalid_shape", "forbidden"]
)
async def test_pr_link_uncertain_delivery_is_not_retried(failure):
    posts = []

    def respond(request):
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"scripted_sessions": True})
        if request.method == "GET":
            return httpx.Response(200, json={"host_id": "host"})
        posts.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("Lost response")
        if failure == "invalid_json":
            return httpx.Response(200, text="unavailable")
        if failure == "invalid_shape":
            return httpx.Response(200, json=[])
        return httpx.Response(403 if failure == "forbidden" else 503)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_link_pr",
                arguments=json.dumps({"url": "https://github.com/example/repo/pull/1"}),
                server_client=client,
                conversation_id=uuid4().hex,
            )
        )
    assert len(posts) == 1
    assert ("refused" if failure == "forbidden" else "could not be confirmed") in result["error"]


@pytest.mark.parametrize(
    ("failure", "persistent", "hint", "outcome"),
    [
        ("unreachable", False, None, "queued"),
        ("refused", False, None, "queued"),
        ("host_offline", False, None, "queued"),
        ("host_offline", False, "2", "queued"),
        ("host_offline", False, "600", "refused"),
        ("unreachable", True, None, "refused"),
        ("refused", True, None, "refused"),
        ("host_offline", True, None, "refused"),
        ("runner_capability_mismatch", False, None, "refused"),
        # Refused before the server records the message, like host_offline.
        ("sandbox_starting", False, None, "queued"),
        ("sandbox_starting", True, None, "refused"),
        # A cold wake (about 85 s) is held out by retries; a wake past the budget is refused.
        ("cold_wake", False, None, "queued"),
        ("stuck_wake", False, None, "refused"),
        # A launch that failed before the server saved the message is refused, not unconfirmed.
        ("launch_failed", False, None, "refused"),
        # A rate limiter refuses before the server takes the message.
        ("429", False, "2", "queued"),
        ("429", True, "2", "refused"),
        ("storage_unavailable", False, None, "unconfirmed"),
        ("runner_unavailable", False, None, "unconfirmed"),
        ("malformed_503", False, None, "unconfirmed"),
        ("timeout", False, None, "unconfirmed"),
        ("reset", False, None, "unconfirmed"),
        ("500", False, None, "unconfirmed"),
        ("403", False, None, "refused"),
    ],
)
async def test_peer_send_outage_grid(failure, persistent, hint, outcome, monkeypatch):
    # Real HTTP failures distinguish safe retries from duplicate deliveries after lost replies.
    async with _outage_server(monkeypatch, failure, persistent, hint) as state:

        async def short_read(request):
            # Only the timeout row holds its reply until teardown.
            if failure == "timeout":
                request.extensions["timeout"]["read"] = 0.05

        async with httpx.AsyncClient(
            base_url=state.url, trust_env=False, event_hooks={"request": [short_read]}
        ) as client:
            result = json.loads(
                await execute_message_tool(
                    {"session_id": uuid4().hex, "message": "Work"}, client, "manager"
                )
            )
        assert ("queued" if result.get("queued") else result["delivery"]) == outcome
        assert len(state.delivered) <= 1
        if failure == "host_offline":
            assert all(state.hold_headers)
        assert state.delivered == (["Work"] if outcome in ("queued", "unconfirmed") else [])
        retried = outcome == "queued" or persistent or failure in _WAKE_UNTIL_S
        assert bool(state.pauses) == retried
        assert state.now <= SESSION_MESSAGE_SEND_BUDGET_S
        if failure in _WAKE_UNTIL_S:
            # Every attempt after the first starts with room for a full short-wait answer.
            assert all(
                SESSION_MESSAGE_SEND_BUDGET_S - start >= _MIN_ATTEMPT_S
                for start in state.request_starts[1:]
            )
        if failure in ("stuck_wake", "launch_failed"):
            assert "safe to resend" in result["error"]
        if hint == "2" and state.pauses:
            assert 2 <= state.pauses[0] <= 2.5
        if outcome == "unconfirmed" or failure in ("403", "launch_failed") or hint == "600":
            assert state.requests == 1
        elif failure in (
            "host_offline",
            "sandbox_starting",
            "runner_capability_mismatch",
            "429",
            *_WAKE_UNTIL_S,
        ):
            # A wait that runs out of budget can end without another attempt.
            if outcome == "queued":
                assert state.requests == len(state.pauses) + 1
            else:
                assert state.requests <= len(state.pauses) + 1
        elif failure == "unreachable":
            assert state.connect_failures == (len(state.pauses) + 1 if persistent else 1)


# Virtual times at which a cold managed wake settles, so held sends are refused until then.
_WAKE_UNTIL_S = {"cold_wake": 85.0, "stuck_wake": 200.0}


@asynccontextmanager
async def _outage_server(monkeypatch, failure, persistent, hint):
    """A minimal HTTP peer with a virtual retry clock and real socket failures."""
    state = SimpleNamespace(
        now=0.0,
        pauses=[],
        requests=0,
        delivered=[],
        connect_failures=0,
        hold_headers=[],
        request_starts=[],
    )
    release = asyncio.Event()
    handlers = set()

    async def handle(reader, writer):
        handlers.add(asyncio.current_task())
        try:
            headers = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
            state.hold_headers.append(
                "x-omnigent-hold-when-host-offline: on" in [line.lower() for line in headers]
            )
            length = next(
                (
                    int(line.split(":", 1)[1])
                    for line in headers
                    if line.lower().startswith("content-length:")
                ),
                0,
            )
            body = await reader.readexactly(length)
            state.requests += 1
            state.request_starts.append(state.now)
            fails = persistent or state.requests == 1
            fault = failure if fails else "ok"
            if failure in _WAKE_UNTIL_S:
                # A cold wake refuses each held attempt until it settles at the given time.
                fault = "sandbox_starting" if state.now < _WAKE_UNTIL_S[failure] else "ok"
                if fault == "sandbox_starting":
                    # The server holds the short wait before it refuses, using sender time.
                    state.now += PEER_SEND_WAKE_WAIT_S
            if body and fault not in (
                "host_offline",
                "sandbox_starting",
                "runner_capability_mismatch",
                "launch_failed",
                "403",
                "429",
            ):
                state.delivered.append(json.loads(body)["data"]["message"])
            if fault == "timeout":
                await release.wait()
                return
            if fault == "reset":
                writer.get_extra_info("socket").setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
                writer.transport.abort()
                return
            status = int(fault) if fault.isdigit() else 200
            response_body = b'{"queued": true}'
            if fault in (
                "host_offline",
                "sandbox_starting",
                "runner_capability_mismatch",
                "storage_unavailable",
                "runner_unavailable",
            ):
                status = 503
                response_body = json.dumps(
                    {"error": {"code": fault, "message": "Unavailable"}}
                ).encode()
            if fault == "launch_failed":
                # A launch that failed before the server saved the message.
                status = 503
                response_body = json.dumps(
                    {
                        "error": {
                            "code": "runner_unavailable",
                            "message": f"{LAUNCH_FAILED_MESSAGE_PREFIX}: boom",
                        }
                    }
                ).encode()
            if fault == "malformed_503":
                status, response_body = 503, b'{"error": ["runner_unavailable"]}'
            retry_after = f"Retry-After: {hint}\r\n" if hint else ""
            writer.write(
                (
                    f"HTTP/1.1 {status} Result\r\nContent-Length: {len(response_body)}\r\n"
                    f"Connection: close\r\n{retry_after}\r\n"
                ).encode()
                + response_body
            )
            await writer.drain()
        finally:
            writer.close()
            handlers.discard(asyncio.current_task())

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    address = listener.getsockname()
    state.url = f"http://127.0.0.1:{address[1]}"
    server = None
    connect = socket.socket.connect

    def connect_with_outage(sock, target):
        if (
            target == address
            and failure == "unreachable"
            and (persistent or state.connect_failures == 0)
        ):
            state.connect_failures += 1
            raise OSError(errno.ENETUNREACH, "Network is unreachable")
        return connect(sock, target)

    async def pause(seconds):
        nonlocal server
        state.pauses.append(seconds)
        state.now += seconds
        if failure == "refused" and not persistent and server is None:
            server = await asyncio.start_server(handle, sock=listener)

    monkeypatch.setattr(http_retry, "_clock", lambda: state.now, raising=False)
    monkeypatch.setattr(http_retry, "_sleep", pause, raising=False)
    monkeypatch.setattr(http_retry.random, "uniform", lambda low, high: high / 2)
    monkeypatch.setattr(socket.socket, "connect", connect_with_outage)
    try:
        if failure != "refused":
            server = await asyncio.start_server(handle, sock=listener)
        yield state
    finally:
        release.set()
        if server:
            server.close()
            await server.wait_closed()
        else:
            listener.close()
        if handlers:
            await asyncio.gather(*handlers)


_LINKED_PR = "https://github.com/example/repo/pull/1"
_OTHER_PR = "https://github.com/example/repo/pull/2"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        {
            "reply": "association",
            "selected_pr_url": _LINKED_PR,
            "prs": [{"url": _LINKED_PR, "title": "Fix", "state": "OPEN"}, {"url": _OTHER_PR}],
        },
        {
            "selected_pr_url": _LINKED_PR,
            "prs": [{"url": _LINKED_PR, "title": "Fix"}, {"url": _OTHER_PR}],
            "pr": {"title": "Fix", "state": "OPEN", "body": "x" * 100_000, "comments": []},
        },
    ],
    ids=["new_server", "old_server_full_panel"],
)
async def test_pr_link_tool_answers_with_a_short_summary(answer: dict[str, object]) -> None:
    """The agent gets the PR, its title and state and the count, not the whole panel."""
    from omnigent.runner.session_link_pr import execute_link_pr_tool

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"scripted_sessions": True})
        return httpx.Response(200, json=answer)

    source = uuid4().hex
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        linked = await execute_link_pr_tool({"url": _LINKED_PR}, client, source)
        unlinked = await execute_link_pr_tool(
            {"url": _OTHER_PR, "action": "remove"}, client, source
        )
    assert json.loads(linked) == {
        "linked": _LINKED_PR,
        "title": "Fix",
        "state": "OPEN",
        "linked_count": 2,
    }
    assert json.loads(unlinked) == {"unlinked": _OTHER_PR, "linked_count": 2}
    assert len(linked) < 200

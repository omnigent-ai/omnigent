"""Tests for the scheduled-task (``sys_scheduled_task_*``) tool surface.

Covers the runner-side half:

- ``_execute_scheduled_task_tool``: the create/list/update/delete calls proxy
  the correct ``/v1/scheduled-tasks`` REST verb + payload over ``server_client``,
  pass the JSON body through verbatim except for the list's prompt previews, and
  translate a server 4xx/5xx and a missing id into clean error JSON.
- Registration: the ``sys_scheduled_task_*`` names and ``sys_reminder_set`` are
  always registered by ``ToolManager`` (no spec opt-in) and are members of the local-dispatch and
  native-relay tool sets.
"""

from __future__ import annotations

import json

import httpx
import jsonschema
import pytest

from omnigent.errors import OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.tool_dispatch import (
    _ALL_LOCAL_TOOLS,
    _NATIVE_RELAY_BUILTIN_TOOLS,
    _SCHEDULED_TASK_CREATE_FIELDS,
    _SCHEDULED_TASK_TOOLS,
    _SCHEDULED_TASK_UPDATE_FIELDS,
    _execute_scheduled_task_tool,
    execute_tool,
)
from omnigent.server.scheduled.harness_settings import validate_scheduled_permission_mode
from omnigent.tools.base import Tool
from omnigent.tools.builtins.scheduled_tasks import (
    SysScheduledTaskCreateTool,
    SysScheduledTaskUpdateTool,
)

_ALL_NAMES = {
    "sys_scheduled_task_create",
    "sys_scheduled_task_list",
    "sys_scheduled_task_update",
    "sys_scheduled_task_delete",
    "sys_reminder_set",
    "sys_trigger_subscription_update",
}
_TASK_ID = "0123456789abcdef0123456789abcdef"
_REVIEW_FIELDS = {"prompt": "Review every issue.", "permission_mode": None}
_LONG_PROMPT = "Each time this prompt arrives, do one pass and stop. " * 1000
_DEFAULT_PROJECT = {"id": "proj_automation", "name": "Omnigent Automation"}


class _Resp:
    def __init__(self, *, status_code: int = 200, body: object | None = None) -> None:
        self.status_code = status_code
        self._body = body if body is not None else {}

    @property
    def text(self) -> str:
        return json.dumps(self._body)

    def json(self) -> object:
        return self._body


class _RecordingClient:
    """Records the verb/url/json of each call and returns a scripted response.

    ``info`` answers ``/v1/info``; by default a server that accepts task
    projects and session modes. ``/v1/projects`` lists the default automation project.
    """

    def __init__(self, response: _Resp | None = None, *, info: _Resp | None = None) -> None:
        self.calls: list[tuple[str, str, dict[str, object] | None]] = []
        self.headers: list[dict[str, str] | None] = []
        self._response = response or _Resp(body={"id": "t1"})
        self._info = info or _Resp(
            body={"scheduled_task_projects": True, "scheduled_task_session_modes": True}
        )

    async def get(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: object = None,
    ) -> _Resp:
        self.calls.append(("GET", url, params))
        if url == "/v1/projects":
            return _Resp(body={"data": [_DEFAULT_PROJECT]})
        return self._info if url == "/v1/info" else self._response

    async def post(
        self,
        url: str,
        *,
        json: dict | None = None,
        headers: dict[str, str] | None = None,
        timeout: object = None,
    ) -> _Resp:
        self.calls.append(("POST", url, json))
        self.headers.append(headers)
        return self._response

    async def patch(
        self,
        url: str,
        *,
        json: dict | None = None,
        headers: dict[str, str] | None = None,
        timeout: object = None,
    ) -> _Resp:
        self.calls.append(("PATCH", url, json))
        self.headers.append(headers)
        return self._response

    async def delete(
        self, url: str, *, headers: dict[str, str] | None = None, timeout: object = None
    ) -> _Resp:
        self.calls.append(("DELETE", url, None))
        self.headers.append(headers)
        return self._response


@pytest.mark.asyncio
async def test_create_posts_payload() -> None:
    client = _RecordingClient(_Resp(body={"id": "t1", "name": "nightly"}))
    out = await execute_tool(
        tool_name="sys_scheduled_task_create",
        arguments=json.dumps(
            {
                **_REVIEW_FIELDS,
                "name": "nightly",
                "prompt": "go",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
                "agent_id": "ag_1",
                "max_cost_usd": 2.5,
                "workspace": "/repo",
                "host_id": "host_1",
                "project_id": "proj_1",
                "session_mode": "continue",
                "session_id": "conv_1",
                "base_branch": "main",
                "unexpected": "dropped",
            }
        ),
        server_client=client,
        conversation_id="conv_source",
    )
    verb, url, body = client.calls[-1]
    assert (verb, url) == ("POST", "/v1/scheduled-tasks")
    assert [url for verb, url, _ in client.calls if verb == "GET"] == ["/v1/info"]
    assert body == {
        **_REVIEW_FIELDS,
        "name": "nightly",
        "prompt": "go",
        "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        "agent_id": "ag_1",
        "max_cost_usd": 2.5,
        "workspace": "/repo",
        "host_id": "host_1",
        "project_id": "proj_1",
        "session_mode": "continue",
        "session_id": "conv_1",
    }  # unknown fields filtered out
    assert json.loads(out)["id"] == "t1"
    assert client.headers[-1] == {
        ORCHESTRATION_SOURCE_HEADER: "conv_source",
        "x-omnigent-automation-source": "agent",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["sys_scheduled_task_create", "sys_scheduled_task_update"])
@pytest.mark.parametrize("missing_field", ["prompt", "permission_mode"])
async def test_current_runner_refuses_incomplete_review_before_dispatch(
    tool_name: str, missing_field: str
) -> None:
    client = _RecordingClient()
    arguments: dict[str, object] = {
        **_REVIEW_FIELDS,
        "scheduled_task_id": _TASK_ID,
    }
    arguments.pop(missing_field)
    result = await _execute_scheduled_task_tool(
        tool_name,
        json.dumps(arguments),
        server_client=client,
        conversation_id="conv_source",
    )

    error = json.loads(result)["error"]
    assert missing_field in error
    assert ("Get the task with sys_scheduled_task_list" in error) == (
        tool_name == "sys_scheduled_task_update"
    )
    if tool_name == "sys_scheduled_task_create":
        assert "JSON null (not the string 'null')" in error
    assert client.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ["null", "[]", "42", '"text"', "true"])
async def test_scheduled_task_dispatch_rejects_non_object_arguments(arguments: str) -> None:
    client = _RecordingClient()
    result = await _execute_scheduled_task_tool(
        "sys_scheduled_task_create", arguments, server_client=client
    )
    assert json.loads(result) == {
        "error": "sys_scheduled_task_create: arguments must be an object"
    }
    assert client.calls == []


@pytest.mark.asyncio
async def test_create_without_session_args_sends_no_session_fields() -> None:
    """An older server rejects unknown fields, so a plain create must not send them."""
    client = _RecordingClient(_Resp(body={"id": "t1"}))
    await _execute_scheduled_task_tool(
        "sys_scheduled_task_create",
        json.dumps({**_REVIEW_FIELDS, "name": "n", "rrule": "FREQ=DAILY", "agent_id": "ag_1"}),
        server_client=client,
    )
    _, _, body = client.calls[-1]
    assert not {"session_mode", "session_id"} & set(body)
    assert [url for _, url, _ in client.calls] == [
        "/v1/info",
        "/v1/projects",
        "/v1/scheduled-tasks",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current_server", "fields", "expected_zone"),
    [
        (False, {}, {}),
        (True, {}, {"timezone": None}),
        (False, {"timezone": None}, {}),
        (True, {"timezone": None}, {"timezone": None}),
        (True, {"timezone": "UTC"}, {"timezone": "UTC"}),
        (True, {"timezone": "Asia/Tokyo"}, {"timezone": "Asia/Tokyo"}),
    ],
    ids=["old-omitted", "new-omitted", "old-null", "new-null", "explicit-utc", "explicit-zone"],
)
async def test_current_runner_timezone_contract_across_server_versions(
    current_server: bool, fields: dict[str, str | None], expected_zone: dict[str, str | None]
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/info":
            capability = {"scheduled_task_default_timezone": True} if current_server else {}
            return httpx.Response(200, json=capability)
        return httpx.Response(200, json={"id": _TASK_ID})

    async with httpx.AsyncClient(
        base_url="https://server.example", transport=httpx.MockTransport(respond)
    ) as client:
        result = await execute_tool(
            tool_name="sys_scheduled_task_create",
            arguments=json.dumps(
                {
                    **_REVIEW_FIELDS,
                    "name": "daily",
                    "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
                    "agent_id": "ag_1",
                    **fields,
                }
            ),
            server_client=client,
        )

    assert json.loads(result) == {"id": _TASK_ID}
    # The default-project check reads /v1/info even when the zone is explicit.
    assert [(request.method, request.url.path) for request in requests] == [
        ("GET", "/v1/info"),
        ("POST", "/v1/scheduled-tasks"),
    ]
    payload = json.loads(requests[-1].content)
    assert {key: value for key, value in payload.items() if key == "timezone"} == expected_zone


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "http",
        "transport",
        "json",
        "shape",
        "false",
        "truthy-string",
        "truthy-integer",
        "truthy-object",
    ],
)
async def test_create_timezone_falls_back_when_capability_is_unavailable(failure: str) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/info":
            if failure == "transport":
                raise httpx.ConnectError("offline", request=request)
            if failure == "json":
                return httpx.Response(200, text="not json")
            if failure == "shape":
                return httpx.Response(200, json=[])
            capabilities = {
                "false": False,
                "truthy-string": "true",
                "truthy-integer": 1,
                "truthy-object": {"enabled": True},
            }
            if failure in capabilities:
                return httpx.Response(
                    200, json={"scheduled_task_default_timezone": capabilities[failure]}
                )
            return httpx.Response(500)
        assert "timezone" not in json.loads(request.content)
        return httpx.Response(200, json={"id": _TASK_ID, "timezone": "UTC"})

    async with httpx.AsyncClient(
        base_url="https://server.example", transport=httpx.MockTransport(respond)
    ) as client:
        result = await _execute_scheduled_task_tool(
            "sys_scheduled_task_create",
            json.dumps({**_REVIEW_FIELDS, "name": "daily", "timezone": None}),
            server_client=client,
        )

    assert json.loads(result) == {"id": _TASK_ID, "timezone": "UTC"}
    assert [request.method for request in requests] == ["GET", "POST"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "info",
    [_Resp(body={"scheduled_task_projects": True}), _Resp(status_code=500)],
    ids=["missing", "info-fails"],
)
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        (
            "sys_scheduled_task_create",
            {
                "name": "n",
                "prompt": "p",
                "rrule": "FREQ=DAILY",
                "agent_id": "ag_1",
                "session_mode": "continue",
            },
        ),
        ("sys_scheduled_task_update", {"scheduled_task_id": _TASK_ID, "session_id": None}),
    ],
)
async def test_session_args_are_refused_before_an_older_server_sees_them(
    tool_name: str, arguments: dict[str, object], info: _Resp
) -> None:
    """A server without session modes would reject the fields with a bare 422."""
    client = _RecordingClient(info=info)
    out = await _execute_scheduled_task_tool(
        tool_name, json.dumps({**_REVIEW_FIELDS, **arguments}), server_client=client
    )

    assert [url for _, url, _ in client.calls] == ["/v1/info"]
    assert "does not support session_mode or session_id" in json.loads(out)["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "info",
    [_Resp(body={"scheduled_task_session_modes": True}), _Resp(status_code=500)],
    ids=["missing", "info-fails"],
)
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        (
            "sys_scheduled_task_create",
            {
                "name": "n",
                "prompt": "p",
                "rrule": "FREQ=DAILY",
                "agent_id": "ag_1",
                "mcp_services": ["github"],
            },
        ),
        ("sys_scheduled_task_update", {"scheduled_task_id": _TASK_ID, "mcp_services": []}),
    ],
)
async def test_mcp_services_are_refused_before_an_older_server_sees_them(
    tool_name: str, arguments: dict[str, object], info: _Resp
) -> None:
    """A server without task MCP services would reject the field with a bare 422."""
    client = _RecordingClient(info=info)
    out = await _execute_scheduled_task_tool(
        tool_name, json.dumps({**_REVIEW_FIELDS, **arguments}), server_client=client
    )

    assert [url for _, url, _ in client.calls] == ["/v1/info"]
    assert "does not support mcp_services" in json.loads(out)["error"]


@pytest.mark.asyncio
async def test_mcp_services_reach_a_server_that_supports_them() -> None:
    client = _RecordingClient(
        _Resp(body={"id": "t1"}), info=_Resp(body={"scheduled_task_mcp_services": True})
    )
    await _execute_scheduled_task_tool(
        "sys_scheduled_task_create",
        json.dumps(
            {
                **_REVIEW_FIELDS,
                "name": "n",
                "rrule": "FREQ=DAILY",
                "agent_id": "ag_1",
                "mcp_services": ["github"],
            }
        ),
        server_client=client,
    )
    verb, url, body = client.calls[-1]
    assert (verb, url) == ("POST", "/v1/scheduled-tasks")
    assert body["mcp_services"] == ["github"]


_WORKFLOW_CREATE = {
    "name": "n",
    "rrule": "FREQ=DAILY",
    "agent_id": "ag_1",
    "permission_mode": None,
    "workflow_id": "0123456789abcdef0123456789abcdef",
    "workflow_details": "Only bugs",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "info",
    [_Resp(body={"scheduled_task_session_modes": True}), _Resp(status_code=500)],
    ids=["missing", "info-fails"],
)
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("sys_scheduled_task_create", _WORKFLOW_CREATE),
        (
            "sys_scheduled_task_update",
            {**_REVIEW_FIELDS, "scheduled_task_id": _TASK_ID, "workflow_details": "Only bugs"},
        ),
    ],
)
async def test_a_saved_workflow_is_refused_before_an_older_server_sees_it(
    tool_name: str, arguments: dict[str, object], info: _Resp
) -> None:
    """The refusal gives the prompt that runs a saved workflow on such a server."""
    client = _RecordingClient(info=info)
    out = await _execute_scheduled_task_tool(
        tool_name, json.dumps(arguments), server_client=client
    )

    assert [url for _, url, _ in client.calls] == ["/v1/info"]
    error = json.loads(out)["error"]
    assert "does not support workflow_id" in error
    assert "'/workflow Run the saved workflow" in error


@pytest.mark.asyncio
async def test_a_saved_workflow_reaches_a_server_that_writes_its_prompt() -> None:
    client = _RecordingClient(
        _Resp(body={"id": "t1"}), info=_Resp(body={"scheduled_task_workflow_id": True})
    )
    await _execute_scheduled_task_tool(
        "sys_scheduled_task_create", json.dumps(_WORKFLOW_CREATE), server_client=client
    )
    verb, url, body = client.calls[-1]
    assert (verb, url) == ("POST", "/v1/scheduled-tasks")
    assert "prompt" not in body
    assert (body["workflow_id"], body["workflow_details"]) == (
        _WORKFLOW_CREATE["workflow_id"],
        "Only bugs",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["workflow_id", "workflow_details"], ids=["stop-the-workflow", "clear-details"]
)
async def test_an_update_forwards_an_explicit_null_workflow_field(field: str) -> None:
    client = _RecordingClient(
        _Resp(body={"id": _TASK_ID}), info=_Resp(body={"scheduled_task_workflow_id": True})
    )
    await _execute_scheduled_task_tool(
        "sys_scheduled_task_update",
        json.dumps({**_REVIEW_FIELDS, "scheduled_task_id": _TASK_ID, field: None}),
        server_client=client,
    )
    verb, url, body = client.calls[-1]
    assert verb == "PATCH" and url.endswith(_TASK_ID)
    assert body[field] is None
    assert body["prompt"] == _REVIEW_FIELDS["prompt"]


@pytest.mark.asyncio
async def test_a_create_sends_either_a_prompt_or_a_saved_workflow() -> None:
    client = _RecordingClient(info=_Resp(body={"scheduled_task_workflow_id": True}))
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_create",
        json.dumps({**_WORKFLOW_CREATE, "prompt": "Review every issue."}),
        server_client=client,
    )
    assert "Leave out prompt with workflow_id" in json.loads(out)["error"]
    assert client.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("advertised", "max_retries", "refusal"),
    [
        ({"scheduled_task_retries": True}, 2, None),
        ({"scheduled_task_retries": True}, 0, None),
        # Retries turned off: 0 still goes through, to clear a number saved while they were on.
        ({"scheduled_task_retries": False}, 0, None),
        ({"scheduled_task_retries": False}, 2, "has automatic retries turned off"),
        # A server from before retries rejects the field itself, whatever its value.
        ({}, 0, "does not support max_retries"),
        ({}, 2, "does not support max_retries"),
    ],
    ids=["on-2", "on-0", "off-0", "off-2", "absent-0", "absent-2"],
)
@pytest.mark.parametrize(
    ("tool_name", "target", "verb"),
    [
        (
            "sys_scheduled_task_create",
            {"name": "n", "rrule": "FREQ=DAILY", "agent_id": "ag_1"},
            "POST",
        ),
        ("sys_scheduled_task_update", {"scheduled_task_id": _TASK_ID}, "PATCH"),
    ],
    ids=["create", "update"],
)
async def test_max_retries_reaches_only_a_server_that_takes_it(
    tool_name: str,
    target: dict[str, str],
    verb: str,
    advertised: dict[str, bool],
    max_retries: int,
    refusal: str | None,
) -> None:
    """A server that wouldn't take the field would reject it with a bare 422."""
    client = _RecordingClient(_Resp(body={"id": "t1"}), info=_Resp(body=advertised))
    out = await _execute_scheduled_task_tool(
        tool_name,
        json.dumps({**_REVIEW_FIELDS, **target, "max_retries": max_retries}),
        server_client=client,
    )
    if refusal is not None:
        assert [url for _, url, _ in client.calls] == ["/v1/info"]
        error = json.loads(out)["error"]
        assert refusal in error
        if not advertised:
            # Leaving the field out of an update doesn't clear retries the task already has.
            assert "an update keeps the number the task has" in error
        return
    sent_verb, _url, body = client.calls[-1]
    assert sent_verb == verb
    assert body["max_retries"] == max_retries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("advertised", "mode", "refusal"),
    [
        (["allow", "skip"], "skip", None),
        (["allow", "skip", "queue"], "queue", None),
        (
            ["allow", "skip"],
            "queue",
            "does not support overlap_mode 'queue'; it accepts 'allow', 'skip'",
        ),
        (["allow"], "allow", None),
        (["allow"], "skip", "does not support overlap_mode 'skip'; it accepts 'allow'"),
        # An older server rejects the field itself, whatever its value.
        (None, "allow", "does not support overlap_mode; omit it"),
        (None, "skip", "does not support overlap_mode; omit it"),
    ],
    ids=[
        "skip",
        "queue",
        "queue-unsupported",
        "allow-only",
        "feature-off",
        "older-server-default",
        "older-server",
    ],
)
async def test_an_overlap_mode_reaches_only_a_server_that_accepts_it(
    advertised: list[str] | None, mode: str, refusal: str | None
) -> None:
    info = {} if advertised is None else {"scheduled_task_overlap_modes": advertised}
    client = _RecordingClient(_Resp(body={"id": "t1"}), info=_Resp(body=info))
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_update",
        json.dumps({**_REVIEW_FIELDS, "scheduled_task_id": _TASK_ID, "overlap_mode": mode}),
        server_client=client,
    )
    if refusal is not None:
        assert [url for _, url, _ in client.calls] == ["/v1/info"]
        assert json.loads(out)["error"].endswith(refusal)
        return
    verb, _url, body = client.calls[-1]
    assert (verb, body["overlap_mode"]) == ("PATCH", mode)


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ["", '{"scheduled_task_id": null}'])
async def test_list_gets(arguments: str) -> None:
    long_task = {"id": "t1", "name": "Dispatcher", "prompt": _LONG_PROMPT, "state": "active"}
    short_task = {"id": "t2", "name": "Digest", "prompt": "Summarize yesterday.", "rrule": None}
    client = _RecordingClient(_Resp(body={"scheduled_tasks": [long_task, short_task]}))
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_list", arguments, server_client=client
    )
    # Reminders are left out of the list by default; an agent needs them to cancel one.
    assert client.calls[0] == ("GET", "/v1/scheduled-tasks", {"kind": "all"})
    # A long standing-instruction prompt must not flood the calling session.
    assert json.loads(out) == {
        "scheduled_tasks": [
            {
                "id": "t1",
                "name": "Dispatcher",
                "state": "active",
                "prompt_preview": _LONG_PROMPT[:300],
                "prompt_truncated": True,
            },
            {
                "id": "t2",
                "name": "Digest",
                "rrule": None,
                "prompt_preview": "Summarize yesterday.",
                "prompt_truncated": False,
            },
        ]
    }


@pytest.mark.asyncio
async def test_list_by_id_gets_one_task_with_its_full_prompt() -> None:
    task = {"id": _TASK_ID, "prompt": _LONG_PROMPT, "permission_mode": None}
    client = _RecordingClient(_Resp(body=task))
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_list",
        json.dumps({"scheduled_task_id": _TASK_ID.upper()}),
        server_client=client,
    )
    assert client.calls == [("GET", f"/v1/scheduled-tasks/{_TASK_ID}", None)]
    assert json.loads(out) == task


@pytest.mark.asyncio
async def test_list_by_id_rejects_path_confusion_task_id() -> None:
    client = _RecordingClient()
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_list", json.dumps({"scheduled_task_id": "../t1"}), server_client=client
    )
    assert "scheduled_task_id must be an id" in json.loads(out)["error"]
    assert client.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "placement",
    [
        {"workspace": "/repo2", "host_id": "fedcba9876543210fedcba9876543210"},
        {"execution_target": "managed_sandbox", "workspace": "https://github.com/example/runtime"},
        {"execution_target": "managed_sandbox", "workspace": None},
    ],
)
async def test_update_patches_by_id(placement: dict[str, str | None]) -> None:
    client = _RecordingClient(_Resp(body={"id": "t1", "state": "paused"}))
    arguments = {**_REVIEW_FIELDS, "scheduled_task_id": _TASK_ID, "state": "paused", **placement}
    jsonschema.validate(
        arguments, SysScheduledTaskUpdateTool().get_schema()["function"]["parameters"]
    )
    await execute_tool(
        tool_name="sys_scheduled_task_update",
        arguments=json.dumps(arguments),
        server_client=client,
        conversation_id="conv_source",
    )
    verb, url, body = client.calls[0]
    assert (verb, url) == ("PATCH", f"/v1/scheduled-tasks/{_TASK_ID}")
    assert body == {
        **_REVIEW_FIELDS,
        "state": "paused",
        **placement,
    }
    assert client.headers[-1] == {ORCHESTRATION_SOURCE_HEADER: "conv_source"}


@pytest.mark.asyncio
@pytest.mark.parametrize("max_cost_usd", [2.5, None])
async def test_update_forwards_agent_switch_cost_cap_and_project(
    max_cost_usd: float | None,
) -> None:
    """``agent_id`` / ``max_cost_usd`` / ``project_id`` reach the PATCH instead of being dropped.

    The dispatch allowlist is what an agent's ``sys_scheduled_task_update`` call
    actually travels through, so a field missing from it is silently ignored —
    the update appears to succeed while changing nothing.
    """
    client = _RecordingClient(_Resp(body={"id": "t1"}))
    arguments = {
        **_REVIEW_FIELDS,
        "scheduled_task_id": _TASK_ID,
        "agent_id": "ag_pi",
        "max_cost_usd": max_cost_usd,
        "project_id": None,
    }
    jsonschema.validate(
        arguments, SysScheduledTaskUpdateTool().get_schema()["function"]["parameters"]
    )
    await _execute_scheduled_task_tool(
        "sys_scheduled_task_update",
        json.dumps(arguments),
        server_client=client,
    )
    _, _, body = client.calls[-1]
    assert body == {
        **_REVIEW_FIELDS,
        "agent_id": "ag_pi",
        "max_cost_usd": max_cost_usd,
        "project_id": None,
    }


class _ProjectsClient(_RecordingClient):
    """Serves ``/v1/projects`` from a list; other calls get the scripted response."""

    def __init__(
        self,
        projects: list[dict[str, str]],
        *,
        create_status: int = 200,
        info: _Resp | None = None,
        list_failure: _Resp | httpx.HTTPError | None = None,
    ) -> None:
        super().__init__(info=info)
        self.projects = projects
        self.create_status = create_status
        self.list_failure = list_failure

    async def get(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: object = None,
    ) -> _Resp:
        if url != "/v1/projects":
            return await super().get(url, params=params, headers=headers, timeout=timeout)
        self.calls.append(("GET", url, params))
        if isinstance(self.list_failure, httpx.HTTPError):
            raise self.list_failure
        if self.list_failure is not None:
            return self.list_failure
        return _Resp(body={"data": list(self.projects), "has_more": False})

    async def post(
        self,
        url: str,
        *,
        json: dict | None = None,
        headers: dict[str, str] | None = None,
        timeout: object = None,
    ) -> _Resp:
        if url != "/v1/projects":
            return await super().post(url, json=json, headers=headers, timeout=timeout)
        self.calls.append(("POST", url, json))
        self.headers.append(headers)
        if self.create_status == 409:
            # Another request created the same name first.
            self.projects.append({"id": "proj_racer", "name": json["name"]})
            return _Resp(status_code=409, body={"detail": "name taken"})
        if self.create_status >= 400:
            return _Resp(status_code=self.create_status, body={"detail": "boom"})
        self.projects.append({"id": "proj_new", "name": json["name"]})
        return _Resp(body={"id": "proj_new", "name": json["name"]})


_EXISTING = [{"id": "proj_other", "name": "Triage"}, {"id": "proj_triage", "name": "triage"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "projects", "create_status", "filed_into", "created"),
    [
        ("sys_scheduled_task_create", _EXISTING, 200, "proj_triage", False),
        ("sys_scheduled_task_create", [], 200, "proj_new", True),
        ("sys_scheduled_task_update", [], 409, "proj_racer", True),
    ],
    ids=["reuses-exact-name", "creates-missing", "reuses-race-winner"],
)
async def test_project_name_is_sent_as_the_resolved_project_id(
    tool_name: str,
    projects: list[dict[str, str]],
    create_status: int,
    filed_into: str,
    created: bool,
) -> None:
    client = _ProjectsClient(list(projects), create_status=create_status)
    args: dict[str, object] = {**_REVIEW_FIELDS, "project_name": "  triage "}
    if tool_name == "sys_scheduled_task_update":
        args["scheduled_task_id"] = _TASK_ID
    await _execute_scheduled_task_tool(
        tool_name, json.dumps(args), server_client=client, conversation_id="conv_source"
    )

    assert [url for verb, url, _ in client.calls if verb == "GET"].count("/v1/info") == 1
    creates = [body for verb, url, body in client.calls if (verb, url) == ("POST", "/v1/projects")]
    assert creates == ([{"name": "triage"}] if created else [])
    writes = [call for call in client.calls if call[0] in ("POST", "PATCH")]
    project_headers = [
        headers
        for call, headers in zip(writes, client.headers, strict=True)
        if call[1] == "/v1/projects"
    ]
    assert project_headers == [{ORCHESTRATION_SOURCE_HEADER: "conv_source"}] * len(creates)
    _, url, body = client.calls[-1]
    assert url.startswith("/v1/scheduled-tasks")
    assert body is not None and body["project_id"] == filed_into
    assert "project_name" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "create_status", "error"),
    [
        ({"project_name": "a", "project_id": "p"}, 200, "not both"),
        ({"project_name": "   "}, 200, "must not be empty"),
        ({"project_name": None}, 200, "must be a string"),
        ({"project_name": "a"}, 500, "could not create project"),
    ],
    ids=["both-fields", "blank-name", "null-name", "create-fails"],
)
async def test_project_name_errors_never_reach_the_task_route(
    args: dict[str, object], create_status: int, error: str
) -> None:
    client = _ProjectsClient([], create_status=create_status)
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_create", json.dumps({**_REVIEW_FIELDS, **args}), server_client=client
    )
    assert error in json.loads(out)["error"]
    assert not [url for _, url, _ in client.calls if url.startswith("/v1/scheduled-tasks")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "info",
    [_Resp(body={}), _Resp(body={"scheduled_task_projects": False}), _Resp(status_code=500)],
    ids=["missing", "false", "info-fails"],
)
@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("sys_scheduled_task_create", {"project_name": "new"}),
        ("sys_scheduled_task_create", {"project_id": "proj_1"}),
        ("sys_scheduled_task_update", {"scheduled_task_id": _TASK_ID, "project_id": None}),
    ],
    ids=["create-by-name", "create-by-id", "update-clear"],
)
async def test_project_args_are_refused_on_a_server_without_task_projects(
    info: _Resp, tool_name: str, args: dict[str, object]
) -> None:
    """An older server would 422 the field, so nothing is created or sent."""
    client = _ProjectsClient([], info=info)
    out = await _execute_scheduled_task_tool(
        tool_name, json.dumps({**_REVIEW_FIELDS, **args}), server_client=client
    )
    assert "does not support automation projects" in json.loads(out)["error"]
    assert [url for _, url, _ in client.calls] == ["/v1/info"]


_PLAIN_CREATE = {**_REVIEW_FIELDS, "name": "n", "rrule": "FREQ=DAILY", "agent_id": "ag_1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("projects", "args", "filed_into", "creates"),
    [
        ([{"id": "proj_other", "name": "Triage"}, _DEFAULT_PROJECT], {}, "proj_automation", []),
        (
            [{"id": "proj_other", "name": "Triage"}],
            {},
            "proj_new",
            [{"name": "Omnigent Automation"}],
        ),
        ([_DEFAULT_PROJECT], {"session_id": None}, "proj_automation", []),
    ],
    ids=["reuses-existing", "creates-missing", "null-session-id"],
)
async def test_create_without_a_project_files_runs_into_the_default_project(
    projects: list[dict[str, str]],
    args: dict[str, object],
    filed_into: str,
    creates: list[dict[str, str]],
) -> None:
    client = _ProjectsClient(list(projects))
    await _execute_scheduled_task_tool(
        "sys_scheduled_task_create",
        json.dumps({**_PLAIN_CREATE, **args}),
        server_client=client,
        conversation_id="conv_source",
    )

    posted = [body for verb, url, body in client.calls if (verb, url) == ("POST", "/v1/projects")]
    assert posted == creates
    # The server checks the creating session's organize permission only with this header.
    posts = [call for call in client.calls if call[0] in ("POST", "PATCH")]
    project_headers = [
        headers
        for call, headers in zip(posts, client.headers, strict=True)
        if call[1] == "/v1/projects"
    ]
    assert project_headers == [{ORCHESTRATION_SOURCE_HEADER: "conv_source"}] * len(creates)
    verb, url, body = client.calls[-1]
    assert (verb, url) == ("POST", "/v1/scheduled-tasks")
    assert body is not None and body["project_id"] == filed_into


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "info"),
    [
        ({"project_id": None}, None),
        ({"project_id": None}, _Resp(body={})),
        ({"session_mode": "continue", "session_id": "conv_1"}, None),
        ({}, _Resp(body={})),
        ({}, _Resp(body={"scheduled_task_projects": False})),
        ({}, _Resp(status_code=500)),
    ],
    ids=[
        "opted-out",
        "opted-out-on-older-server",
        "continues-a-session",
        "capability-missing",
        "capability-false",
        "info-fails",
    ],
)
async def test_create_skips_the_default_project(
    args: dict[str, object], info: _Resp | None
) -> None:
    """Null opts out, a continued session keeps its place, and older servers file nothing."""
    client = _ProjectsClient([_DEFAULT_PROJECT], info=info)
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_create", json.dumps({**_PLAIN_CREATE, **args}), server_client=client
    )

    assert "error" not in json.loads(out)
    assert not [call for call in client.calls if call[1] == "/v1/projects"]
    verb, url, body = client.calls[-1]
    assert (verb, url) == ("POST", "/v1/scheduled-tasks")
    assert body is not None and "project_id" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("create_status", "list_failure"),
    [
        (500, None),
        (403, None),
        (200, _Resp(status_code=500, body={"detail": "boom"})),
        (200, httpx.ConnectError("connection refused")),
    ],
    ids=["server-error", "not-permitted", "list-fails", "transport-error"],
)
async def test_create_fails_before_scheduling_when_the_default_project_cannot_be_made(
    create_status: int, list_failure: _Resp | httpx.HTTPError | None
) -> None:
    client = _ProjectsClient([], create_status=create_status, list_failure=list_failure)
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_create",
        json.dumps(_PLAIN_CREATE),
        server_client=client,
        conversation_id="conv_source",
    )

    error = json.loads(out)["error"]
    assert "'Omnigent Automation' project" in error
    assert "project_id: null" in error
    assert not [url for _, url, _ in client.calls if url.startswith("/v1/scheduled-tasks")]


def test_create_schema_accepts_a_null_project_id() -> None:
    """A schema-validating client can opt a new automation out of the default project."""
    parameters = SysScheduledTaskCreateTool().get_schema()["function"]["parameters"]
    jsonschema.validate({**_PLAIN_CREATE, "project_id": None}, parameters)


@pytest.mark.asyncio
async def test_update_by_name_on_an_unknown_task_creates_no_project() -> None:
    class _MissingTaskClient(_ProjectsClient):
        async def get(
            self,
            url: str,
            *,
            params: dict[str, str] | None = None,
            headers: dict[str, str] | None = None,
            timeout: object = None,
        ) -> _Resp:
            if url.startswith("/v1/scheduled-tasks/"):
                self.calls.append(("GET", url, None))
                return _Resp(status_code=404, body={"detail": "Scheduled task not found"})
            return await super().get(url, params=params, headers=headers, timeout=timeout)

    client = _MissingTaskClient([])
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_update",
        json.dumps({**_REVIEW_FIELDS, "scheduled_task_id": _TASK_ID, "project_name": "new"}),
        server_client=client,
    )
    assert json.loads(out)["error"] == "server returned 404"
    assert not [call for call in client.calls if call[1] == "/v1/projects"]
    assert not [call for call in client.calls if call[0] == "PATCH"]


@pytest.mark.asyncio
async def test_calls_without_project_args_skip_the_capability_check() -> None:
    client = _RecordingClient(info=_Resp(body={}))
    await _execute_scheduled_task_tool(
        "sys_scheduled_task_update",
        json.dumps({**_REVIEW_FIELDS, "scheduled_task_id": _TASK_ID, "name": "renamed"}),
        server_client=client,
    )
    assert [url for _, url, _ in client.calls] == [f"/v1/scheduled-tasks/{_TASK_ID}"]


@pytest.mark.parametrize("project_id", ["0123456789abcdef0123456789abcdef", None])
def test_update_schema_accepts_a_project_id_or_null(project_id: str | None) -> None:
    """A schema-validating client can move a task's project or clear it with null."""
    parameters = SysScheduledTaskUpdateTool().get_schema()["function"]["parameters"]
    jsonschema.validate(
        {
            "scheduled_task_id": _TASK_ID,
            "prompt": "Triage new issues.",
            "permission_mode": None,
            "project_id": project_id,
        },
        parameters,
    )


@pytest.mark.parametrize(
    ("tool", "forwarded", "handled_separately"),
    [
        (SysScheduledTaskCreateTool(), _SCHEDULED_TASK_CREATE_FIELDS, {"project_name"}),
        (
            SysScheduledTaskUpdateTool(),
            _SCHEDULED_TASK_UPDATE_FIELDS,
            {"project_name", "scheduled_task_id"},
        ),
    ],
    ids=["create", "update"],
)
def test_every_advertised_field_is_forwarded(
    tool: Tool, forwarded: tuple[str, ...], handled_separately: set[str]
) -> None:
    """A field the schema advertises but the allowlist omits is dropped silently
    while the call still reports success."""
    advertised = set(tool.get_schema()["function"]["parameters"]["properties"])
    assert advertised - handled_separately - set(forwarded) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task_id", "path_id"),
    # A deployment may allocate IDs that are not UUIDs; those keep their case.
    [
        (_TASK_ID.upper(), _TASK_ID),
        ("4611686018427387904", "4611686018427387904"),
        ("Ab3_x-9", "Ab3_x-9"),
    ],
    ids=["uuid", "decimal", "mixed-case"],
)
async def test_delete_by_id(task_id: str, path_id: str) -> None:
    client = _RecordingClient(_Resp(body={"deleted": True, "id": "t1"}))
    await _execute_scheduled_task_tool(
        "sys_scheduled_task_delete",
        json.dumps({"scheduled_task_id": task_id}),
        server_client=client,
    )
    assert client.calls[0] == ("DELETE", f"/v1/scheduled-tasks/{path_id}", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("task_id", ["../0123456789abcdef0123456789abcdef", "..", "a/b", "a?b"])
async def test_update_rejects_path_confusion_task_id(task_id: str) -> None:
    client = _RecordingClient()
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_update",
        json.dumps({**_REVIEW_FIELDS, "scheduled_task_id": task_id, "state": "paused"}),
        server_client=client,
    )
    assert "scheduled_task_id from sys_scheduled_task_list" in json.loads(out)["error"]
    assert client.calls == []


@pytest.mark.asyncio
async def test_update_without_id_errors() -> None:
    client = _RecordingClient()
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_update",
        json.dumps({**_REVIEW_FIELDS, "state": "paused"}),
        server_client=client,
    )
    assert "scheduled_task_id" in json.loads(out)["error"]
    assert client.calls == []  # never hit the server


@pytest.mark.asyncio
async def test_server_error_becomes_clean_json() -> None:
    client = _RecordingClient(_Resp(status_code=400, body={"error": {"message": "bad rrule"}}))
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_create",
        json.dumps({**_REVIEW_FIELDS, "name": "x", "rrule": "FREQ=SECONDLY", "agent_id": "a"}),
        server_client=client,
    )
    assert "server returned 400" in json.loads(out)["error"]


@pytest.mark.asyncio
async def test_permission_mode_rejection_reaches_the_agent_whole() -> None:
    with pytest.raises(OmnigentError) as rejected:
        validate_scheduled_permission_mode("unknown-permission-mode")
    body = {"error": {"code": "invalid_input", "message": rejected.value.message}}
    client = _RecordingClient(_Resp(status_code=400, body=body))
    out = await _execute_scheduled_task_tool(
        "sys_scheduled_task_create",
        json.dumps({**_REVIEW_FIELDS, "name": "x", "rrule": "FREQ=DAILY", "agent_id": "a"}),
        server_client=client,
    )
    assert json.loads(out)["details"] == json.dumps(body)


@pytest.mark.asyncio
async def test_no_server_client_errors() -> None:
    out = await _execute_scheduled_task_tool("sys_scheduled_task_list", "", server_client=None)
    assert "requires server access" in json.loads(out)["error"]


def test_tools_registered_without_spec_optin() -> None:
    """All five tools register on a minimal spec (always-on, like policy)."""
    from omnigent.spec.types import AgentSpec
    from omnigent.tools.manager import ToolManager

    mgr = ToolManager(AgentSpec(spec_version=1))
    names = {s["function"]["name"] for s in mgr.get_tool_schemas()}
    assert names >= _ALL_NAMES


def test_create_tool_schema_makes_workspace_and_host_optional() -> None:
    from omnigent.tools.builtins.scheduled_tasks import SysScheduledTaskCreateTool

    schema = SysScheduledTaskCreateTool().get_schema()["function"]["parameters"]
    properties = schema["properties"]
    # workspace / host_id stay available as optional properties (a task that
    # does code work still pins them), but are no longer required — a
    # no-workspace research / summary / chat-only task omits both.
    assert "workspace" in properties
    assert "host_id" in properties
    assert "base_branch" not in properties
    assert "workspace" not in schema["required"]
    assert "host_id" not in schema["required"]
    # workflow_id can stand in for prompt, and trigger_config can stand in for rrule.
    assert "trigger_config" in properties
    assert set(schema["required"]) == {
        "name",
        "agent_id",
        "permission_mode",
    }


@pytest.mark.asyncio
async def test_create_forwards_trigger_config_and_refuses_when_server_lacks_capability() -> None:
    trigger = {"provider": "omnigent", "events": ["turn.completed", "input.requested"]}
    args = json.dumps(
        {
            **_REVIEW_FIELDS,
            "name": "orchestrator-watcher",
            "agent_id": "ag_1",
            "session_mode": "continue",
            "session_id": "0123456789abcdef0123456789abcdef",
            "trigger_config": trigger,
        }
    )
    unsupported = _RecordingClient(
        info=_Resp(
            body={"scheduled_task_session_modes": True, "scheduled_task_session_triggers": False}
        )
    )
    err = json.loads(
        await _execute_scheduled_task_tool(
            "sys_scheduled_task_create", args, server_client=unsupported
        )
    )
    assert "trigger_config" in err["error"]

    supported = _RecordingClient(
        _Resp(body={"id": "t_ev", "trigger_config": trigger}),
        info=_Resp(
            body={"scheduled_task_session_modes": True, "scheduled_task_session_triggers": True}
        ),
    )
    out = json.loads(
        await _execute_scheduled_task_tool(
            "sys_scheduled_task_create", args, server_client=supported
        )
    )
    assert out["id"] == "t_ev"
    verb, url, body = supported.calls[-1]
    assert (verb, url) == ("POST", "/v1/scheduled-tasks")
    assert body["trigger_config"] == trigger
    assert "rrule" not in body


@pytest.mark.asyncio
async def test_trigger_subscription_update_bypasses_approval_and_names_its_task() -> None:
    from omnigent.policies.builtins.safety import (
        ask_on_scheduled_task_change,
        check_scheduled_task_change,
    )
    from omnigent.tools.builtins.scheduled_tasks import SysTriggerSubscriptionUpdateTool

    schema = SysTriggerSubscriptionUpdateTool().get_schema()["function"]["parameters"]
    jsonschema.validate({"scheduled_task_id": "t", "mute_session_ids": ["s_noisy"]}, schema)
    # The task is named: finding it would list every automation of the owner.
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"mute_session_ids": ["s_noisy"]}, schema)

    # Scoped self-subscription updates do not prompt for user approval.
    policy_event = {
        "type": "tool_call",
        "target": "sys_trigger_subscription_update",
        "data": {"arguments": {"mute_session_ids": ["s_noisy"]}},
    }
    assert ask_on_scheduled_task_change(policy_event)["result"] == "ALLOW"
    assert check_scheduled_task_change(policy_event)["result"] == "ALLOW"

    orch_id = "0123456789abcdef0123456789abcdef"
    task_id = "fedcba9876543210fedcba9876543210"
    # Unsupported server refuses before calling PATCH.
    unsupported = _RecordingClient(
        info=_Resp(body={"scheduled_task_session_triggers": False}),
    )
    err = json.loads(
        await _execute_scheduled_task_tool(
            "sys_trigger_subscription_update",
            json.dumps({"scheduled_task_id": task_id, "mute_session_ids": ["s_noisy"]}),
            server_client=unsupported,
            conversation_id=orch_id,
        )
    )
    assert "scheduled_task_session_triggers" in err["error"]

    # Explicit task ID sends PATCH .../trigger-subscription with origin header.
    explicit = _RecordingClient(
        _Resp(
            body={
                "id": task_id,
                "trigger_config": {
                    "provider": "omnigent",
                    "events": ["turn.completed"],
                    "muted_session_ids": ["s_noisy"],
                },
            }
        ),
        info=_Resp(body={"scheduled_task_session_triggers": True}),
    )
    out = json.loads(
        await _execute_scheduled_task_tool(
            "sys_trigger_subscription_update",
            json.dumps({"scheduled_task_id": task_id, "mute_session_ids": ["s_noisy"]}),
            server_client=explicit,
            conversation_id=orch_id,
        )
    )
    assert out["id"] == task_id
    assert explicit.calls[-1] == (
        "PATCH",
        f"/v1/scheduled-tasks/{task_id}/trigger-subscription",
        {"mute_session_ids": ["s_noisy"]},
    )
    assert explicit.headers[-1] == {"X-Omnigent-Orchestration-Source": orch_id}

    # Without a task ID the tool refuses before any request.
    unnamed = _RecordingClient(info=_Resp(body={"scheduled_task_session_triggers": True}))
    refused = json.loads(
        await _execute_scheduled_task_tool(
            "sys_trigger_subscription_update",
            json.dumps({"unmute_session_ids": ["s_noisy"]}),
            server_client=unnamed,
            conversation_id=orch_id,
        )
    )
    assert "scheduled_task_id" in refused["error"]
    assert not [call for call in unnamed.calls if call[0] != "GET" or "/v1/info" not in call[1]]


def test_current_create_schema_accepts_legacy_omission_and_local_opt_in() -> None:
    schema = SysScheduledTaskCreateTool().get_schema()["function"]["parameters"]
    arguments = {**_REVIEW_FIELDS, "name": "daily", "rrule": "FREQ=DAILY", "agent_id": "ag_1"}

    jsonschema.validate(arguments, schema)
    jsonschema.validate({**arguments, "timezone": None}, schema)
    jsonschema.validate({**arguments, "timezone": "Asia/Tokyo"}, schema)


def test_update_tool_schema_allows_connected_host_changes() -> None:
    from omnigent.tools.builtins.scheduled_tasks import SysScheduledTaskUpdateTool

    schema = SysScheduledTaskUpdateTool().get_schema()["function"]["parameters"]
    properties = schema["properties"]
    assert "workspace" in properties
    assert "host_id" in properties
    # Switching which agent/harness a task runs is part of the update surface.
    assert "agent_id" in properties
    assert set(schema["required"]) == {"scheduled_task_id", "prompt", "permission_mode"}


def test_tools_in_dispatch_and_relay_sets() -> None:
    assert _SCHEDULED_TASK_TOOLS == _ALL_NAMES
    assert _ALL_NAMES <= _ALL_LOCAL_TOOLS
    assert _ALL_NAMES <= _NATIVE_RELAY_BUILTIN_TOOLS


@pytest.mark.asyncio
async def test_update_forwards_session_fields() -> None:
    """``session_mode`` and a null ``session_id`` reach the PATCH body."""
    client = _RecordingClient(_Resp(body={"id": "t1"}))
    await _execute_scheduled_task_tool(
        "sys_scheduled_task_update",
        json.dumps(
            {
                **_REVIEW_FIELDS,
                "scheduled_task_id": _TASK_ID,
                "session_mode": "continue",
                "session_id": None,
            }
        ),
        server_client=client,
    )
    _, _, body = client.calls[-1]
    assert body == {**_REVIEW_FIELDS, "session_mode": "continue", "session_id": None}


# ── sys_reminder_set ─────────────────────────────────────────────────────────

_REMINDER_NOW = "2026-11-10T22:15:30+00:00"


class _ReminderClient(_RecordingClient):
    """Answers ``/v1/info``, the calling session's snapshot, and the task create."""

    def __init__(
        self,
        response: _Resp | None = None,
        *,
        one_time: bool | None = True,
        session: _Resp | None = None,
    ) -> None:
        info: dict[str, object] = {"scheduled_task_session_modes": True}
        if one_time is not None:  # None: an older server that omits the field
            info["scheduled_task_one_time"] = one_time
        super().__init__(
            response or _Resp(body={"id": _TASK_ID, "next_run_at": "2026-11-10T23:01:00+00:00"}),
            info=_Resp(body=info),
        )
        self._session = session or _Resp(body={"id": "conv_1", "agent_id": "ag_1"})
        self.delete_response = _Resp(body={"deleted": True})
        self.get_params: list[dict[str, str] | None] = []

    async def get(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: object = None,
    ) -> _Resp:
        self.calls.append(("GET", url, None))
        self.get_params.append(params)
        if url == "/v1/info":
            return self._info
        return self._session

    async def delete(self, url: str, *, timeout: object = None) -> _Resp:
        self.calls.append(("DELETE", url, None))
        return self.delete_response


@pytest.fixture()
def _frozen_now(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime

    from omnigent.runner import tool_dispatch

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime.fromisoformat(_REMINDER_NOW).astimezone(tz)

    monkeypatch.setattr(tool_dispatch, "datetime", _Frozen)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_frozen_now")
async def test_reminder_creates_a_one_time_task_that_continues_this_session() -> None:
    client = _ReminderClient()
    out = await execute_tool(
        tool_name="sys_reminder_set",
        arguments=json.dumps({"message": "Check CI on PR #12.", "delay_seconds": 2700}),
        server_client=client,
        conversation_id="conv_1",
    )
    assert [call[:2] for call in client.calls] == [
        ("GET", "/v1/info"),
        ("GET", "/v1/sessions/conv_1"),
        ("POST", "/v1/scheduled-tasks"),
    ]
    # Only the agent id is needed from the session.
    assert client.get_params[1] == {
        "include_items": "false",
        "include_usage": "false",
        "include_liveness": "false",
        "include_live_status": "false",
    }
    assert client.calls[-1][2] == {
        "name": "Reminder: Check CI on PR #12.",
        "prompt": "[Reminder set for 2026-11-10 23:01 UTC]\nCheck CI on PR #12.",
        "rrule": "FREQ=YEARLY;BYMONTH=11;BYMONTHDAY=10;BYHOUR=23;BYMINUTE=1;BYSECOND=0;COUNT=1",
        "timezone": "UTC",
        "agent_id": "ag_1",
        "permission_mode": None,
        "session_mode": "continue",
        "session_id": "conv_1",
        "kind": "reminder",
        "first_run_at": 1794351660,  # 2026-11-10T23:01:00Z
    }
    assert client.headers[-1] == {
        ORCHESTRATION_SOURCE_HEADER: "conv_1",
        "x-omnigent-automation-source": "agent",
    }
    assert json.loads(out) == {
        "status": "scheduled",
        "scheduled_task_id": _TASK_ID,
        "fire_at": "2026-11-10T23:01:00+00:00",
        "next_run_at": "2026-11-10T23:01:00+00:00",
        "message": "Check CI on PR #12.",
        "cancel_with": "sys_scheduled_task_delete",
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("_frozen_now")
async def test_reminder_title_names_the_task_and_heads_the_prompt() -> None:
    client = _ReminderClient()
    out = await execute_tool(
        tool_name="sys_reminder_set",
        arguments=json.dumps(
            {
                "message": "Check whether CI passed and report back.",
                "title": "  Check   CI\non PR #12 ",
                "delay_seconds": 2700,
            }
        ),
        server_client=client,
        conversation_id="conv_1",
    )
    _, _, body = client.calls[-1]
    # The title is single line, whitespace-collapsed, and names the task; the
    # prompt header carries it so the web can label the fired turn.
    assert body["name"] == "Reminder: Check CI on PR #12"
    assert body["prompt"] == (
        "[Reminder: Check CI on PR #12 — set for 2026-11-10 23:01 UTC]\n"
        "Check whether CI passed and report back."
    )
    assert json.loads(out)["title"] == "Check CI on PR #12"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_frozen_now")
@pytest.mark.parametrize(
    "info",
    [
        _Resp(body={"scheduled_task_session_modes": True}),
        _Resp(body={"scheduled_task_session_modes": True, "scheduled_task_one_time": False}),
        _Resp(status_code=503, body={"error": "unavailable"}),
    ],
    ids=["field_absent", "disabled", "info_unreadable"],
)
async def test_reminder_is_refused_on_a_server_without_one_time_schedules(info: _Resp) -> None:
    client = _ReminderClient()
    client._info = info
    out = await _execute_scheduled_task_tool(
        "sys_reminder_set",
        json.dumps({"message": "ping", "delay_seconds": 1800}),
        server_client=client,
        conversation_id="conv_1",
    )
    assert "does not support one-time reminders" in json.loads(out)["error"]
    assert [verb for verb, _url, _body in client.calls] == ["GET"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_frozen_now")
@pytest.mark.parametrize(
    "args,conversation_id,error",
    [
        ({"message": "ping", "delay_seconds": 1800}, None, "requires a session"),
        ({"message": "  ", "delay_seconds": 1800}, "conv_1", "non-empty string"),
        # One timing error is enough here; the resolver's own tests cover the rest.
        ({"message": "ping"}, "conv_1", "exactly one"),
    ],
)
async def test_reminder_argument_errors_make_no_server_calls(
    args: dict[str, object], conversation_id: str | None, error: str
) -> None:
    client = _ReminderClient()
    out = await _execute_scheduled_task_tool(
        "sys_reminder_set",
        json.dumps(args),
        server_client=client,
        conversation_id=conversation_id,
    )
    assert error in json.loads(out)["error"]
    assert client.calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_frozen_now")
@pytest.mark.parametrize(
    "session,error",
    [
        (_Resp(status_code=404, body={"error": "not found"}), "could not read this session"),
        (_Resp(body={"id": "conv_1"}), "this session has no agent to remind"),
        # A side chat's runner is its source's, which a reminder can't wake.
        (
            _Resp(body={"id": "conv_1", "agent_id": "ag_1", "side_chat_parent_id": "conv_0"}),
            "can't be set from a side chat",
        ),
    ],
    ids=["unreadable", "no_agent", "side_chat"],
)
async def test_reminder_needs_a_readable_session_with_an_agent(session: _Resp, error: str) -> None:
    client = _ReminderClient(session=session)
    out = json.loads(
        await _execute_scheduled_task_tool(
            "sys_reminder_set",
            json.dumps({"message": "ping", "delay_seconds": 1800}),
            server_client=client,
            conversation_id="conv_1",
        )
    )
    assert error in out["error"]
    assert not [call for call in client.calls if call[0] == "POST"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_frozen_now")
async def test_reminder_passes_the_servers_refusal_to_the_agent() -> None:
    refusal = {
        "error": {
            "code": "invalid_input",
            "message": "cannot continue this session: the session is a sub-agent's session",
        }
    }
    client = _ReminderClient(_Resp(status_code=400, body=refusal))
    out = json.loads(
        await _execute_scheduled_task_tool(
            "sys_reminder_set",
            json.dumps({"message": "ping", "delay_seconds": 1800}),
            server_client=client,
            conversation_id="conv_1",
        )
    )
    assert out["error"] == "server returned 400"
    assert "sub-agent's session" in out["details"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_frozen_now")
@pytest.mark.parametrize("next_run_at", ["2027-11-10T23:01:00+00:00", None, "not a time"])
async def test_reminder_scheduled_for_another_time_is_deleted(next_run_at: str | None) -> None:
    """A server that saved the reminder for another minute doesn't get to keep it."""
    client = _ReminderClient(_Resp(body={"id": _TASK_ID, "next_run_at": next_run_at}))
    out = json.loads(
        await _execute_scheduled_task_tool(
            "sys_reminder_set",
            json.dumps({"message": "ping", "delay_seconds": 2700}),
            server_client=client,
            conversation_id="conv_1",
        )
    )
    assert "it was deleted" in out["error"]
    assert "status" not in out
    assert client.calls[-1] == ("DELETE", f"/v1/scheduled-tasks/{_TASK_ID}", None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_frozen_now")
@pytest.mark.parametrize("delete_fails_with", ["status", "transport"])
async def test_reminder_reports_a_wrong_schedule_it_could_not_delete(
    delete_fails_with: str,
) -> None:
    client = _ReminderClient(
        _Resp(body={"id": _TASK_ID, "next_run_at": "2027-11-10T23:01:00+00:00"})
    )
    if delete_fails_with == "status":
        client.delete_response = _Resp(status_code=503, body={"error": "unavailable"})
    else:

        async def unreachable(url: str, *, timeout: object = None) -> _Resp:
            client.calls.append(("DELETE", url, None))
            raise httpx.ConnectError("server unreachable")

        client.delete = unreachable  # type: ignore[method-assign]
    out = json.loads(
        await _execute_scheduled_task_tool(
            "sys_reminder_set",
            json.dumps({"message": "ping", "delay_seconds": 2700}),
            server_client=client,
            conversation_id="conv_1",
        )
    )
    assert "deleting it failed" in out["error"]
    assert "was deleted" not in out["error"]
    assert out["scheduled_task_id"] == _TASK_ID
    assert client.calls[-1] == ("DELETE", f"/v1/scheduled-tasks/{_TASK_ID}", None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_frozen_now")
@pytest.mark.parametrize("task_id", [None, "../scheduled-tasks", ""])
async def test_a_wrong_schedule_without_a_usable_id_is_reported_not_deleted(
    task_id: str | None,
) -> None:
    body: dict[str, object] = {"next_run_at": "2027-11-10T23:01:00+00:00"}
    if task_id is not None:
        body["id"] = task_id
    client = _ReminderClient(_Resp(body=body))
    out = json.loads(
        await _execute_scheduled_task_tool(
            "sys_reminder_set",
            json.dumps({"message": "ping", "delay_seconds": 2700}),
            server_client=client,
            conversation_id="conv_1",
        )
    )
    assert "returned no task id to delete" in out["error"]
    assert not [call for call in client.calls if call[0] == "DELETE"]


class _UnreadableResp(_Resp):
    def json(self) -> object:
        raise json.JSONDecodeError("Expecting value", "<truncated>", 0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_frozen_now")
@pytest.mark.parametrize("fault", ["response_lost", "reply_unreadable", "502", "504"])
async def test_an_uncertain_create_says_the_reminder_may_exist(fault: str) -> None:
    """A create that may have been saved must not invite a duplicate on retry."""
    if fault == "reply_unreadable":
        client = _ReminderClient(_UnreadableResp(status_code=200))
    elif fault.isdigit():
        # A gateway can time out or fail after the server committed the task.
        client = _ReminderClient(_Resp(status_code=int(fault), body={"detail": "upstream"}))
    else:
        client = _ReminderClient()

        async def lost(url: str, **kwargs: object) -> _Resp:
            client.calls.append(("POST", url, kwargs.get("json")))  # type: ignore[arg-type]
            raise httpx.ReadTimeout("response lost")

        client.post = lost  # type: ignore[method-assign]
    out = json.loads(
        await _execute_scheduled_task_tool(
            "sys_reminder_set",
            json.dumps({"message": "ping", "delay_seconds": 1800}),
            server_client=client,
            conversation_id="conv_1",
        )
    )
    assert "may still have been created" in out["error"]
    assert "sys_scheduled_task_list" in out["error"]
    if fault.isdigit():
        assert f"returned {fault}" in out["error"]
        assert "upstream" in out["details"]
    # No usable task id came back, so nothing is deleted.
    assert not [call for call in client.calls if call[0] == "DELETE"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_frozen_now")
async def test_a_failed_lookup_before_creating_makes_no_such_warning() -> None:
    client = _ReminderClient()

    async def unreachable(url: str, **kwargs: object) -> _Resp:
        raise httpx.ConnectError("server unreachable")

    client.get = unreachable  # type: ignore[method-assign]
    out = json.loads(
        await _execute_scheduled_task_tool(
            "sys_reminder_set",
            json.dumps({"message": "ping", "delay_seconds": 1800}),
            server_client=client,
            conversation_id="conv_1",
        )
    )
    assert out["error"].startswith("sys_reminder_set failed:")
    assert "may still have been created" not in out["error"]


@pytest.mark.parametrize(
    "trigger",
    [{"provider": "omnigent", "events": ["turn.failed"]}, None],
    ids=["replace-trigger", "back-to-schedule"],
)
async def test_update_forwards_trigger_config_and_its_removal(
    trigger: dict[str, object] | None,
) -> None:
    from omnigent.tools.builtins.scheduled_tasks import SysScheduledTaskUpdateTool

    task_id = "0123456789abcdef0123456789abcdef"
    arguments = {**_REVIEW_FIELDS, "scheduled_task_id": task_id, "trigger_config": trigger}
    if trigger is None:
        arguments["rrule"] = "FREQ=DAILY"
    jsonschema.validate(
        arguments, SysScheduledTaskUpdateTool().get_schema()["function"]["parameters"]
    )
    client = _RecordingClient(
        _Resp(body={"id": task_id, "trigger_config": trigger}),
        info=_Resp(body={"scheduled_task_session_triggers": True}),
    )
    out = json.loads(
        await _execute_scheduled_task_tool(
            "sys_scheduled_task_update", json.dumps(arguments), server_client=client
        )
    )
    assert out["trigger_config"] == trigger
    verb, url, body = client.calls[-1]
    assert (verb, url) == ("PATCH", f"/v1/scheduled-tasks/{task_id}")
    assert "trigger_config" in body and body["trigger_config"] == trigger
    # A server without event triggers refuses it before anything is sent.
    older = _RecordingClient(info=_Resp(body={"scheduled_task_session_triggers": False}))
    err = json.loads(
        await _execute_scheduled_task_tool(
            "sys_scheduled_task_update", json.dumps(arguments), server_client=older
        )
    )
    assert "trigger_config" in err["error"]
    assert not [call for call in older.calls if call[0] == "PATCH"]

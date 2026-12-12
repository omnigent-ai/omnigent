"""Session tool results link each session to its web page."""

import json
from unittest.mock import Mock

import httpx
import pytest

from omnigent.runner.tool_dispatch import _session_web_link, execute_tool

_SERVER_URL = "https://omnigent.example.com"


def _server(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/v1/info":
        return httpx.Response(200, json={"sibling_sessions": True})
    if request.method == "POST":
        return httpx.Response(201, json={"id": "conv_new", "agent_id": "worker"})
    if path == "/v1/sessions":
        row = {"id": "conv_found", "agent_name": "claude", "title": "Pricing review"}
        return httpx.Response(200, json={"data": [row], "has_more": False})
    if path == "/v1/sessions/conv_caller/child_sessions":
        child = {"id": "conv_child", "title": "researcher:auth", "tool": "researcher"}
        return httpx.Response(200, json={"data": [{**child, "session_name": "auth"}]})
    if path == "/v1/sessions/conv_caller":
        return httpx.Response(200, json={"id": "conv_caller", "parent_session_id": None})
    if path == "/v1/sessions/conv_found":
        return httpx.Response(200, json={"id": "conv_found", "pending_elicitations": []})
    return httpx.Response(404)


async def _call(client: httpx.AsyncClient, tool_name: str, arguments: dict[str, object]):
    return json.loads(
        await execute_tool(
            tool_name=tool_name,
            arguments=json.dumps(arguments),
            server_client=client,
            conversation_id="conv_caller",
        )
    )


@pytest.mark.asyncio
async def test_session_tools_link_each_session_to_its_web_page(monkeypatch):
    from omnigent.runner import subagent_work

    monkeypatch.setattr(subagent_work, "register_child_session", Mock())
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_server), base_url=_SERVER_URL
    ) as client:
        listed = await _call(client, "sys_session_list", {"query": "pricing"})
        info = await _call(client, "sys_session_get_info", {"session_id": "conv_found"})
        created = await _call(client, "sys_session_create", {"agent_id": "worker"})
        created_elsewhere = await _call(
            client, "sys_session_create", {"agent_id": "worker", "placement": "same_host"}
        )

    assert {
        "listed": listed["sessions"][0]["url"],
        "sub_agent": listed["sub_agents"][0]["url"],
        "info": info["url"],
        "created": created["url"],
        "created_elsewhere": created_elsewhere["url"],
    } == {
        "listed": f"{_SERVER_URL}/c/conv_found",
        "sub_agent": f"{_SERVER_URL}/c/conv_child",
        "info": f"{_SERVER_URL}/c/conv_found",
        "created": f"{_SERVER_URL}/c/conv_new",
        "created_elsewhere": f"{_SERVER_URL}/c/conv_new",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_url", "session_id"),
    [
        # A guessed host would send the user to a page that does not exist.
        ("", "conv_found"),
        (_SERVER_URL, None),
    ],
)
async def test_session_link_is_omitted_without_a_server_url_or_session_id(server_url, session_id):
    async with httpx.AsyncClient(base_url=server_url) as client:
        assert _session_web_link(client, session_id) == {}

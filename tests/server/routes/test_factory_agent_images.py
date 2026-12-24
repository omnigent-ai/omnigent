"""Workspace images and files reach tickets through the real Factory attachment routes."""

from __future__ import annotations

import base64
import json
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from omnigent.factory import files
from omnigent.factory.tools import FactoryTools
from omnigent.mcp_selection import FACTORY_MCP_SELECTION, selected_mcp_spec
from omnigent.planes.routes import iter_effective_routes, retain_routes, route_identity
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.tool_dispatch import _execute_file_tool, build_native_relay_tool_schemas
from omnigent.runtime.mcp_tool_result import mcp_response_from_tool_result
from omnigent.server.auth import LEVEL_READ
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
from omnigent.spec.types import AgentSpec
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.routes.test_factory_file_routes import board  # noqa: F401
from tests.server.routes.test_factory_routes import AS_ALICE, AS_BOB, _from_agent, _share
from tests.server.test_project_access_provider import ALICE, BOB

pytestmark = pytest.mark.asyncio


def _image(image_format: str = "PNG") -> bytes:
    content = BytesIO()
    image = Image.effect_noise((400, 400), 100).convert("RGB")
    if image_format == "MPO":
        image.save(content, format="MPO", save_all=True, append_images=[image.copy()])
    else:
        image.save(content, format=image_format)
    return content.getvalue()


def _spec() -> AgentSpec:
    return selected_mcp_spec(AgentSpec(spec_version=1), {FACTORY_MCP_SELECTION: "1"})


async def _ticket(client: httpx.AsyncClient, project_id: str) -> str:
    response = await client.post(
        f"/v1/projects/{project_id}/tickets", json={"title": "Capture"}, headers=AS_ALICE
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def _send(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    workspace: Path,
    project_id: str,
    ticket_id: str,
    path: str = "capture.txt",
    attachment_route: str = "attachments/images/v1",
    **arguments: Any,
) -> str:
    requests: list[httpx.Request] = []

    async def record(request: httpx.Request) -> None:
        requests.append(request)

    async with httpx.AsyncClient(
        transport=client._transport,
        base_url="http://test",
        headers=headers,
        event_hooks={"request": [record]},
    ) as runner_client:
        result = await _execute_file_tool(
            "sys_files_upload",
            {"path": path, "factory_project_id": project_id, "factory_ticket_id": ticket_id}
            | arguments,
            runner_client,
            conversation_id=headers[ORCHESTRATION_SOURCE_HEADER],
            agent_spec=_spec(),
            session_workspace=workspace,
        )
    assert len(requests) <= 1
    assert all(
        request.method == "POST"
        and request.url.path == f"/v1/projects/{project_id}/tickets/{ticket_id}/{attachment_route}"
        for request in requests
    )
    return result


@pytest.mark.parametrize(
    ("image_format", "content_type"),
    [
        ("PNG", "image/png"),
        ("JPEG", "image/jpeg"),
        ("MPO", "image/jpeg"),
        ("GIF", "image/gif"),
        ("WEBP", "image/webp"),
    ],
)
async def test_workspace_image_is_a_ticket_output_with_detected_type(
    board: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    image_format: str,
    content_type: str,
) -> None:
    client, app, project_id = board
    ticket_id = await _ticket(client, project_id)
    headers = _from_agent(db_uri, ALICE)
    content = _image(image_format)
    (tmp_path / "capture.txt").write_bytes(content)
    result = json.loads(await _send(client, headers, tmp_path, project_id, ticket_id))
    assert result["url"].startswith(f"/v1/projects/{project_id}/files/"), result
    assert result["markdown"] == f"![capture.txt]({result['url']})"
    stored = app.state.factory.file_store.get(result["file_id"])
    assert stored.content_type == content_type
    assert app.state.factory.artifact_store.get(stored.blob_key or stored.id) == content
    conversations = SqlAlchemyConversationStore(db_uri)
    session_id = headers[ORCHESTRATION_SOURCE_HEADER]
    assert conversations.set_conversation_project(session_id, project_id)
    source = conversations.get_conversation(session_id)
    assert source is not None
    viewed = await FactoryTools(app.state.factory).call(
        source, "file_view", {"file_id": result["file_id"]}, {"run_as": ALICE}
    )
    assert not viewed["isError"], viewed
    native = mcp_response_from_tool_result(json.loads(viewed["result"]["output"]))
    blocks = native["content"]
    assert isinstance(blocks, list)
    metadata, image = blocks
    assert "capture.txt" in metadata["text"]
    assert image == {
        "type": "image",
        "mimeType": content_type,
        "data": base64.b64encode(content).decode("ascii"),
    }
    attachments = await client.get(
        f"/v1/projects/{project_id}/tickets/{ticket_id}/attachments", headers=AS_ALICE
    )
    [entry] = attachments.json()["data"]
    assert entry["file"]["kind"] == "artifact"
    assert entry["session_id"] == headers[ORCHESTRATION_SOURCE_HEADER]
    assert entry["output"]["file_id"] == result["file_id"]
    _share(db_uri, project_id, LEVEL_READ)
    assert (await client.get(result["url"], headers=AS_BOB)).content == content
    for destination, body in (
        (f"/v1/projects/{project_id}/tickets/{ticket_id}", {"description": result["markdown"]}),
        (f"/v1/projects/{project_id}/tickets/{ticket_id}/comments", {"text": result["markdown"]}),
    ):
        response = await client.request(
            "PATCH" if "description" in body else "POST",
            destination,
            json=body,
            headers=AS_ALICE,
        )
        assert response.status_code in (200, 201), response.text


@pytest.mark.parametrize(
    ("filename", "content", "content_type"),
    [("report.txt", b"Results", "text/plain"), ("report.pdf", b"%PDF-1.4\n", "application/pdf")],
)
async def test_workspace_file_is_a_ticket_output_with_link_markdown(
    board: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    filename: str,
    content: bytes,
    content_type: str,
) -> None:
    client, app, project_id = board
    ticket_id = await _ticket(client, project_id)
    headers = _from_agent(db_uri, ALICE)
    (tmp_path / filename).write_bytes(content)
    result = json.loads(
        await _send(
            client,
            headers,
            tmp_path,
            project_id,
            ticket_id,
            filename,
            attachment_route="attachments",
        )
    )
    assert result["markdown"] == f"[{filename}]({result['url']})"
    stored = app.state.factory.file_store.get(result["file_id"])
    assert stored.content_type == content_type
    assert (await client.get(result["url"], headers=AS_ALICE)).content == content
    attachments = await client.get(
        f"/v1/projects/{project_id}/tickets/{ticket_id}/attachments", headers=AS_ALICE
    )
    [entry] = attachments.json()["data"]
    assert entry["file"]["kind"] == "artifact"
    assert entry["session_id"] == headers[ORCHESTRATION_SOURCE_HEADER]
    assert entry["output"]["file_id"] == result["file_id"]


@pytest.mark.parametrize("content", [b"PK\x03\x04archive", b"<svg/>", b"\x89PNG\r\n\x1a\ninvalid"])
async def test_image_only_route_refuses_other_content(
    board: Any,  # noqa: F811
    content: bytes,
) -> None:
    client, app, project_id = board
    ticket_id = await _ticket(client, project_id)
    response = await client.post(
        f"/v1/projects/{project_id}/tickets/{ticket_id}/attachments/images/v1",
        files={"file": ("capture.png", content, "image/png")},
        headers=AS_ALICE,
    )
    assert response.status_code == 400, response.text
    assert "PNG, JPEG, GIF or WebP" in response.text
    attachments = await client.get(
        f"/v1/projects/{project_id}/tickets/{ticket_id}/attachments", headers=AS_ALICE
    )
    assert attachments.json()["data"] == []
    assert app.state.factory.file_store.list(session_id=files.files_scope(project_id)).data == []


@pytest.mark.parametrize(
    "failure", ["reader", "cap", "unrelated", "off", "escape", "symlink", "pair", "large"]
)
async def test_ticket_destination_errors_never_fall_back_to_session_upload(
    board: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    failure: str,
) -> None:
    client, app, project_id = board
    ticket_id = await _ticket(client, project_id)
    headers = _from_agent(db_uri, ALICE)
    (tmp_path / "capture.txt").write_bytes(_image())
    saved = json.loads(await _send(client, headers, tmp_path, project_id, ticket_id))
    assert "url" in saved, saved
    arguments: dict[str, Any] = {}
    path = "capture.txt"
    if failure == "reader":
        _share(db_uri, project_id, LEVEL_READ)
        headers = _from_agent(db_uri, BOB)
    elif failure == "cap":
        SqlAlchemyConversationStore(db_uri).set_labels(
            headers[ORCHESTRATION_SOURCE_HEADER], {_TURN_LEVEL_CAP_LABEL: str(LEVEL_READ)}
        )
    elif failure == "unrelated":
        headers = _from_agent(db_uri, BOB)
        assert (await client.get(saved["url"], headers=AS_BOB)).status_code == 404
    elif failure == "off":
        response = await client.put(
            f"/v1/projects/{project_id}/factory", json={"enabled": False}, headers=AS_ALICE
        )
        assert response.status_code == 200, response.text
    elif failure in {"escape", "symlink"}:
        outside = tmp_path / "outside.png"
        outside.write_bytes(_image())
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "capture.txt").symlink_to(outside)
        tmp_path = workspace
        path = "../outside.png" if failure == "escape" else "capture.txt"
    elif failure == "pair":
        arguments["factory_ticket_id"] = None
    elif failure == "large":
        with (tmp_path / path).open("wb") as content:
            content.truncate(50 * 1024 * 1024 + 1)
    refused = await _send(client, headers, tmp_path, project_id, ticket_id, path, **arguments)
    assert refused.startswith("Error:"), refused
    if failure == "large":
        assert "50 MB" in refused
        with (tmp_path / path).open("rb") as content:
            response = await client.post(
                f"/v1/projects/{project_id}/tickets/{ticket_id}/attachments/images/v1",
                files={"file": ("capture.png", content, "image/png")},
                headers=AS_ALICE,
            )
        assert response.status_code == 413 and "50 MB" in response.text
    if failure == "pair":
        assert "together" in refused
    source_id = headers[ORCHESTRATION_SOURCE_HEADER]
    assert app.state.factory.file_store.list(session_id=source_id).data == []


async def test_factory_selection_exposes_only_the_extended_uploader() -> None:
    from dataclasses import replace

    from omnigent.spec.types import ToolGroupsConfig

    factory_tools = {tool["name"]: tool for tool in build_native_relay_tool_schemas(_spec())}
    upload = factory_tools["sys_files_upload"]
    assert {"factory_project_id", "factory_ticket_id"} <= upload["parameters"]["properties"].keys()
    assert "ticket_create" in upload["description"] and "ticket_comment" in upload["description"]
    assert "sys_files_list" not in factory_tools and "sys_files_download" not in factory_tools
    assert "sys_files_upload" not in {
        tool["name"] for tool in build_native_relay_tool_schemas(AgentSpec(spec_version=1))
    }
    ordinary = replace(AgentSpec(spec_version=1), tool_groups=ToolGroupsConfig(files=True))
    schemas = {tool["name"]: tool for tool in build_native_relay_tool_schemas(ordinary)}
    assert "factory_project_id" not in schemas["sys_files_upload"]["parameters"]["properties"]


async def test_factory_upload_has_a_distinct_runner_execution_name(
    board: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    from omnigent.runner.tool_dispatch import execute_tool, should_dispatch_locally
    from omnigent.tools.builtins.upload_file import upload_execution_name

    client, _app, project_id = board
    ticket_id = await _ticket(client, project_id)
    headers = _from_agent(db_uri, ALICE)
    arguments = {
        "path": "capture.png",
        "factory_project_id": project_id,
        "factory_ticket_id": ticket_id,
    }
    name = upload_execution_name("sys_files_upload", arguments)
    assert name != "sys_files_upload" and should_dispatch_locally(name)
    assert upload_execution_name("sys_files_upload", {"path": "capture.png"}) == "sys_files_upload"
    (tmp_path / "capture.png").write_bytes(_image())
    async with httpx.AsyncClient(
        transport=client._transport, base_url="http://test", headers=headers
    ) as runner_client:
        result = await execute_tool(
            tool_name=name,
            arguments=json.dumps(arguments),
            server_client=runner_client,
            agent_spec=_spec(),
            conversation_id=headers[ORCHESTRATION_SOURCE_HEADER],
            session_workspace=tmp_path,
        )
    assert "url" in json.loads(result), result


async def test_factory_selection_does_not_grant_session_uploads(
    board: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from omnigent.runner.tool_dispatch import execute_tool
    from omnigent.spec.types import ToolGroupsConfig
    from omnigent.tools.base import ToolContext
    from omnigent.tools.manager import ToolManager

    client, app, project_id = board
    ticket_id = await _ticket(client, project_id)
    headers = _from_agent(db_uri, ALICE)
    source_id = headers[ORCHESTRATION_SOURCE_HEADER]
    (tmp_path / "capture.png").write_bytes(_image())
    async with httpx.AsyncClient(
        transport=client._transport, base_url="http://test", headers=headers
    ) as runner_client:
        for files_enabled in (False, True):
            spec = replace(_spec(), tool_groups=ToolGroupsConfig(files=files_enabled))
            manager = ToolManager(spec, os_env_schema_only=True)
            tool = manager.get_tool("sys_files_upload")
            assert tool is not None
            if not files_enabled:
                assert (
                    "factory_ticket_id" in tool.get_schema()["function"]["parameters"]["required"]
                )
                assert "Factory destination" in tool.invoke(
                    '{"path": "capture.png"}',
                    ToolContext(task_id="task_example", agent_id="agent_example"),
                )
            manager.shutdown()
            result = await execute_tool(
                tool_name="sys_files_upload",
                arguments=json.dumps({"path": "capture.png"}),
                server_client=runner_client,
                agent_spec=spec,
                conversation_id=source_id,
                session_workspace=tmp_path,
            )
            if files_enabled:
                assert "file_id" in json.loads(result), result
            else:
                assert result.startswith("Error:") and "Factory destination" in result, result
            assert len(app.state.factory.file_store.list(session_id=source_id).data) == int(
                files_enabled
            )
            attached = await execute_tool(
                tool_name="sys_files_upload",
                arguments=json.dumps(
                    {
                        "path": "capture.png",
                        "factory_project_id": project_id,
                        "factory_ticket_id": ticket_id,
                    }
                ),
                server_client=runner_client,
                agent_spec=spec,
                conversation_id=source_id,
                session_workspace=tmp_path,
            )
            assert "url" in json.loads(attached), attached


async def test_image_route_refusal_returns_its_error_without_falling_back(
    board: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, app, project_id = board
    ticket_id = await _ticket(client, project_id)
    headers = _from_agent(db_uri, ALICE)
    # PNG magic bytes send it to the image route, which refuses the broken body.
    (tmp_path / "capture.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"not an image")
    posts: list[str] = []

    async def record(request: httpx.Request) -> None:
        posts.append(request.url.path)

    async with httpx.AsyncClient(
        transport=client._transport,
        base_url="http://test",
        headers=headers,
        event_hooks={"request": [record]},
    ) as runner_client:
        refused = await _execute_file_tool(
            "sys_files_upload",
            {
                "path": "capture.png",
                "factory_project_id": project_id,
                "factory_ticket_id": ticket_id,
            },
            runner_client,
            conversation_id=headers[ORCHESTRATION_SOURCE_HEADER],
            agent_spec=_spec(),
            session_workspace=tmp_path,
        )
    assert refused.startswith("Error:"), refused
    assert posts == [f"/v1/projects/{project_id}/tickets/{ticket_id}/attachments/images/v1"]
    assert app.state.factory.file_store.list(session_id=files.files_scope(project_id)).data == []


async def test_older_server_refuses_image_upload_without_saving(
    board: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, app, project_id = board
    ticket_id = await _ticket(client, project_id)
    headers = _from_agent(db_uri, ALICE)
    # Simulate an older server without the upload endpoint. The route lives in
    # an included router (one marker per router on fastapi 0.162), so prune via
    # retain_routes rather than a top-level list filter — with an identity
    # predicate, since retain_routes judges routes by object identity.
    dropped = {
        route_identity(route)
        for route in iter_effective_routes(app.router.routes)
        if route.path == "/v1/projects/{project_id}/tickets/{ticket_id}/attachments/images/v1"
    }
    retain_routes(app.router.routes, lambda route: route_identity(route) not in dropped)
    (tmp_path / "capture.txt").write_bytes(_image())
    result = await _send(client, headers, tmp_path, project_id, ticket_id)
    assert result.startswith("Error:") and "does not support agent image uploads" in result, result
    assert app.state.factory.file_store.list(session_id=files.files_scope(project_id)).data == []
    assert (
        app.state.factory.file_store.list(session_id=headers[ORCHESTRATION_SOURCE_HEADER]).data
        == []
    )

"""Core Omnigent without the optional ``omnigent-a2ui`` package.

The package stays installed in the test environment; these tests hide it the
way a default install lacks it, by making ``find_spec`` miss it.
"""

from __future__ import annotations

import importlib.util
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from mcp.types import CallToolResult, ImageContent, TextContent

from omnigent import a2ui_integration
from omnigent.entities.conversation import ConversationItem, parse_item_data
from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas, should_dispatch_locally
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.schemas import SessionItem
from omnigent.spec.parser import parse_tool_groups
from omnigent.spec.skill_sources import framework_skills
from omnigent.spec.types import AgentSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.tools import ToolManager
from omnigent.tools.mcp import _format_call_result
from tests._helpers.runner_mcp_routes import SESSION as RUNNER_SESSION
from tests._helpers.runner_mcp_routes import ConnectionBackedMcpManager, Harness
from tests._image_fixtures import _TINY_PNG_BASE64

pytestmark = pytest.mark.asyncio

SESSION = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
CATALOG = "urn:omnigent:a2ui:catalog:basic-subset:v1"


def _hide_package(monkeypatch: pytest.MonkeyPatch) -> None:
    real_find_spec = importlib.util.find_spec

    def find_spec(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "omnigent_a2ui" or name.startswith("omnigent_a2ui."):
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", find_spec)
    a2ui_integration.available.cache_clear()


@pytest.fixture()
def without_a2ui(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The process as a default install sees it, with no ``omnigent_a2ui``."""
    _hide_package(monkeypatch)
    yield
    a2ui_integration.available.cache_clear()


@pytest_asyncio.fixture()
async def server(
    without_a2ui: None, db_uri: str, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    """The real app with the ``a2ui`` feature on but the package missing."""
    del without_a2ui
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversations,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        feature_flags=resolve_feature_flags({FEATURES_ENV_VAR: "a2ui"}),
    )
    assert app.state.a2ui_service is None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def test_the_app_builds_without_a2ui_routes_or_the_advertised_feature(
    server: httpx.AsyncClient,
) -> None:
    render = await server.post(f"/v1/sessions/{SESSION}/a2ui/render", json={})
    history = await server.get(f"/v1/sessions/{SESSION}/a2ui/surfaces/{'a' * 32}/mutations")
    info = await server.get("/v1/info")

    assert (render.status_code, history.status_code) == (404, 404)
    assert info.json()["features"]["a2ui"] is False


async def test_no_tool_list_carries_the_a2ui_tools(without_a2ui: None) -> None:
    spec = AgentSpec(spec_version=1, tool_groups=parse_tool_groups({"a2ui": True}, spawn=False))
    names = {"sys_a2ui_render", "sys_a2ui_delete"}

    registered = {schema["function"]["name"] for schema in ToolManager(spec).get_tool_schemas()}
    relayed = {schema["name"] for schema in build_native_relay_tool_schemas(spec)}

    assert not names & registered and not names & relayed
    assert not any(should_dispatch_locally(name) for name in names)
    assert "a2ui" not in {skill.name for skill in framework_skills(spec)}


async def test_the_snapshot_has_no_open_surfaces(server: httpx.AsyncClient) -> None:
    snapshot = await server.get(f"/v1/sessions/{SESSION}")

    assert snapshot.json().get("open_surfaces", []) == []


async def _execute(result: CallToolResult, *, a2ui_flag: bool) -> Any:
    runner = Harness(mcp_manager=ConnectionBackedMcpManager(result, "weather"))
    runner.spec_cache[RUNNER_SESSION] = AgentSpec(spec_version=1)
    body: dict[str, Any] = {
        "method": "tools/call",
        "params": {"name": "weather__forecast", "arguments": {}},
    }
    if a2ui_flag:
        body["_omnigent_a2ui"] = True
    status, payload = await runner.execute(body)
    assert status == 200
    return payload


@pytest.mark.parametrize(
    "block",
    [
        TextContent(type="text", text="plain result"),
        ImageContent(type="image", data=_TINY_PNG_BASE64, mimeType="image/png"),
    ],
    ids=["text", "image"],
)
async def test_mcp_tool_output_is_unchanged_without_the_package(
    monkeypatch: pytest.MonkeyPatch, block: TextContent | ImageContent
) -> None:
    result = CallToolResult(content=[block])
    opened: list[bool] = []
    real_collector = a2ui_integration.integration().mcp_collector  # type: ignore[union-attr]

    def recording_collector(*args: Any) -> Any:
        opened.append(True)
        return real_collector(*args)

    monkeypatch.setattr("omnigent_a2ui.integration.mcp_collector", recording_collector)
    baseline = await _execute(result, a2ui_flag=False)
    installed_and_asked = await _execute(result, a2ui_flag=True)

    _hide_package(monkeypatch)
    try:
        hidden_and_asked = await _execute(result, a2ui_flag=True)
    finally:
        a2ui_integration.available.cache_clear()

    assert baseline == {"result": {"output": _format_call_result(result)}}
    assert hidden_and_asked == installed_and_asked == baseline
    assert opened == [True]


async def test_persisted_mutation_items_still_parse_and_serialize(without_a2ui: None) -> None:
    data = parse_item_data(
        "a2ui_surface_mutation",
        {
            "instance_id": "b" * 32,
            "surface_id": "booking",
            "revision": 1,
            "op_id": "call_1",
            "producer": {"kind": "tool", "name": "agent"},
            "catalog_id": CATALOG,
            "interactive": True,
            "messages": [
                {"version": "1.0", "createSurface": {"surfaceId": "booking", "catalogId": CATALOG}}
            ],
        },
    )
    item = ConversationItem(
        id="c" * 32,
        type="a2ui_surface_mutation",
        status="completed",
        response_id="a2ui_x",
        created_at=1,
        data=data,
    )

    api = item.to_api_dict()

    assert SessionItem.model_validate(api).root.type == "a2ui_surface_mutation"
    assert api["messages"] == data.messages


async def test_only_the_seam_imports_the_package() -> None:
    import ast

    import omnigent

    root = Path(omnigent.__file__).resolve().parent
    seam = root / "a2ui_integration.py"
    importers = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules = [node.module]
            else:
                continue
            if any(
                name == "omnigent_a2ui" or name.startswith("omnigent_a2ui.") for name in modules
            ):
                importers.append(str(path.relative_to(root)))
    assert all(path == seam.name for path in importers), importers

"""Compatibility and pagination contracts for discovery tools."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.runner import tool_dispatch
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.server.auth import LEVEL_OWNER

_ROW_COUNT = 12


def test_local_config_scan_keeps_regular_yaml_metadata(tmp_path: Path) -> None:
    """Discovery skips invalid and non-regular entries while preserving metadata."""
    if not tool_dispatch._BUNDLE_WALK_BENEATH_SUPPORTED:
        pytest.skip("descriptor-relative traversal is unavailable")
    configs = tmp_path / ".omnigent" / "agent-configs"
    configs.mkdir(parents=True)
    config = configs / "helper.yaml"
    config.write_text("name: helper\ndescription: Reference helper\n")
    (configs / "link.yaml").symlink_to(config)
    (configs / "invalid.yaml").write_text("name: [")
    (configs / "directory.yaml").mkdir()
    (configs / "list.yaml").write_text("- item\n")

    assert tool_dispatch._scan_local_agent_configs(configs) == [
        {"name": "helper", "path": str(config), "description": "Reference helper"}
    ]


@pytest.mark.parametrize("component", [".omnigent", "agent-configs"])
def test_local_config_scan_refuses_linked_directory(tmp_path: Path, component: str) -> None:
    """Discovery requires both local config directory components to be directories."""
    if not tool_dispatch._BUNDLE_WALK_BENEATH_SUPPORTED:
        pytest.skip("descriptor-relative traversal is unavailable")
    config_root = tmp_path / ".omnigent"
    config_root.mkdir()
    target = tmp_path / "configs"
    target.mkdir()
    target_configs = target / "agent-configs" if component == ".omnigent" else target
    target_configs.mkdir(exist_ok=True)
    (target_configs / "helper.yaml").write_text("name: helper\n")
    link = tmp_path / component if component == ".omnigent" else config_root / component
    if component == ".omnigent":
        config_root.rmdir()
    link.symlink_to(target, target_is_directory=True)

    assert tool_dispatch._scan_local_agent_configs(config_root / "agent-configs") == []


def test_local_config_scan_unsupported_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unsupported platform reports no local configs."""
    monkeypatch.setattr(tool_dispatch, "_BUNDLE_WALK_BENEATH_SUPPORTED", False)
    assert tool_dispatch._scan_local_agent_configs(tmp_path) == []


def _agent_rows(*, large: bool) -> list[dict[str, object]]:
    return [
        {
            "id": f"ag_{index:02d}",
            "name": f"agent-{index:02d}",
            "description": "x" * 10_000 if large else f"Agent {index}",
            "harness": "claude-sdk",
        }
        for index in range(_ROW_COUNT)
    ]


def _session_rows(*, large: bool) -> list[dict[str, object]]:
    return [
        {
            "id": f"conv_{index:02d}",
            "agent_id": f"ag_{index:02d}",
            "agent_name": "researcher",
            "title": f"{'x' * 10_000}{index:02d}" if large else f"Session {index}",
            "status": "idle",
            "runner_id": None,
            "parent_session_id": None,
        }
        for index in range(_ROW_COUNT)
    ]


def _server_page(
    request: httpx.Request,
    rows: list[dict[str, object]],
) -> httpx.Response:
    """Return a cursor page from *rows*, honoring the server's ``after`` contract."""
    after = request.url.params.get("after")
    if after is not None:
        start = next(index + 1 for index, row in enumerate(rows) if row["id"] == after)
        rows = rows[start:]
    limit = int(request.url.params["limit"])
    page = rows[:limit]
    return httpx.Response(
        200,
        json={
            "data": page,
            "has_more": len(rows) > len(page),
            "last_id": page[-1]["id"] if page else None,
        },
    )


async def _agent_list_with_empty_server(
    tmp_path: Path, arguments: dict[str, object] | None = None
) -> str:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in {"/v1/agents", "/v1/sessions"}:
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(404)
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        return await execute_tool(
            tool_name="sys_agent_list",
            arguments=json.dumps(arguments or {}),
            server_client=client,
            conversation_id="conv_caller",
            runner_workspace=tmp_path,
        )


async def _session_list_with_rows(
    *, sessions: list[dict[str, object]], children: list[dict[str, object]]
) -> str:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(200, json={"data": children})
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(200, json={"id": "conv_caller", "parent_session_id": None})
        if request.url.path == "/v1/sessions":
            return httpx.Response(200, json={"data": sessions})
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        return await execute_tool(
            tool_name="sys_session_list",
            arguments="{}",
            server_client=client,
            conversation_id="conv_caller",
        )


async def _call_agent(
    client: httpx.AsyncClient,
    tmp_path: Path,
    arguments: dict[str, object],
) -> dict[str, object]:
    return json.loads(
        await execute_tool(
            tool_name="sys_agent_list",
            arguments=json.dumps(arguments),
            server_client=client,
            conversation_id="conv_caller",
            runner_workspace=tmp_path,
        )
    )


async def _call_session(
    client: httpx.AsyncClient,
    arguments: dict[str, object],
) -> dict[str, Any]:
    return json.loads(
        await execute_tool(
            tool_name="sys_session_list",
            arguments=json.dumps(arguments),
            server_client=client,
            conversation_id="conv_caller",
        )
    )


def _encode_cursor_payload(payload: object) -> str:
    return (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
    )


@pytest.mark.asyncio
async def test_size_fitter_checks_larger_page_after_smaller_cursor_does_not_fit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A long intermediate cursor must not hide a larger page that fits."""
    monkeypatch.setattr(
        tool_dispatch,
        "_scan_local_agent_configs",
        lambda _path: [
            {
                "name": "large",
                "path": "/workspace/a.yaml",
                "description": "d" * 96_000,
            },
            {"name": "small", "path": "/workspace/z.yaml", "description": "small"},
        ],
    )
    monkeypatch.setattr(
        tool_dispatch,
        "_encode_discovery_cursor",
        lambda *args: (
            "x" * 5_000 if args[-1]["local_configs"] in {1, ("at", "/workspace/a.yaml")} else "x"
        ),
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/agents":
            return _server_page(
                request,
                [
                    {
                        "id": "ag_fixed",
                        "name": "fixed",
                        "description": "f" * 1_000,
                        "harness": "claude-sdk",
                    }
                ],
            )
        if request.url.path == "/v1/sessions":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(404)
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        payload = await _call_agent(client, tmp_path, {"limit": 2})

    assert "error" not in payload
    assert payload["page"]["limit"] == 2
    assert [row["name"] for row in payload["local_configs"]] == ["large", "small"]
    assert len(json.dumps(payload)) <= 100_000


@pytest.mark.asyncio
async def test_failed_first_source_read_remains_retryable(tmp_path: Path) -> None:
    """A source that did not answer is pending, not exhausted."""
    agents_status = 503

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/agents":
            if agents_status != 200:
                return httpx.Response(agents_status)
            return _server_page(request, _agent_rows(large=False))
        if request.url.path == "/v1/sessions":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(404)
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        first = await _call_agent(client, tmp_path, {"limit": 3})
        agents_status = 200
        second = await _call_agent(
            client,
            tmp_path,
            {"limit": 3, "cursor": first["page"]["next_cursor"]},
        )

    assert first["builtins"] == []
    assert first["page"]["has_more"]["builtins"] is True
    assert [row["agent_id"] for row in second["builtins"]] == [
        "ag_00",
        "ag_01",
        "ag_02",
    ]


@pytest.mark.asyncio
async def test_exhausted_source_is_not_refetched_while_other_source_continues(
    tmp_path: Path,
) -> None:
    """An exhausted section stays distinct from an unread failed section."""
    agent_reads = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal agent_reads
        if request.url.path == "/v1/agents":
            agent_reads += 1
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions":
            return _server_page(request, _session_rows(large=False))
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(404)
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        first = await _call_agent(client, tmp_path, {"limit": 3})
        await _call_agent(
            client,
            tmp_path,
            {"limit": 3, "cursor": first["page"]["next_cursor"]},
        )

    assert agent_reads == 1


@pytest.mark.asyncio
async def test_sys_agent_list_preserves_small_default_then_pages(tmp_path: Path) -> None:
    """Only a result above the output budget changes the parameterless response."""
    configs_dir = tmp_path / ".omnigent" / "agent-configs"
    configs_dir.mkdir(parents=True)
    for index in range(_ROW_COUNT):
        (configs_dir / f"local-{index:02d}.yaml").write_text(
            f"name: local-{index:02d}\ndescription: Local agent {index}\n",
            encoding="utf-8",
        )

    state = {"large": False}
    session_queries: list[httpx.QueryParams] = []
    agent_queries: list[httpx.QueryParams] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/agents":
            agent_queries.append(request.url.params)
            return _server_page(request, _agent_rows(large=state["large"]))
        if request.url.path == "/v1/sessions":
            session_queries.append(request.url.params)
            return _server_page(request, _session_rows(large=False))
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(404)
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        complete = json.loads(
            await execute_tool(
                tool_name="sys_agent_list",
                arguments="{}",
                server_client=client,
                conversation_id="conv_caller",
                runner_workspace=tmp_path,
            )
        )
        first_page = json.loads(
            await execute_tool(
                tool_name="sys_agent_list",
                arguments=json.dumps({"limit": 5}),
                server_client=client,
                conversation_id="conv_caller",
                runner_workspace=tmp_path,
            )
        )
        later = json.loads(
            await execute_tool(
                tool_name="sys_agent_list",
                arguments=json.dumps({"limit": 5, "cursor": first_page["page"]["next_cursor"]}),
                server_client=client,
                conversation_id="conv_caller",
                runner_workspace=tmp_path,
            )
        )
        state["large"] = True
        large_raw = await execute_tool(
            tool_name="sys_agent_list",
            arguments="{}",
            server_client=client,
            conversation_id="conv_caller",
            runner_workspace=tmp_path,
        )

    assert len(complete["builtins"]) == _ROW_COUNT
    assert len(complete["session_agents"]) == _ROW_COUNT
    assert len(complete["local_configs"]) == _ROW_COUNT
    assert "page" not in complete
    assert all(query.get("visibility") == "all" for query in session_queries)
    assert all("visibility" not in query for query in agent_queries)
    assert session_queries[2]["after"] == "conv_04"
    assert [row["agent_id"] for row in later["builtins"]] == [
        f"ag_{index:02d}" for index in range(5, 10)
    ]
    assert later["page"]["limit"] == 5
    assert later["page"]["has_more"] == {
        "builtins": True,
        "session_agents": True,
        "local_configs": True,
    }
    assert "next_cursor" in later["page"]

    large = json.loads(large_raw)
    assert len(large_raw) <= 100_000
    assert 0 < len(large["builtins"]) < _ROW_COUNT
    assert large["page"]["limit"] == len(large["builtins"])
    assert large["page"]["has_more"]["builtins"] is True


@pytest.mark.asyncio
async def test_sys_session_list_preserves_small_default_then_pages() -> None:
    """A large global view pages without hiding the caller's direct children."""
    state = {"large": False}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "conv_child",
                            "title": "researcher:catalog",
                            "tool": "researcher",
                            "session_name": "catalog",
                        }
                    ]
                },
            )
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(200, json={"id": "conv_caller", "parent_session_id": None})
        if request.url.path == "/v1/sessions":
            return _server_page(request, _session_rows(large=state["large"]))
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        complete = json.loads(
            await execute_tool(
                tool_name="sys_session_list",
                arguments="{}",
                server_client=client,
                conversation_id="conv_caller",
            )
        )
        first_page = json.loads(
            await execute_tool(
                tool_name="sys_session_list",
                arguments=json.dumps({"limit": 5}),
                server_client=client,
                conversation_id="conv_caller",
            )
        )
        later = json.loads(
            await execute_tool(
                tool_name="sys_session_list",
                arguments=json.dumps({"limit": 5, "cursor": first_page["page"]["next_cursor"]}),
                server_client=client,
                conversation_id="conv_caller",
            )
        )
        state["large"] = True
        large_raw = await execute_tool(
            tool_name="sys_session_list",
            arguments="{}",
            server_client=client,
            conversation_id="conv_caller",
        )

    child = {"agent": "researcher", "title": "catalog", "conversation_id": "conv_child"}
    assert len(complete["sessions"]) == _ROW_COUNT
    assert complete["sub_agents"] == [child]
    assert "page" not in complete
    assert [row["session_id"] for row in later["sessions"]] == [
        f"conv_{index:02d}" for index in range(5, 10)
    ]
    assert later["sub_agents"] == [child]
    assert later["page"]["limit"] == 5
    assert later["page"]["has_more"] == {"sessions": True}
    assert "next_cursor" in later["page"]

    large = json.loads(large_raw)
    assert len(large_raw) <= 100_000
    assert large["sub_agents"] == [child]
    assert 0 < len(large["sessions"]) < _ROW_COUNT
    assert large["page"]["limit"] == len(large["sessions"])
    assert large["page"]["has_more"] == {"sessions": True}


@pytest.mark.asyncio
async def test_sys_session_list_continues_server_catalog_with_cursor() -> None:
    """The tool forwards the opaque continuation into the server's cursor API."""
    rows = [
        {
            "id": f"conv_{index:04d}",
            "agent_id": f"ag_{index:04d}",
            "agent_name": "researcher",
            "title": f"Session {index}",
            "status": "idle",
            "runner_id": None,
            "parent_session_id": None,
        }
        for index in range(1_001)
    ]
    received_afters: list[str | None] = []
    received_visibilities: list[str | None] = []
    received_limits: list[str | None] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(200, json={"id": "conv_caller", "parent_session_id": None})
        if request.url.path == "/v1/sessions":
            received_afters.append(request.url.params.get("after"))
            received_visibilities.append(request.url.params.get("visibility"))
            received_limits.append(request.url.params.get("limit"))
            return _server_page(request, rows)
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        default = json.loads(
            await execute_tool(
                tool_name="sys_session_list",
                arguments="{}",
                server_client=client,
                conversation_id="conv_caller",
            )
        )
        first = json.loads(
            await execute_tool(
                tool_name="sys_session_list",
                arguments=json.dumps({"limit": 100}),
                server_client=client,
                conversation_id="conv_caller",
            )
        )
        second = json.loads(
            await execute_tool(
                tool_name="sys_session_list",
                arguments=json.dumps({"limit": 100, "cursor": first["page"]["next_cursor"]}),
                server_client=client,
                conversation_id="conv_caller",
            )
        )

    # Without a limit, a large catalog returns the newest 50 and a cursor.
    assert [row["session_id"] for row in default["sessions"]] == [
        f"conv_{index:04d}" for index in range(50)
    ]
    assert default["page"]["limit"] == 50
    assert default["page"]["has_more"] == {"sessions": True}
    assert "next_cursor" in default["page"]
    assert first["sessions"][0]["session_id"] == "conv_0000"
    assert second["sessions"][0]["session_id"] == "conv_0100"
    assert received_afters == [None, None, "conv_0099"]
    assert received_limits == ["50", "100", "100"]
    # Own sessions only by default, like the UI sidebar.
    assert received_visibilities == ["mine", "mine", "mine"]


def _opaque_token_page(request: httpx.Request, rows: list[dict[str, object]]) -> httpx.Response:
    """A cursor page whose ``last_id`` is an opaque token, rejecting any other ``after``."""
    after = request.url.params.get("after")
    start = 0
    if after is not None:
        if not after.startswith("token-"):
            return httpx.Response(400, json={"detail": {"code": "SESSION_LIST_CURSOR_INVALID"}})
        start = int(after.removeprefix("token-"))
    end = start + int(request.url.params["limit"])
    return httpx.Response(
        200,
        json={
            "data": rows[start:end],
            "has_more": end < len(rows),
            "last_id": f"token-{end}" if end < len(rows) else None,
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("large", [False, True], ids=["full-page", "trimmed-page"])
async def test_sys_session_list_resumes_from_opaque_server_tokens(large: bool) -> None:
    """Continuations send the server's page token, and a trimmed page is refetched to fit."""
    rows = _session_rows(large=large)
    received: list[tuple[str | None, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(200, json={"id": "conv_caller", "parent_session_id": None})
        if request.url.path == "/v1/sessions":
            received.append((request.url.params.get("after"), request.url.params["limit"]))
            return _opaque_token_page(request, rows)
        raise AssertionError(f"unexpected path {request.url.path}")

    listed: list[str] = []
    arguments: dict[str, object] = {} if large else {"limit": 5}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        for _ in range(_ROW_COUNT + 1):
            payload = await _call_session(client, arguments)
            assert "error" not in payload
            listed += [row["session_id"] for row in payload["sessions"]]
            if not payload["page"]["has_more"]["sessions"]:
                break
            arguments = {**arguments, "cursor": payload["page"]["next_cursor"]}

    assert listed == [row["id"] for row in rows]
    assert all(after is None or after.startswith("token-") for after, _ in received)
    if large:
        # The default 50-row fetch overflows the output budget, so the first
        # page is read again at the size that fits.
        fitted = received[1][1]
        assert received[:2] == [(None, "50"), (None, fitted)]
        assert received[2] == (f"token-{fitted}", "50")
    else:
        assert received == [(None, "5"), ("token-5", "5"), ("token-10", "5")]


@pytest.mark.asyncio
async def test_sys_agent_list_resumes_session_agents_from_opaque_server_tokens(
    tmp_path: Path,
) -> None:
    """``session_agents`` continues from the server's token, not a session id."""
    rows = _session_rows(large=False)
    session_afters: list[str | None] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/agents":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions":
            session_afters.append(request.url.params.get("after"))
            return _opaque_token_page(request, rows)
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(404)
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        first = await _call_agent(client, tmp_path, {"limit": 5})
        second = await _call_agent(
            client, tmp_path, {"limit": 5, "cursor": first["page"]["next_cursor"]}
        )

    assert [row["session_id"] for row in first["session_agents"] + second["session_agents"]] == [
        row["id"] for row in rows[:10]
    ]
    assert session_afters == [None, "token-5"]


_VIEWER = "alice@example.com"
_OTHER_USER = "bob@example.com"


def _scope_row(index: int, owner: str | None, *, archived: bool) -> dict[str, object]:
    """One ``GET /v1/sessions`` row. The caller is an admin, so every row reports owner level."""
    return {
        "id": f"conv_{index:04d}",
        "agent_id": "ag_1",
        "agent_name": "claude",
        "title": f"GitHub acme/app#{index}",
        "status": "idle",
        "runner_id": None,
        "parent_session_id": None,
        "archived": archived,
        "owner": owner,
        "permission_level": LEVEL_OWNER,
        "labels": {"omnigent.created_by_session_id": "conv_caller"} if owner == _VIEWER else {},
    }


def _archive_scope_rows() -> list[dict[str, object]]:
    """The caller's trigger workers among sessions other users shared with them.

    Even ids are the caller's; odd ids are another user's. Every other row of
    each owner is archived. ``conv_orphan`` has no owner: deleting its owner's
    account removed the ownership grant but kept the session and its shares.
    """
    rows = [
        _scope_row(
            index, _VIEWER if index % 2 == 0 else _OTHER_USER, archived=(index // 2) % 2 == 0
        )
        for index in range(300)
    ]
    orphan = {**_scope_row(9999, None, archived=False), "id": "conv_orphan"}
    return [rows[0], orphan, *rows[1:]]


def _archive_scope_server(
    rows: list[dict[str, object]],
    requests: list[tuple[str, dict[str, str]]],
    *,
    scoped_archives: bool,
    me: dict[str, Any] | None = None,
) -> Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]:
    """A ``/v1/sessions`` fake with current or older archive semantics.

    An older server ignores ``include_archived`` unless ``visibility=all`` and
    does not advertise ``session_list_scoped_archives``. ``me`` holds the
    ``/v1/me`` answer as ``{"status": ..., "body": ...}`` and may change between
    calls; omitted, the caller is signed in.
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests.append((path, dict(request.url.params)))
        if path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(200, json={"data": []})
        if path == "/v1/sessions/conv_caller":
            return httpx.Response(200, json={"id": "conv_caller", "parent_session_id": None})
        if path == "/v1/info":
            return httpx.Response(
                200, json={"session_list_scoped_archives": True} if scoped_archives else {}
            )
        if path == "/v1/me":
            answer = me or {}
            return httpx.Response(
                answer.get("status", 200),
                json=answer.get("body", {"user_id": _VIEWER, "is_admin": True}),
            )
        if path == "/v1/sessions":
            visibility = request.url.params.get("visibility")
            archived = request.url.params.get("include_archived") == "true"
            if not scoped_archives and visibility != "all":
                archived = False
            # Ownership comes from the owner grant alone, as the server's owned_by filter.
            scoped = [
                row
                for row in rows
                if (archived or not row["archived"])
                and (visibility == "all" or (row["owner"] == _VIEWER) == (visibility == "mine"))
            ]
            return _server_page(request, scoped)
        raise AssertionError(f"unexpected path {path}")

    return handler


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped_archives", [True, False], ids=["current-server", "older-server"])
async def test_sys_session_list_include_archived_lists_archived_rows_on_every_page(
    scoped_archives: bool,
) -> None:
    """An archive-inclusive listing returns the caller's archived rows on every page.

    Trigger automations find the workers they started through this listing, so
    archiving a worker must not hide it from the next page either. An older
    server drops archived rows under ``visibility=mine``, so the runner lists
    everything there and keeps the caller's own rows, never another user's.
    An admin's owner-level permission on an ownerless session does not make it
    theirs.
    """
    rows = _archive_scope_rows()
    requests: list[tuple[str, dict[str, str]]] = []
    handler = _archive_scope_server(rows, requests, scoped_archives=scoped_archives)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        first = await _call_session(client, {"limit": 100, "include_archived": True})
        cursor = first["page"]["next_cursor"]
        second = await _call_session(
            client, {"limit": 100, "include_archived": True, "cursor": cursor}
        )
        mismatched = await _call_session(client, {"limit": 100, "cursor": cursor})
        scope_reads = sum(path in {"/v1/info", "/v1/me"} for path, _ in requests)
        default = await _call_session(client, {"limit": 100})
        everything = await _call_session(client, {"visibility": "all", "include_archived": True})
        exhausted_cursor = tool_dispatch._encode_discovery_cursor(
            "sys_session_list",
            tool_dispatch._session_list_filters(None, True),
            {"sessions": ("end", None)},
        )
        exhausted = await _call_session(
            client, {"include_archived": True, "cursor": exhausted_cursor}
        )
        assert sum(path in {"/v1/info", "/v1/me"} for path, _ in requests) == scope_reads
        shared = await _call_session(client, {"visibility": "shared", "include_archived": True})

    owned_ids = [row["id"] for row in rows if row["owner"] == _VIEWER]
    assert [row["session_id"] for row in first["sessions"] + second["sessions"]] == owned_ids
    assert second["page"]["has_more"] == {"sessions": False}
    assert first["sessions"][0] == {
        "session_id": "conv_0000",
        "agent_name": "claude",
        "title": "GitHub acme/app#0",
        "status": "idle",
        "turn_state": "idle",
        "runner_id": None,
        "runner_online": None,
        "parent_session_id": None,
        "created_by_session_id": "conv_caller",
        "archived": True,
        "family": None,
    }
    assert first["sessions"][1]["archived"] is False
    assert second["sessions"][0]["archived"] is True
    # The cursor is bound to the archive filter it was minted with.
    assert mismatched == {"error": "sys_session_list: cursor uses different filter arguments"}
    # Callers that don't ask keep the old row shape.
    assert "archived" not in default["sessions"][0]
    assert [row["session_id"] for row in everything["sessions"]] == [
        row["id"] for row in rows[: tool_dispatch._SESSION_LIST_DEFAULT_LIMIT]
    ]
    assert exhausted["sessions"] == []
    assert exhausted["page"]["has_more"] == {"sessions": False}
    # Everything not owned is shared, including the ownerless session.
    assert [(row["session_id"], row["owner"]) for row in shared["sessions"]] == [
        (row["id"], row["owner"]) for row in rows if row["owner"] != _VIEWER
    ][: tool_dispatch._SESSION_LIST_DEFAULT_LIMIT]
    assert shared["sessions"][0]["session_id"] == "conv_orphan"
    listing = "mine" if scoped_archives else "all"
    shared_listing = "shared" if scoped_archives else "all"
    assert [
        (params.get("visibility"), params.get("include_archived"))
        for path, params in requests
        if path == "/v1/sessions"
    ] == [
        (listing, "true"),
        (listing, "true"),
        ("mine", None),
        ("all", "true"),
        (shared_listing, "true"),
    ]
    # Only an older server needs the caller's identity.
    assert ("/v1/me" in [path for path, _ in requests]) is not scoped_archives


def _worker_rows(total: int, worker_indexes: set[int]) -> list[dict[str, object]]:
    """The caller's sessions, newest first; only *worker_indexes* were started by it."""
    rows = [_scope_row(index, _VIEWER, archived=index % 2 == 0) for index in range(total)]
    for index, row in enumerate(rows):
        if index not in worker_indexes:
            row["labels"] = {"omnigent.created_by_session_id": "conv_other_manager"}
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped_archives", [True, False], ids=["current-server", "older-server"])
async def test_sys_session_list_created_by_this_session_finds_workers_in_one_call(
    scoped_archives: bool,
) -> None:
    """Workers scattered across many sessions come back from one call, archived included.

    The runner pages the server in large pages and keeps the caller's own rows, so
    the model doesn't follow a cursor through every session it owns. The named
    sub-agent view isn't needed to find workers and isn't read.
    """
    workers = {3, 1_400, 2_999}
    rows = _worker_rows(3_000, workers)
    requests: list[tuple[str, dict[str, str]]] = []
    handler = _archive_scope_server(rows, requests, scoped_archives=scoped_archives)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = await _call_session(
            client, {"include_archived": True, "created_by_this_session": True}
        )
        filtered_paths = [path for path, _ in requests]
        unfiltered_cursor = (await _call_session(client, {"limit": 1}))["page"]["next_cursor"]
        mismatched = await _call_session(
            client, {"created_by_this_session": True, "cursor": unfiltered_cursor}
        )

    assert result["sub_agents"] == []
    assert "/v1/sessions/conv_caller/child_sessions" not in filtered_paths
    assert "/v1/sessions/conv_caller" not in filtered_paths
    assert "page" not in result
    assert [row["session_id"] for row in result["sessions"]] == [
        f"conv_{index:04d}" for index in sorted(workers)
    ]
    assert {row["archived"] for row in result["sessions"]} == {True, False}
    assert {
        path: filtered_paths.count(path) for path in ("/v1/info", "/v1/me", "/v1/sessions")
    } == {
        "/v1/info": 1,
        "/v1/me": int(not scoped_archives),
        "/v1/sessions": 3,
    }
    listing_limits = [params["limit"] for path, params in requests if path == "/v1/sessions"]
    assert listing_limits[:3] == ["1000", "1000", "1000"]
    assert all(
        "include_runner_online" not in params
        for path, params in requests
        if path == "/v1/sessions" and params["limit"] == "1000"
    )
    # A cursor minted without the filter can't continue a filtered listing.
    assert mismatched == {"error": "sys_session_list: cursor uses different filter arguments"}


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped_archives", [True, False], ids=["current-server", "older-server"])
async def test_sys_session_list_created_by_this_session_stops_at_the_scan_limit(
    scoped_archives: bool,
) -> None:
    """A huge account gets a cursor after the scan limit, and continuing finds the rest."""
    scan_limit = tool_dispatch._FILTERED_SESSIONS_SCAN_LIMIT
    rows = _worker_rows(scan_limit + 10, {scan_limit + 5})
    requests: list[tuple[str, dict[str, str]]] = []
    handler = _archive_scope_server(rows, requests, scoped_archives=scoped_archives)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        arguments: dict[str, object] = {"include_archived": True, "created_by_this_session": True}
        first = await _call_session(client, arguments)
        first_paths = [path for path, _ in requests]
        second = await _call_session(client, {**arguments, "cursor": first["page"]["next_cursor"]})

    assert first["sessions"] == []
    assert first["page"]["has_more"] == {"sessions": True}
    assert len([path for path, _ in requests if path == "/v1/sessions"]) == (
        scan_limit // tool_dispatch._AGENT_LIST_PAGE_LIMIT + 1
    )
    assert [row["session_id"] for row in second["sessions"]] == [f"conv_{scan_limit + 5:04d}"]
    assert {path: first_paths.count(path) for path in ("/v1/info", "/v1/me")} == {
        "/v1/info": 1,
        "/v1/me": int(not scoped_archives),
    }
    assert sum(path == "/v1/info" for path, _ in requests) == 2
    assert sum(path == "/v1/me" for path, _ in requests) == 2 * int(not scoped_archives)


@pytest.mark.asyncio
async def test_sys_session_list_reuses_archive_scope_when_fitting_output() -> None:
    """Output trimming and continuation preserve every row with one scope read per call."""
    rows = _worker_rows(12, set())
    for row in rows:
        row["title"] = "x" * 10_000
    requests: list[tuple[str, dict[str, str]]] = []
    handler = _archive_scope_server(rows, requests, scoped_archives=True)
    arguments: dict[str, object] = {"include_archived": True, "limit": len(rows)}

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        first = await _call_session(client, arguments)
        first_paths = [path for path, _ in requests]
        second = await _call_session(client, {**arguments, "cursor": first["page"]["next_cursor"]})

    assert 0 < len(first["sessions"]) < len(rows)
    assert len(json.dumps(first)) <= tool_dispatch._DISCOVERY_LIST_OUTPUT_MAX_CHARS
    assert [row["session_id"] for row in first["sessions"] + second["sessions"]] == [
        row["id"] for row in rows
    ]
    assert second["page"]["has_more"] == {"sessions": False}
    assert {path: first_paths.count(path) for path in ("/v1/info", "/v1/me", "/v1/sessions")} == {
        "/v1/info": 1,
        "/v1/me": 0,
        "/v1/sessions": 2,
    }
    assert sum(path == "/v1/info" for path, _ in requests) == 2
    assert all(path != "/v1/me" for path, _ in requests)


@pytest.mark.asyncio
async def test_sys_session_list_created_by_this_session_reports_a_failed_read() -> None:
    """A listing failure is never reported as "no workers", which would start a duplicate."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sessions":
            return httpx.Response(503, json={"error": "unavailable"})
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = await _call_session(client, {"created_by_this_session": True})

    assert result["sessions"] == []
    assert result["page"]["has_more"] == {"sessions": True}


@pytest.mark.asyncio
async def test_sys_session_list_archive_fallback_continues_past_a_page_with_no_owned_rows() -> (
    None
):
    """A fallback source page holding only other users' sessions still advances the cursor."""
    rows = [_scope_row(index, _OTHER_USER, archived=index % 2 == 0) for index in range(1_000)]
    rows += [_scope_row(index, _VIEWER, archived=index % 2 == 0) for index in range(1_000, 1_005)]
    requests: list[tuple[str, dict[str, str]]] = []
    handler = _archive_scope_server(rows, requests, scoped_archives=False)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        first = await _call_session(client, {"limit": 100, "include_archived": True})
        second = await _call_session(
            client,
            {"limit": 100, "include_archived": True, "cursor": first["page"]["next_cursor"]},
        )

    assert first["sessions"] == []
    assert first["page"]["has_more"] == {"sessions": True}
    assert [row["session_id"] for row in second["sessions"]] == [
        f"conv_{index:04d}" for index in range(1_000, 1_005)
    ]
    assert second["page"]["has_more"] == {"sessions": False}
    # The empty page resumes after the last source row it read.
    assert [params.get("after") for path, params in requests if path == "/v1/sessions"] == [
        None,
        "conv_0999",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("filtered", [False, True], ids=["unfiltered", "filtered"])
@pytest.mark.parametrize(
    ("me_status", "me_body"),
    [(503, {"user_id": _VIEWER, "is_admin": True}), (200, {"is_admin": True})],
    ids=["identity-unavailable", "identity-missing"],
)
async def test_sys_session_list_archive_fallback_fails_closed_without_identity(
    me_status: int, me_body: dict[str, object], filtered: bool
) -> None:
    """Without the caller's identity, the older-server fallback lists nothing, not everything.

    A ``/v1/me`` answer without ``user_id`` is not the same as an explicit
    anonymous ``null``: reading it as anonymous would let an admin's access to
    other users' sessions pass as ownership. Once the identity is readable, the
    returned cursor resumes the listing from the start.
    """
    rows = _archive_scope_rows()
    requests: list[tuple[str, dict[str, str]]] = []
    me: dict[str, Any] = {"status": me_status, "body": me_body}
    handler = _archive_scope_server(rows, requests, scoped_archives=False, me=me)
    arguments: dict[str, object] = {
        "limit": 100,
        "include_archived": True,
        "created_by_this_session": filtered,
    }

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = await _call_session(client, arguments)
        failed_paths = [path for path, _ in requests]
        me.update(status=200, body={"user_id": _VIEWER, "is_admin": True})
        recovered = await _call_session(
            client,
            {**arguments, "cursor": result["page"]["next_cursor"]},
        )

    assert result["sessions"] == []
    # A failed read keeps its position, so the continuation retries it.
    assert result["page"]["has_more"] == {"sessions": True}
    assert "/v1/sessions" not in failed_paths
    assert failed_paths.count("/v1/info") == failed_paths.count("/v1/me") == 1
    owned_ids = [row["id"] for row in rows if row["owner"] == _VIEWER]
    assert [row["session_id"] for row in recovered["sessions"]] == owned_ids[:100]


@pytest.mark.asyncio
async def test_sys_session_list_archive_fallback_without_authentication_lists_every_session() -> (
    None
):
    """An explicit anonymous identity keeps the server's no-auth behavior.

    A server without authentication treats ``mine`` and ``shared`` as ``all``,
    so the fallback keeps every row instead of failing closed.
    """
    rows = _archive_scope_rows()
    requests: list[tuple[str, dict[str, str]]] = []
    handler = _archive_scope_server(
        rows,
        requests,
        scoped_archives=False,
        me={"status": 200, "body": {"user_id": None, "is_admin": False}},
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = await _call_session(client, {"limit": 100, "include_archived": True})

    assert [row["session_id"] for row in result["sessions"]] == [row["id"] for row in rows[:100]]


@pytest.mark.asyncio
async def test_sys_session_list_lists_own_sessions_unless_a_wider_scope_is_asked() -> None:
    """The global view holds the caller's own sessions by default, like the UI sidebar.

    A scheduled agent that listed every accessible session read another user's
    shared "running" session as its own work and kept the host awake. Wider
    scopes stay available, and their rows name the owner.
    """
    owners = {"mine": {"alice"}, "shared": {"bob"}, "all": {"alice", "bob"}}
    rows: list[dict[str, object]] = [
        {
            "id": f"conv_{owner}_{index}",
            "agent_id": "ag_1",
            "agent_name": "claude",
            "title": f"{owner} {index}",
            "status": "running",
            "runner_id": None,
            "parent_session_id": None,
            "owner": owner,
        }
        for index in range(2)
        for owner in ("alice", "bob")
    ]
    received: list[str | None] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(200, json={"id": "conv_caller", "parent_session_id": None})
        if request.url.path == "/v1/sessions":
            visibility = request.url.params.get("visibility")
            received.append(visibility)
            scoped = [row for row in rows if row["owner"] in owners[visibility or "all"]]
            return _server_page(request, scoped)
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        default = await _call_session(client, {})
        shared = await _call_session(client, {"visibility": "shared"})
        everything = await _call_session(client, {"visibility": "all", "limit": 1})
        cursor = everything["page"]["next_cursor"]
        continued = await _call_session(
            client, {"visibility": "all", "limit": 1, "cursor": cursor}
        )
        rescoped = await _call_session(client, {"limit": 1, "cursor": cursor})
        invalid = await _call_session(client, {"visibility": "everyone"})

    assert received == ["mine", "shared", "all", "all"]
    assert [row["session_id"] for row in default["sessions"]] == ["conv_alice_0", "conv_alice_1"]
    # Every default row is the caller's, so the row shape is unchanged.
    assert all("owner" not in row for row in default["sessions"])
    assert [(row["session_id"], row["owner"]) for row in shared["sessions"]] == [
        ("conv_bob_0", "bob"),
        ("conv_bob_1", "bob"),
    ]
    assert [(row["session_id"], row["owner"]) for row in everything["sessions"]] == [
        ("conv_alice_0", "alice")
    ]
    assert [row["session_id"] for row in continued["sessions"]] == ["conv_bob_0"]
    # A cursor minted for a wider scope cannot silently continue as "mine".
    assert rescoped == {"error": "sys_session_list: cursor uses different filter arguments"}
    assert invalid == {
        "error": "sys_session_list: visibility must be one of 'mine', 'shared', 'all'"
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("inline_online", [False, True], ids=["old-server", "inline"])
@pytest.mark.parametrize("limit", [None, 100], ids=["default", "100-rows"])
async def test_sys_session_list_checks_runner_status_only_for_returned_rows(
    inline_online: bool, limit: int | None
) -> None:
    """
    Runner status is resolved for the rows the tool returns, with bounded concurrency.

    The server holds 1,000 sessions, each on its own runner, and the default
    call returns 50 or 100. Inline status avoids those round trips; older servers
    still resolve only the returned runners with bounded concurrency.
    """
    rows = [
        {
            "id": f"conv_{index:04d}",
            "agent_id": f"ag_{index:04d}",
            "agent_name": "researcher",
            "title": f"Session {index}",
            "status": "idle",
            "runner_id": f"runner_{index:04d}",
            "parent_session_id": None,
        }
        for index in range(1_000)
    ]
    status_calls: list[str] = []
    requests: list[httpx.Request] = []
    in_flight = 0
    max_in_flight = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        requests.append(request)
        path = request.url.path
        if path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(200, json={"data": []})
        if path == "/v1/sessions/conv_caller":
            return httpx.Response(200, json={"id": "conv_caller", "parent_session_id": None})
        if path == "/v1/sessions":
            response = _server_page(request, rows)
            if inline_online and request.url.params.get("include_runner_online") == "true":
                body = response.json()
                for row in body["data"]:
                    row["runner_online"] = True
                return httpx.Response(200, json=body)
            return response
        if path.startswith("/v1/runners/") and path.endswith("/status"):
            runner_id = path.split("/")[3]
            status_calls.append(runner_id)
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(0.001)
            in_flight -= 1
            return httpx.Response(200, json={"runner_id": runner_id, "online": True})
        raise AssertionError(f"unexpected path {path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        raw = await execute_tool(
            tool_name="sys_session_list",
            arguments=json.dumps({"limit": limit} if limit is not None else {}),
            server_client=client,
            conversation_id="conv_caller",
        )

    result = json.loads(raw)
    returned_runners = [row["runner_id"] for row in result["sessions"]]
    assert result["page"]["has_more"] == {"sessions": True}
    assert len(returned_runners) == (limit or tool_dispatch._SESSION_LIST_DEFAULT_LIMIT)
    assert sorted(status_calls) == ([] if inline_online else sorted(returned_runners))
    assert len(requests) == 3 + len(status_calls)
    assert max_in_flight <= tool_dispatch._RUNNER_STATUS_CONCURRENCY
    assert all(row["runner_online"] is True for row in result["sessions"])
    assert len(raw) <= 100_000


@pytest.mark.asyncio
async def test_session_list_inline_status_keeps_fallback_and_unbound_handling() -> None:
    hints: dict[str, object] = {
        "online": True,
        "offline": False,
        "null": None,
        "string": "false",
        "number": 0,
        "object": {},
        "array": [],
    }
    rows = (
        [{"id": "missing", "runner_id": "runner_missing"}]
        + [
            {"id": name, "runner_id": f"runner_{name}", "runner_online": value}
            for name, value in hints.items()
        ]
        + [
            {"id": "unbound", "runner_id": None, "runner_online": True},
            {"id": "duplicate", "runner_id": "runner_online", "runner_online": None},
        ]
    )
    status_calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/sessions":
            return httpx.Response(200, json={"data": rows})
        if path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(200, json={"data": []})
        if path == "/v1/sessions/conv_caller":
            return httpx.Response(404)
        runner_id = path.split("/")[3]
        status_calls.append(runner_id)
        return httpx.Response(200, json={"online": None if runner_id == "runner_null" else False})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = await _call_session(client, {})

    assert sorted(status_calls) == sorted(
        [
            "runner_missing",
            "runner_null",
            "runner_string",
            "runner_number",
            "runner_object",
            "runner_array",
        ]
    )
    assert {row["session_id"]: row["runner_online"] for row in result["sessions"]} == {
        "online": True,
        "offline": False,
        "null": None,
        "string": False,
        "number": False,
        "object": False,
        "array": False,
        "missing": False,
        "unbound": None,
        "duplicate": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([False], [False]),
        ([True], [True]),
        ([None], [False]),
        ([True, False, None], [True, False, False]),
        ([False, True, None], [False, True, True]),
    ],
)
async def test_session_list_online_output_size(
    values: list[bool | None], expected: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {"session_id": f"conv_{index}", "runner_id": "runner_shared", "runner_online": value}
        for index, value in enumerate(values)
    ]
    sections = {"sessions": rows}
    exact_size = len(json.dumps(sections))
    monkeypatch.setattr(tool_dispatch, "_DISCOVERY_LIST_OUTPUT_MAX_CHARS", exact_size)
    result = tool_dispatch._bounded_discovery_result(
        sections,
        limit=None,
        cursor_state={"sessions": ("start", None)},
        continued=False,
        source_pages={"sessions": tool_dispatch._DiscoveryPage(rows, False)},
        tool_name="sys_session_list",
        filters={},
    )
    if None in values:
        assert "error" in json.loads(result)
    else:
        assert result == json.dumps(sections)

    monkeypatch.setattr(tool_dispatch, "_DISCOVERY_LIST_OUTPUT_MAX_CHARS", exact_size + 1)
    result = tool_dispatch._bounded_discovery_result(
        sections,
        limit=None,
        cursor_state={"sessions": ("start", None)},
        continued=False,
        source_pages={"sessions": tool_dispatch._DiscoveryPage(rows, False)},
        tool_name="sys_session_list",
        filters={},
    )
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"online": False})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        filled = await tool_dispatch._fill_returned_runner_online(result, client)
    assert len(filled) <= exact_size + 1
    assert len(requests) == (1 if values == [None] else 0)
    assert [row["runner_online"] for row in json.loads(filled)["sessions"]] == expected


@pytest.mark.asyncio
async def test_sys_agent_list_reports_oversized_local_config_row(tmp_path: Path) -> None:
    """A single local row cannot escape the discovery output budget."""
    configs_dir = tmp_path / ".omnigent" / "agent-configs"
    configs_dir.mkdir(parents=True)
    (configs_dir / "oversized.yaml").write_text(
        f"name: oversized\ndescription: {'x' * 110_000}\n",
        encoding="utf-8",
    )

    raw = await _agent_list_with_empty_server(tmp_path)

    result = json.loads(raw)
    assert len(raw) <= 100_000
    assert result["oversized"] == {
        "kind": "paginated_row",
        "sections": ["local_configs"],
    }


@pytest.mark.asyncio
async def test_sys_session_list_reports_oversized_session_row() -> None:
    """A single session row cannot escape the discovery output budget."""

    row = _session_rows(large=False)[0]
    row["title"] = "x" * 110_000
    raw = await _session_list_with_rows(sessions=[row], children=[])

    result = json.loads(raw)
    assert len(raw) <= 100_000
    assert result["oversized"] == {
        "kind": "paginated_row",
        "sections": ["sessions"],
    }


@pytest.mark.asyncio
async def test_sys_session_list_reports_oversized_fixed_sub_agents() -> None:
    """An unpaged child view cannot escape the discovery output budget."""

    raw = await _session_list_with_rows(
        sessions=[],
        children=[
            {
                "id": "conv_child",
                "title": f"researcher:{'x' * 110_000}",
                "tool": "researcher",
                "session_name": "x" * 110_000,
            }
        ],
    )

    result = json.loads(raw)
    assert len(raw) <= 100_000
    assert result["oversized"] == {
        "kind": "fixed_section",
        "sections": ["sub_agents"],
    }


@pytest.mark.asyncio
async def test_sys_agent_list_pages_local_configs_beyond_server_fetch_limit(
    tmp_path: Path,
) -> None:
    """The server fetch size does not cap local-config pagination."""
    configs_dir = tmp_path / ".omnigent" / "agent-configs"
    configs_dir.mkdir(parents=True)
    for index in range(1_001):
        (configs_dir / f"local-{index:04d}.yaml").write_text(
            f"name: local-{index:04d}\n",
            encoding="utf-8",
        )

    cursor: str | None = None
    for _ in range(11):
        arguments: dict[str, object] = {"limit": 100}
        if cursor is not None:
            arguments["cursor"] = cursor
        result = json.loads(await _agent_list_with_empty_server(tmp_path, arguments))
        cursor = result["page"].get("next_cursor")
        if cursor is None:
            break

    assert [row["name"] for row in result["local_configs"]] == ["local-1000"]
    assert result["page"] == {
        "limit": 100,
        "has_more": {"builtins": False, "session_agents": False, "local_configs": False},
    }


@pytest.mark.asyncio
async def test_local_config_continuation_uses_last_returned_path(tmp_path: Path) -> None:
    """Edits before the resume path do not skip or repeat later configs."""
    configs_dir = tmp_path / ".omnigent" / "agent-configs"
    configs_dir.mkdir(parents=True)
    for index in range(6):
        (configs_dir / f"cfg-{index}.yaml").write_text(
            f"name: cfg-{index}\n",
            encoding="utf-8",
        )

    first = json.loads(await _agent_list_with_empty_server(tmp_path, {"limit": 3}))
    (configs_dir / "cfg-0.yaml").unlink()
    second = json.loads(
        await _agent_list_with_empty_server(
            tmp_path,
            {"limit": 3, "cursor": first["page"]["next_cursor"]},
        )
    )

    assert [row["name"] for row in first["local_configs"]] == ["cfg-0", "cfg-1", "cfg-2"]
    assert [row["name"] for row in second["local_configs"]] == ["cfg-3", "cfg-4", "cfg-5"]


@pytest.mark.asyncio
async def test_cursor_is_bound_to_tool_sections_and_filters(tmp_path: Path) -> None:
    """A cursor cannot be replayed under a different listing contract."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/agents":
            return _server_page(request, _agent_rows(large=False))
        if request.url.path == "/v1/sessions":
            return _server_page(request, _session_rows(large=False))
        if request.url.path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(200, json={"id": "conv_caller", "parent_session_id": None})
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        agent_page = await _call_agent(client, tmp_path, {"limit": 3})
        wrong_tool = await _call_session(
            client,
            {"limit": 3, "cursor": agent_page["page"]["next_cursor"]},
        )
        session_page = await _call_session(
            client,
            {"limit": 3, "agent_name": "researcher"},
        )
        wrong_filter = await _call_session(
            client,
            {
                "limit": 3,
                "agent_name": "planner",
                "cursor": session_page["page"]["next_cursor"],
            },
        )

    assert "different tool" in wrong_tool["error"]
    assert "different filter" in wrong_filter["error"]


@pytest.mark.asyncio
async def test_cursor_envelope_is_strict_and_bounded(tmp_path: Path) -> None:
    """Unknown fields, malformed state, and oversized cursors are rejected."""
    payload = {
        "v": 1,
        "tool": "sys_agent_list",
        "filters": {},
        "sections": {
            "builtins": ["start", None],
            "session_agents": ["start", None],
            "local_configs": ["start", None],
        },
    }

    payload["unknown"] = True
    unknown = _encode_cursor_payload(payload)
    payload.pop("unknown")
    payload["sections"].pop("session_agents")
    missing_section = _encode_cursor_payload(payload)
    malformed = _encode_cursor_payload(
        {
            "v": 1,
            "tool": "sys_agent_list",
            "filters": {},
            "sections": {
                "builtins": [],
                "session_agents": None,
                "local_configs": None,
            },
        }
    )

    unknown_result = json.loads(await _agent_list_with_empty_server(tmp_path, {"cursor": unknown}))
    malformed_result = json.loads(
        await _agent_list_with_empty_server(tmp_path, {"cursor": malformed})
    )
    missing_section_result = json.loads(
        await _agent_list_with_empty_server(tmp_path, {"cursor": missing_section})
    )
    oversized_result = json.loads(
        await _agent_list_with_empty_server(tmp_path, {"cursor": "a" * 40_001})
    )

    assert "invalid pagination cursor" in unknown_result["error"]
    assert "invalid pagination cursor" in missing_section_result["error"]
    assert "invalid pagination cursor" in malformed_result["error"]
    assert "too long" in oversized_result["error"]


@pytest.mark.parametrize(
    "broken_response",
    [
        pytest.param(httpx.Response(503), id="failed-status"),
        pytest.param(httpx.Response(200, text="not json"), id="malformed-json"),
        pytest.param(
            httpx.Response(
                200,
                json={"data": [], "has_more": "false", "last_id": None},
            ),
            id="invalid-envelope",
        ),
    ],
)
@pytest.mark.asyncio
async def test_unusable_server_envelope_remains_retryable(
    tmp_path: Path,
    broken_response: httpx.Response,
) -> None:
    """An unusable 200 response does not falsely exhaust its source."""
    broken = False

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/agents":
            return broken_response if broken else _server_page(request, _agent_rows(large=False))
        if request.url.path == "/v1/sessions":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(404)
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        first = await _call_agent(client, tmp_path, {"limit": 3})
        broken = True
        failed = await _call_agent(
            client,
            tmp_path,
            {"limit": 3, "cursor": first["page"]["next_cursor"]},
        )
        broken = False
        retried = await _call_agent(
            client,
            tmp_path,
            {"limit": 3, "cursor": failed["page"]["next_cursor"]},
        )

    assert failed["builtins"] == []
    assert failed["page"]["has_more"]["builtins"] is True
    assert [row["agent_id"] for row in retried["builtins"]] == ["ag_03", "ag_04", "ag_05"]


@pytest.mark.parametrize(
    ("tool_name", "arguments", "error"),
    [
        ("sys_agent_list", {"limit": 0}, "'limit' must be an integer between 1 and 100"),
        ("sys_agent_list", {"limit": None}, "'limit' must be an integer between 1 and 100"),
        ("sys_session_list", {"cursor": "not-a-cursor"}, "invalid pagination cursor"),
    ],
)
@pytest.mark.asyncio
async def test_discovery_list_rejects_invalid_windows(
    tool_name: str,
    arguments: dict[str, object],
    error: str,
) -> None:
    """Invalid windows fail before a server request."""

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request {request.url}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name=tool_name,
                arguments=json.dumps(arguments),
                server_client=client,
                conversation_id="conv_caller",
            )
        )

    assert error in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("project", ["Reviews", ""])
async def test_session_project_filter_is_forwarded_and_bound_to_cursor(project):
    queries = []

    def respond(request):
        if request.url.path == "/v1/sessions":
            queries.append(dict(request.url.params))
            return _server_page(request, _session_rows(large=False))
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        first = await _call_session(client, {"project": project, "limit": 1})
        cursor = first["page"]["next_cursor"]
        second = await _call_session(client, {"project": project, "limit": 1, "cursor": cursor})
        mismatch = await _call_session(client, {"limit": 1, "cursor": cursor})
    assert first["sessions"][0] != second["sessions"][0]
    assert all(query["project"] == project for query in queries)
    assert mismatch == {"error": "sys_session_list: cursor uses different filter arguments"}


def _opaque_created_by_server(
    rows: list[dict[str, object]], requests: list[dict[str, str]]
) -> Callable[[httpx.Request], httpx.Response]:
    """A ``/v1/sessions`` fake whose cursors are opaque tokens, like a token-based store.

    A token names the last row of the page it follows. Any ``after`` that isn't
    a token (such as a session id) is rejected with 400, and so is a token whose
    row no longer exists.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/info":
            return httpx.Response(200, json={"session_list_scoped_archives": True})
        if path != "/v1/sessions":
            raise AssertionError(f"unexpected path {path}")
        requests.append(dict(request.url.params))
        include_archived = request.url.params.get("include_archived") == "true"
        visible = [row for row in rows if include_archived or not row["archived"]]
        after = request.url.params.get("after")
        start = 0
        if after is not None:
            ids = [row["id"] for row in visible]
            if not after.startswith("token-") or after.removeprefix("token-") not in ids:
                return httpx.Response(
                    400, json={"detail": {"code": "SESSION_LIST_CURSOR_INVALID"}}
                )
            start = ids.index(after.removeprefix("token-")) + 1
        end = start + int(request.url.params["limit"])
        page = visible[start:end]
        return httpx.Response(
            200,
            json={
                "data": page,
                "has_more": end < len(visible),
                "last_id": f"token-{page[-1]['id']}" if end < len(visible) else None,
            },
        )

    return handler


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,listing",
    [
        ("stale", "agents"),
        ("stale", "sessions"),
        ("stale", "created_sessions"),
        ("unmarked_stale", "sessions"),
        ("unmarked_private", "agents"),
        ("unmarked_private", "sessions"),
        ("unavailable", "sessions"),
    ],
    ids=[
        "stale-agents",
        "stale-sessions",
        "stale-created_sessions",
        "unmarked_stale-sessions",
        "unmarked_private-agents",
        "unmarked_private-sessions",
        "unavailable-sessions",
    ],
)
async def test_session_discovery_rejected_continuation(
    tmp_path: Path, listing: str, failure: str
) -> None:
    """Expired positions require a restart; transient failures retain their position."""
    import hashlib

    prefix = "00" + "1" * 18
    private_cursor = prefix + hashlib.sha256(prefix.encode()).hexdigest()[:12]
    rows = _worker_rows(1_500, {1_001, 1_003})
    for row in rows:
        row["archived"] = False
    requests: list[dict[str, str]] = []
    serve_sessions = _opaque_created_by_server(rows, requests)
    reject = False

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/agents":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions/conv_caller":
            return httpx.Response(404)
        if reject and request.url.path == "/v1/sessions":
            after = request.url.params.get("after")
            if failure == "unmarked_private":
                assert after == private_cursor
            else:
                assert after is not None and after.startswith("token-")
            # Recorded session-list response, with the private cursor redacted.
            error: dict[str, object] = {
                "code": "stale_cursor",
                "message": (
                    "pagination cursor '[redacted]' no longer exists; "
                    "restart the enumeration without it"
                ),
            }
            if failure not in {"unmarked_stale", "unmarked_private"}:
                error["details"] = {"private_cursor": True}
            return httpx.Response(503 if failure == "unavailable" else 400, json={"error": error})
        response = serve_sessions(request)
        if failure == "unmarked_private" and request.url.path == "/v1/sessions":
            return httpx.Response(200, json={**response.json(), "last_id": private_cursor})
        return response

    arguments = {"limit": 1}
    if listing == "created_sessions":
        arguments["created_by_this_session"] = True
    section = "session_agents" if listing == "agents" else "sessions"
    tool = "sys_agent_list" if listing == "agents" else "sys_session_list"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://example.com"
    ) as client:

        async def call(arguments):
            if listing == "agents":
                return await _call_agent(client, tmp_path, arguments)
            return await _call_session(client, arguments)

        first = await call(arguments)
        cursor = first["page"]["next_cursor"]
        reject = True
        rejected = await call({**arguments, "cursor": cursor})
        if failure in {"stale", "unmarked_private"}:
            assert rejected == {
                "error": f"{tool}: this listing's position expired; list again without a cursor.",
                "code": "stale_cursor",
            }
            reject = False
            restarted = await call(arguments)
            assert restarted[section] == first[section]
        else:
            assert rejected["page"]["has_more"][section] is True
            assert rejected["page"]["next_cursor"] == cursor
            reject = False
            retried = await call({**arguments, "cursor": rejected["page"]["next_cursor"]})
            assert retried[section][0]["session_id"] != first[section][0]["session_id"]


async def _list_created_sessions(
    client: httpx.AsyncClient, arguments: dict[str, object]
) -> list[str]:
    """Follow ``next_cursor`` until the listing ends, failing if it stops advancing."""
    listed: list[str] = []
    seen_cursors: set[str] = set()
    while True:
        payload = await _call_session(client, {**arguments, "created_by_this_session": True})
        assert "error" not in payload
        listed += [row["session_id"] for row in payload["sessions"]]
        if not payload["page"]["has_more"]["sessions"]:
            return listed
        cursor = payload["page"]["next_cursor"]
        assert cursor not in seen_cursors, "the continuation cursor did not advance"
        seen_cursors.add(cursor)
        arguments = {**arguments, "cursor": cursor}


# Workers straddle the 1000-row source pages: the last and first rows of
# adjacent pages, a source page with no workers, and the final row.
_OPAQUE_WORKERS = {5, 999, 1000, 1999, 3500, 3999}


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 3])
@pytest.mark.parametrize("include_archived", [False, True], ids=["live-only", "archived"])
async def test_sys_session_list_created_by_this_session_resumes_from_opaque_server_tokens(
    limit: int, include_archived: bool
) -> None:
    """A trimmed created-by page resumes from a server-issued token, never a session id."""
    rows = _worker_rows(4_000, _OPAQUE_WORKERS)
    requests: list[dict[str, str]] = []
    handler = _opaque_created_by_server(rows, requests)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        listed = await _list_created_sessions(
            client, {"limit": limit, "include_archived": include_archived}
        )

    expected = [
        row["id"]
        for index, row in enumerate(rows)
        if index in _OPAQUE_WORKERS and (include_archived or not row["archived"])
    ]
    assert listed == expected
    assert all(
        params.get("after") is None or params["after"].startswith("token-") for params in requests
    )


@pytest.mark.asyncio
async def test_sys_session_list_created_by_this_session_survives_a_removed_boundary_row() -> None:
    """If the last returned row disappears, the listing still advances and loses nothing."""
    rows = _worker_rows(1_500, {3, 5, 7, 1_201})
    handler = _opaque_created_by_server(rows, [])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        first = await _call_session(client, {"limit": 1, "created_by_this_session": True})
        assert [row["session_id"] for row in first["sessions"]] == ["conv_0003"]
        rows[:] = [row for row in rows if row["id"] != "conv_0003"]
        rest = await _list_created_sessions(
            client, {"limit": 1, "cursor": first["page"]["next_cursor"]}
        )

    assert rest == ["conv_0005", "conv_0007", "conv_1201"]


@pytest.mark.asyncio
async def test_sys_session_list_created_by_this_session_accepts_a_legacy_plain_cursor() -> None:
    """A cursor minted with a plain server cursor as its position still continues the scan."""
    rows = _worker_rows(1_500, {3, 5, 7, 1_201})
    requests: list[dict[str, str]] = []
    handler = _opaque_created_by_server(rows, requests)
    filters = tool_dispatch._session_list_filters(None, False, "mine", None, True)
    legacy_cursor = tool_dispatch._encode_discovery_cursor(
        "sys_session_list", filters, {"sessions": ("at", "token-conv_0999")}
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        listed = await _list_created_sessions(client, {"limit": 1, "cursor": legacy_cursor})

    assert listed == ["conv_1201"]
    assert requests[0]["after"] == "token-conv_0999"


def _prompt_server(
    rows: list[dict[str, object]], prompts: dict[str, list[dict[str, object]] | None]
) -> tuple[Callable[[httpx.Request], httpx.Response], list[str]]:
    """Serve *rows* and each session's waiting *prompts*; ``None`` fails that snapshot."""
    snapshots: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/sessions":
            return _server_page(request, rows)
        session_id = path.removeprefix("/v1/sessions/")
        if session_id in prompts:
            snapshots.append(session_id)
            pending = prompts[session_id]
            if pending is None:
                return httpx.Response(503)
            events = [{"elicitation_id": "e1", "params": params} for params in pending]
            return httpx.Response(200, json={"pending_elicitations": events})
        if path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"id": "conv_caller", "parent_session_id": None})

    return handler, snapshots


@pytest.mark.asyncio
async def test_sys_session_list_needs_user_finds_who_waits_on_the_user_and_for_what() -> None:
    """One call finds every session that needs the user, past the first source page too."""
    now = time.time()
    rows = _worker_rows(1_200, {1})
    for index, fields in {
        0: {"status": "running", "pending_elicitations_count": 1},
        1: {"status": "idle", "pending_elicitations_count": 1},
        2: {"status": "running", "blocked_on": "permission prompt"},
        3: {"status": "failed", "updated_at": now - 60},
        4: {"status": "failed", "updated_at": now - 8 * 86_400},
        5: {"status": "running"},
        # Its turn works on, so nobody is asked anything.
        6: {"status": "running", "blocked_on": "Retrying (attempt 2)"},
        # The longest wait is the oldest session; its age must not hide it.
        1_199: {"status": "idle", "pending_elicitations_count": 1, "updated_at": 1},
    }.items():
        rows[index].update(fields)
    ids = [str(row["id"]) for row in rows]
    question = {"question": "Which database?", "options": [{"label": "A"}, {"label": "B"}]}
    handler, snapshots = _prompt_server(
        rows,
        {
            ids[0]: [{"message": "Allow Bash?", "content_preview": "git push --force"}],
            ids[1]: None,
            ids[1_199]: [{"message": "m" * 900, "ask_user_question": {"questions": [question]}}],
        },
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        await _call_session(client, {"limit": 100})
        assert snapshots == [], "a plain listing reads no prompts"
        result = await _call_session(client, {"needs_user": True})
        mine = await _call_session(client, {"needs_user": True, "created_by_this_session": True})
        cursor = (await _call_session(client, {"needs_user": True, "limit": 1}))["page"][
            "next_cursor"
        ]
        mismatched = await _call_session(client, {"cursor": cursor})

    listed = {row["session_id"]: row for row in result["sessions"]}
    assert list(listed) == [ids[0], ids[1], ids[2], ids[3], ids[1_199]]
    assert result["sub_agents"] == []
    assert listed[ids[0]]["waiting_for"] == [
        {"elicitation_id": "e1", "prompt": "Allow Bash?", "preview": "git push --force"}
    ]
    assert listed[ids[1_199]]["waiting_for"] == [
        {
            "elicitation_id": "e1",
            "prompt": "m" * 500,
            "questions": [{"question": "Which database?", "options": ["A", "B"]}],
        }
    ]
    assert listed[ids[1]]["waiting_for"] == [], "an unreadable prompt keeps the session listed"
    assert listed[ids[2]]["blocked_on"] == "permission prompt"
    assert "waiting_for" not in listed[ids[2]] and "waiting_for" not in listed[ids[3]]
    assert [row["session_id"] for row in mine["sessions"]] == [ids[1]]
    assert mismatched == {"error": "sys_session_list: cursor uses different filter arguments"}


@pytest.mark.asyncio
async def test_sys_session_list_needs_user_bounds_prompt_reads_and_output() -> None:
    """Many long prompts cost at most 25 reads, and what doesn't fit continues by cursor."""
    rows = _worker_rows(40, set())
    for row in rows:
        row.update(status="running", pending_elicitations_count=5)
    question = {"question": "q" * 900, "options": [{"label": "o" * 900}] * 20}
    prompt: dict[str, object] = {"ask_user_question": {"questions": [question] * 9}}
    handler, snapshots = _prompt_server(rows, {str(row["id"]): [prompt] * 5 for row in rows})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        first = await _call_session(client, {"needs_user": True})
        assert len(snapshots) == 25
        rest = await _call_session(
            client, {"needs_user": True, "cursor": first["page"]["next_cursor"]}
        )

    assert len(json.dumps(first)) <= tool_dispatch._DISCOVERY_LIST_OUTPUT_MAX_CHARS
    assert first["sessions"] and all(len(row["waiting_for"]) == 3 for row in first["sessions"])
    assert rest["sessions"][0]["session_id"] == rows[len(first["sessions"])]["id"]


@pytest.mark.asyncio
async def test_sys_session_list_needs_user_never_reads_a_failure_as_nobody_waiting() -> None:
    """When the listing can't be read, the empty result says there is more to read."""
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(503)), base_url="http://server"
    ) as client:
        result = await _call_session(client, {"needs_user": True})

    assert result["sessions"] == [] and result["page"]["has_more"] == {"sessions": True}

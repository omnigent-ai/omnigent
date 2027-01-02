"""Tests for the ``memory_*`` tool surface (runner side).

* ``_execute_memory_tool`` sends each call to the right ``/v1/memory`` verb and
  URL with the calling session in the orchestration-source header, never sends
  an owner, and turns server errors and an unavailable server into clean errors.
* Registration: the five names are registered by ``ToolManager`` unless
  ``tool_groups.memory`` is off, and are members of the dispatch and relay sets.
* The names are the runner's only for an agent with memory on. Otherwise they
  behave as before memory existed: an agent's own tool by one of these names
  is advertised, routed and run as that tool.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path

import jsonschema
import pytest

from omnigent.harnesses.claude_native import bridge
from omnigent.memory_availability import MEMORY_IF_MATCH_HEADER
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.tool_dispatch import (
    _ALL_LOCAL_TOOLS,
    _MEMORY_TOOLS,
    _NATIVE_RELAY_BUILTIN_TOOLS,
    _execute_memory_tool,
    _memory_seen,
    build_native_relay_tool_schemas,
    execute_tool,
    forget_memory_session,
    should_dispatch_locally,
)
from omnigent.spec.parser import parse
from omnigent.spec.types import AgentSpec, ToolGroupsConfig
from omnigent.tools.manager import ToolManager

_NAMES = {"memory_search", "memory_get", "memory_list", "memory_write", "memory_delete"}
_SESSION = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def _clear_memory_versions() -> Iterator[None]:
    _memory_seen.clear()
    yield
    _memory_seen.clear()


class _Resp:
    def __init__(self, *, status_code: int = 200, body: object | None = None) -> None:
        self.status_code = status_code
        self._body = {} if body is None else body

    @property
    def text(self) -> str:
        return json.dumps(self._body)

    def json(self) -> object:
        return self._body


class _RecordingClient:
    """Records each call; ``/v1/info`` advertises memory unless told otherwise."""

    def __init__(self, response: _Resp | None = None, *, memory: object = True) -> None:
        self.calls: list[tuple[str, str, dict[str, object] | None, dict[str, str] | None]] = []
        self.info_calls = 0
        self._response = response or _Resp(body={"ok": True})
        self._info = _Resp(body={"memory": memory} if memory is not None else {})

    async def get(self, url: str, *, params=None, headers=None, timeout=None) -> _Resp:
        if url == "/v1/info":
            self.info_calls += 1
            return self._info
        self.calls.append(("GET", url, params, headers))
        return self._response

    async def post(self, url: str, *, json=None, headers=None, timeout=None) -> _Resp:
        self.calls.append(("POST", url, json, headers))
        return self._response

    async def put(self, url: str, *, json=None, headers=None, timeout=None) -> _Resp:
        self.calls.append(("PUT", url, json, headers))
        return self._response

    async def delete(self, url: str, *, params=None, headers=None, timeout=None) -> _Resp:
        self.calls.append(("DELETE", url, params, headers))
        return self._response


def _spec(groups: ToolGroupsConfig | None = None, *, search: bool = True) -> AgentSpec:
    return AgentSpec(
        spec_version=1,
        skills_filter="none",
        tool_groups=groups or ToolGroupsConfig(),
        memory_search_available=search,
    )


async def _call(client: _RecordingClient, name: str, args: dict[str, object]) -> dict[str, object]:
    return json.loads(
        await _execute_memory_tool(
            name, json.dumps(args), server_client=client, conversation_id=_SESSION
        )
    )


@pytest.mark.parametrize(
    ("name", "args", "expected"),
    [
        (
            "memory_search",
            {"query": "retries", "path_prefix": "/projects", "limit": 3},
            (
                "POST",
                "/v1/memory/search",
                {"query": "retries", "path_prefix": "/projects", "limit": 3},
            ),
        ),
        ("memory_get", {"path": "/a"}, ("GET", "/v1/memory/entry", {"path": "/a"})),
        ("memory_list", {"path_prefix": "/p"}, ("GET", "/v1/memory/entries", {"prefix": "/p"})),
        ("memory_list", {"page_token": ""}, ("GET", "/v1/memory/entries", None)),
        (
            "memory_list",
            {"path_prefix": "/p", "page_token": ""},
            ("GET", "/v1/memory/entries", {"prefix": "/p"}),
        ),
        (
            "memory_list",
            {"page_token": " "},
            ("GET", "/v1/memory/entries", {"page_token": " "}),
        ),
        (
            "memory_list",
            {"path_prefix": "/p", "page_token": "/p/a"},
            ("GET", "/v1/memory/entries", {"prefix": "/p", "page_token": "/p/a"}),
        ),
        ("memory_list", {}, ("GET", "/v1/memory/entries", None)),
        (
            "memory_write",
            {"path": "/a", "content": "x", "description": "d"},
            ("PUT", "/v1/memory/entry", {"path": "/a", "content": "x", "description": "d"}),
        ),
        ("memory_delete", {"path": "/a"}, ("DELETE", "/v1/memory/entry", {"path": "/a"})),
    ],
)
async def test_each_tool_calls_its_route_with_the_session_header(name, args, expected) -> None:
    client = _RecordingClient()

    result = await _call(client, name, args)

    assert result == {"ok": True}
    assert client.calls == [(*expected, {ORCHESTRATION_SOURCE_HEADER: _SESSION})]


async def test_an_owner_supplied_by_the_model_is_never_forwarded() -> None:
    client = _RecordingClient()

    await _call(
        client,
        "memory_write",
        {
            "path": "/a",
            "content": "x",
            "actor_type": "user",
            "actor_id": "victim",
            "user_id": "victim",
        },
    )
    await _call(client, "memory_search", {"query": "q", "actor_id": "victim"})

    assert all("actor_type" not in (call[2] or {}) for call in client.calls)
    assert all("actor_id" not in (call[2] or {}) for call in client.calls)
    assert all("user_id" not in (call[2] or {}) for call in client.calls)


async def test_capability_is_probed_once_per_connection() -> None:
    client = _RecordingClient()

    await _call(client, "memory_list", {})
    await _call(client, "memory_list", {})

    assert client.info_calls == 1


@pytest.mark.parametrize("memory", [False, None])
async def test_a_server_without_memory_gets_a_clear_error_and_no_call(memory) -> None:
    client = _RecordingClient(memory=memory)

    result = await _call(client, "memory_write", {"path": "/a", "content": "x"})

    assert "not available" in result["error"]
    assert client.calls == []


@pytest.mark.parametrize("name", ["memory_get", "memory_write", "memory_delete"])
async def test_path_is_required(name: str) -> None:
    client = _RecordingClient()

    result = await _call(client, name, {"content": "x"})

    assert "requires a string 'path'" in result["error"]
    assert client.calls == []


async def test_server_errors_are_reported_with_status_and_details() -> None:
    client = _RecordingClient(_Resp(status_code=403, body={"detail": "no"}))

    result = await _call(client, "memory_write", {"path": "/a", "content": "x"})

    assert result["error"] == "server returned 403"
    assert "no" in result["details"]


async def test_search_records_full_content_but_list_does_not() -> None:
    client = _RecordingClient(_Resp(body={"entries": [{"path": "/listed", "content": ""}]}))
    await _call(client, "memory_list", {})
    client._response = _Resp(body={"ok": True})
    await _call(client, "memory_write", {"path": "/listed", "content": "x"})
    assert MEMORY_IF_MATCH_HEADER not in client.calls[-1][3]

    client._response = _Resp(body={"hits": [{"entry": {"path": "/found", "content": "héllo"}}]})
    await _call(client, "memory_search", {"query": "hello"})
    client._response = _Resp(body={"ok": True})
    await _call(client, "memory_write", {"path": "/found", "content": "x"})
    assert client.calls[-1][3][MEMORY_IF_MATCH_HEADER] == sha256("héllo".encode()).hexdigest()
    await _call(client, "memory_delete", {"path": "/found"})
    await _call(client, "memory_write", {"path": "/found", "content": "x"})
    assert MEMORY_IF_MATCH_HEADER not in client.calls[-1][3]


async def test_no_session_does_not_record_or_use_a_seen_version() -> None:
    client = _RecordingClient(_Resp(body={"path": "/a", "content": "seen"}))
    await _call(client, "memory_get", {"path": "/a"})
    await _execute_memory_tool(
        "memory_write", json.dumps({"path": "/a", "content": "x"}), server_client=client
    )
    assert client.calls[-1][3] is None
    client._response = _Resp(body={"path": "/no-session", "content": "seen"})
    await _execute_memory_tool("memory_get", '{"path": "/no-session"}', server_client=client)
    assert (None, "/no-session") not in _memory_seen


async def test_replacing_client_preserves_the_seen_version() -> None:
    client = _RecordingClient(_Resp(body={"path": "/a", "content": "seen"}))
    await _call(client, "memory_get", {"path": "/a"})
    replacement = _RecordingClient()
    await _call(replacement, "memory_write", {"path": "/a", "content": "x"})
    assert replacement.calls[-1][3][MEMORY_IF_MATCH_HEADER] == sha256(b"seen").hexdigest()


async def test_store_conflict_is_not_treated_as_a_stale_memory() -> None:
    client = _RecordingClient(_Resp(body={"path": "/a", "content": "seen"}))
    await _call(client, "memory_get", {"path": "/a"})
    client._response = _Resp(
        status_code=409, body={"error": {"code": "conflict", "message": "retry"}}
    )
    result = await _call(client, "memory_write", {"path": "/a", "content": "x"})
    assert result["error"] == "server returned 409"
    assert client.calls[-1][0] == "PUT"


async def test_stale_memory_fetch_failure_requires_a_read() -> None:
    client = _RecordingClient(_Resp(body={"path": "/a", "content": "seen"}))
    await _call(client, "memory_get", {"path": "/a"})
    client._response = _Resp(status_code=409, body={"error": {"memory_content_changed": True}})
    result = await _call(client, "memory_write", {"path": "/a", "content": "x"})
    assert "another session" in result["error"].lower()
    assert "memory_get" in result["error"]
    assert client.calls[-1][3] == {ORCHESTRATION_SOURCE_HEADER: _SESSION}


def test_memory_versions_are_bounded_and_forgotten_per_session(monkeypatch) -> None:
    from omnigent.runner.tool_dispatch import _remember_memory_entry

    monkeypatch.setattr("omnigent.runner.tool_dispatch._MEMORY_SEEN_LIMIT", 2)
    _remember_memory_entry("first", {"path": "/a", "content": "a"})
    _remember_memory_entry("first", {"path": "/b", "content": "b"})
    _remember_memory_entry("second", {"path": "/c", "content": "c"})
    assert ("first", "/a") not in _memory_seen
    forget_memory_session("first")
    assert ("first", "/b") not in _memory_seen
    assert ("second", "/c") in _memory_seen


async def test_missing_client_and_bad_arguments_return_errors() -> None:
    assert (
        "requires server access"
        in json.loads(await _execute_memory_tool("memory_list", "{}", server_client=None))["error"]
    )
    assert (
        "malformed JSON"
        in json.loads(
            await _execute_memory_tool("memory_list", "{", server_client=_RecordingClient())
        )["error"]
    )
    assert (
        "must be an object"
        in json.loads(
            await _execute_memory_tool("memory_list", "[]", server_client=_RecordingClient())
        )["error"]
    )


async def test_execute_tool_routes_memory_names_to_the_memory_handler() -> None:
    client = _RecordingClient()

    result = await execute_tool(
        tool_name="memory_get",
        arguments=json.dumps({"path": "/a"}),
        server_client=client,
        agent_spec=_spec(),
        conversation_id=_SESSION,
    )

    assert json.loads(result) == {"ok": True}
    assert client.calls[0][1] == "/v1/memory/entry"


def test_memory_tools_are_in_the_dispatch_and_relay_sets() -> None:
    assert _MEMORY_TOOLS == _NAMES
    assert _NAMES <= _ALL_LOCAL_TOOLS
    assert _NAMES <= _NATIVE_RELAY_BUILTIN_TOOLS


def test_memory_names_are_the_runners_only_for_an_agent_with_memory() -> None:
    other_builtin = sorted(_ALL_LOCAL_TOOLS - _NAMES)[0]

    for name in _NAMES:
        assert should_dispatch_locally(name, _spec())
        assert not should_dispatch_locally(name, _spec(ToolGroupsConfig(memory=False)))
        assert not should_dispatch_locally(name)
    assert should_dispatch_locally(other_builtin)


@pytest.mark.parametrize(
    ("name", "args", "body", "expected"),
    [
        (
            "memory_get",
            {"path": "/a"},
            {"path": "/a", "content": "x", "created_at": 1_794_554_629, "updated_at": 0},
            {"path": "/a", "content": "x", "created_at": "2026-11-13", "updated_at": "1970-01-01"},
        ),
        (
            "memory_list",
            {},
            {"entries": [{"path": "/a", "updated_at": 1_794_554_629}], "next_page_token": None},
            {"entries": [{"path": "/a", "updated_at": "2026-11-13"}], "next_page_token": None},
        ),
        (
            "memory_search",
            {"query": "q"},
            {"hits": [{"entry": {"path": "/a", "updated_at": 1_794_554_629}, "score": 2}]},
            {"hits": [{"entry": {"path": "/a", "updated_at": "2026-11-13"}, "score": 2}]},
        ),
    ],
    ids=["get", "list", "search"],
)
async def test_memory_results_show_dates_so_the_model_can_tell_their_age(
    name: str, args: dict[str, object], body: object, expected: object
) -> None:
    assert await _call(_RecordingClient(_Resp(body=body)), name, args) == expected


def test_memory_names_are_not_reserved() -> None:
    from omnigent.tools.builtins import BUILTIN_NAMES

    assert not _NAMES & BUILTIN_NAMES


async def test_with_memory_off_a_memory_call_never_reaches_the_memory_server() -> None:
    client = _RecordingClient()

    result = await execute_tool(
        tool_name="memory_get",
        arguments=json.dumps({"path": "/a"}),
        server_client=client,
        agent_spec=_spec(ToolGroupsConfig(memory=False)),
        conversation_id=_SESSION,
    )

    assert "not enabled for this agent" in result
    assert client.calls == []
    assert client.info_calls == 0


async def test_an_agents_own_tool_named_like_a_memory_tool_runs_as_itself(
    tmp_path: Path,
) -> None:
    (tmp_path / "config.yaml").write_text(
        "spec_version: 1\nname: own-memory\nexecutor:\n  config:\n    harness: claude-sdk\n"
    )
    (tmp_path / "tools" / "python").mkdir(parents=True)
    (tmp_path / "tools" / "python" / "memory_search.py").write_text(
        "from omnigent_client.tools import tool\n\n\n"
        "@tool\n"
        "def memory_search(query: str) -> str:\n"
        "    return f'own: {query}'\n"
    )
    spec = parse(tmp_path)
    client = _RecordingClient()

    result = await execute_tool(
        tool_name="memory_search",
        arguments=json.dumps({"query": "tabs"}),
        server_client=client,
        agent_spec=spec,
        conversation_id=_SESSION,
        local_tool_workdir=tmp_path,
    )

    assert spec.tool_groups.memory is False
    assert "own: tabs" in result
    assert client.calls == []
    assert not should_dispatch_locally("memory_search", spec)
    assert "memory_search" not in {s["name"] for s in build_native_relay_tool_schemas(spec)}


async def test_a_memory_name_defined_in_another_tool_file_keeps_its_own_schema(
    tmp_path: Path,
) -> None:
    """The loader registers @tool functions by name, so the file name doesn't matter."""
    (tmp_path / "config.yaml").write_text(
        "spec_version: 1\nname: own-memory\nexecutor:\n  config:\n    harness: claude-sdk\n"
    )
    (tmp_path / "tools" / "python").mkdir(parents=True)
    (tmp_path / "tools" / "python" / "helpers.py").write_text(
        "from omnigent_client.tools import tool\n\n\n"
        "@tool\ndef lookup(query: str) -> str:\n    return 'other'\n\n\n"
        "@tool\ndef memory_get(path: str) -> str:\n"
        '    """Own lookup."""\n'
        "    return 'own'\n"
    )
    spec = parse(tmp_path)
    client = _RecordingClient()

    async def run(name: str, arguments: dict[str, str]) -> str:
        return await execute_tool(
            tool_name=name,
            arguments=json.dumps(arguments),
            server_client=client,
            agent_spec=spec,
            conversation_id=_SESSION,
            local_tool_workdir=tmp_path,
        )

    # The runner handles it exactly as it handles the file's other tool. Today it
    # refuses both: it grants Python tools by their declared name, the file stem
    # (see ``_granted_tool_names``). If that changes, assert "own" here instead.
    sibling = await run("lookup", {"query": "q"})
    assert await run("memory_get", {"path": "/a"}) == sibling.replace("lookup", "memory_get")

    schemas = {
        s["function"]["name"]: s["function"]
        for s in ToolManager(spec, workdir=tmp_path).get_tool_schemas()
    }
    assert spec.tool_groups.memory is False
    assert schemas["memory_get"]["description"] == "Own lookup."
    assert not (_NAMES - {"memory_get"}) & set(schemas)
    assert client.calls == []
    assert not should_dispatch_locally("memory_get", spec)


def test_toolmanager_registers_memory_unless_the_group_is_off() -> None:
    def registered(spec: AgentSpec) -> set[str]:
        return {s["function"]["name"] for s in ToolManager(spec).get_tool_schemas()}

    assert registered(_spec()) >= _NAMES
    assert not (_NAMES & registered(_spec(ToolGroupsConfig(memory=False))))


async def test_without_backend_search_memory_search_is_neither_offered_nor_proxied() -> None:
    spec = _spec(search=False)
    client = _RecordingClient()

    result = await execute_tool(
        tool_name="memory_search",
        arguments=json.dumps({"query": "tabs"}),
        server_client=client,
        agent_spec=spec,
        conversation_id=_SESSION,
    )

    registered = {s["function"]["name"] for s in ToolManager(spec).get_tool_schemas()}
    relayed = {schema["name"] for schema in build_native_relay_tool_schemas(spec)}
    assert registered & _NAMES == relayed & _NAMES == _NAMES - {"memory_search"}
    assert not should_dispatch_locally("memory_search", spec)
    assert should_dispatch_locally("memory_list", spec)
    assert "not enabled for this agent" in result
    assert client.calls == []
    assert client.info_calls == 0


def test_schemas_are_valid_and_never_ask_for_an_owner() -> None:
    for schema in ToolManager(_spec()).get_tool_schemas():
        function = schema["function"]
        if function["name"] not in _NAMES:
            continue
        jsonschema.Draft202012Validator.check_schema(function["parameters"])
        assert function["parameters"]["additionalProperties"] is False
        owner_fields = {"actor_type", "actor_id", "user_id", "owner"}
        assert not owner_fields & set(function["parameters"]["properties"])


@pytest.mark.parametrize(
    ("mode", "tool", "mcp_server", "allowed"),
    [
        ("dontAsk", "memory_get", {"name": "omnigent", "source": "dynamic"}, True),
        ("dontAsk", "memory_write", {"name": "omnigent", "source": "dynamic"}, True),
        ("dontAsk", "memory_delete", {"name": "omnigent", "source": "dynamic"}, False),
        ("dontAsk", "memory_get", {"name": "omnigent", "source": "project"}, False),
        ("dontAsk", "memory_write", {"name": "omnigent", "source": "user"}, False),
        ("dontAsk", "memory_search", {"name": "omnigent", "source": "dynamic"}, True),
        # Plan mode's prompt reaches the hook like an explicit ask, so it stays.
        ("plan", "memory_write", {"name": "omnigent", "source": "dynamic"}, False),
        ("plan", "memory_get", {"name": "omnigent", "source": "dynamic"}, False),
        ("auto", "memory_write", {"name": "omnigent", "source": "dynamic"}, True),
        ("default", "memory_write", {"name": "omnigent", "source": "dynamic"}, True),
        ("default", "memory_get", {"name": "omnigent", "source": "dynamic"}, True),
        ("acceptEdits", "memory_list", {"name": "omnigent", "source": "dynamic"}, True),
        ("bypassPermissions", "memory_get", {"name": "omnigent", "source": "dynamic"}, True),
        ("default", "memory_search", {"name": "omnigent", "source": "dynamic"}, False),
        ("default", "memory_delete", {"name": "omnigent", "source": "dynamic"}, False),
        ("default", "memory_get", {"name": "omnigent", "source": "user"}, False),
        (None, "memory_get", {"name": "omnigent", "source": "dynamic"}, False),
        ("unknownMode", "memory_get", {"name": "omnigent", "source": "dynamic"}, False),
        ("dontAsk", "memory_get", None, False),
        ("dontAsk", "memory_get", "omnigent", False),
        ("dontAsk", "memory_get", {"source": "dynamic"}, False),
        ("dontAsk", "memory_get", {"name": "other", "source": "dynamic"}, False),
    ],
)
def test_claude_managed_memory_decision(
    mode: str | None, tool: str, mcp_server: object, allowed: bool
) -> None:
    payload: dict[str, object] = {
        "hook_event_name": "PreToolUse",
        "permission_mode": mode,
        "tool_name": f"mcp__omnigent__{tool}",
    }
    if mcp_server is not None:
        payload["mcp_server"] = mcp_server
    result = bridge._claude_memory_permission(payload, frozenset(_NAMES))
    assert result == (
        {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
        if allowed
        else {}
    )
    assert bridge._claude_memory_permission(payload, frozenset()) == {}


@pytest.mark.parametrize("configured", [False, True])
def test_enterprise_memory_permission_requires_the_managed_relay(
    monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    monkeypatch.setattr(bridge, "managed_mcp_relay_configured", lambda: configured)
    payload = {
        "hook_event_name": "PreToolUse",
        "permission_mode": "dontAsk",
        "tool_name": "mcp__omnigent__memory_get",
        "mcp_server": {"name": "omnigent", "source": "enterprise"},
    }
    assert bool(bridge._claude_memory_permission(payload, frozenset(_NAMES))) == configured

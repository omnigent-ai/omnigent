"""Guards that a refused sub-agent session is not re-fetched, and that the refusal retires."""

from __future__ import annotations

import asyncio
import dataclasses
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.entities import Conversation
from omnigent.runner import create_runner_app
from omnigent.runner._entry import _AgentSpecCache, _session_spec_resolver, _SessionSpecWorkdirs
from omnigent.runner.mcp_manager import McpSchemasResult
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.terminals import TerminalRegistry
from tests._helpers.session import bundle_files
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient

SESSION_ID = "conv_refused_child"
PARENT_AGENT_ID = "ag_parent"
STALE_NAME = "renamed_worker"
MIRROR_LABELS = {"omnigent.wrapper": "claude-code-native-ui-subagent"}
PARENT_BUNDLE = bundle_files(
    {
        "config.yaml": (
            b"spec_version: 1\nname: polly\nexecutor:\n  config:\n    harness: claude-sdk\n"
        )
    }
)


def _extractions(cache_root: Path) -> list[Path]:
    """Bundle extraction directories currently on disk under the runner's cache."""
    return sorted(cache_root.iterdir()) if cache_root.exists() else []


@pytest.mark.parametrize("second_read", ["ok", "outage"])
@pytest.mark.asyncio
async def test_refused_child_is_not_refetched_and_leaves_no_extraction(
    tmp_path: Path, second_read: str
) -> None:
    """A refused child costs one session read per request, never another bundle download.

    Uses the runner's real bundle resolver against a fake server, so the
    counts are real ``/agent/contents`` downloads and real extraction
    directories. ``outage`` fails the post-miss session read instead: the
    retryable failure must not leave its extraction behind either.

    :param second_read: Whether the session read after the miss succeeds.
    """
    requests: Counter[str] = Counter()

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/v1/sessions/{SESSION_ID}":
            requests["session"] += 1
            if second_read == "outage" and requests["session"] > 1:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "agent_id": PARENT_AGENT_ID,
                    "sub_agent_name": STALE_NAME,
                    "created_at": 0,
                    "workspace": None,
                    "labels": {},
                },
            )
        if path == f"/v1/sessions/{SESSION_ID}/agent/contents":
            requests["contents"] += 1
            return httpx.Response(200, content=PARENT_BUNDLE)
        return httpx.Response(200, json={})

    cache_root = tmp_path / "bundle-cache"
    workdirs = _SessionSpecWorkdirs()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server.test"
    ) as server:
        spec_cache = _AgentSpecCache(cache_root)
        app = create_runner_app(
            process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
            spec_resolver=_session_spec_resolver(server, spec_cache, workdirs),
            spec_workdir_cleanup=workdirs.release,
            spec_workdir_discard=workdirs.discard,
            server_client=server,
        )
        async with _runner_client(app) as client:
            first = await client.get(f"/v1/sessions/{SESSION_ID}/resources")
            assert requests["contents"] == 1
            assert _extractions(cache_root) == [], "the refused lookup kept its extraction"
            if second_read == "outage":
                assert first.status_code == 503, first.text
                assert first.json()["error"]["code"] == "internal_error"
                return
            assert first.status_code == 410, first.text
            assert first.json()["error"]["code"] == "sub_agent_unresolved"

            for _ in range(2):
                before = requests.copy()
                again = await client.get(f"/v1/sessions/{SESSION_ID}/resources")
                assert again.status_code == 410, again.text
                assert again.json()["error"]["code"] == "sub_agent_unresolved"
                assert requests["contents"] == before["contents"], "the bundle was fetched again"
                assert requests["session"] - before["session"] <= 1
                assert _extractions(cache_root) == []

            before = requests.copy()
            init = await client.post(
                "/v1/sessions",
                json={
                    "session_id": SESSION_ID,
                    "agent_id": PARENT_AGENT_ID,
                    "sub_agent_name": STALE_NAME,
                },
            )
            assert init.status_code == 410, init.text
            assert init.json()["error"] == "sub_agent_unresolved"
            assert requests["contents"] == before["contents"], "init fetched the bundle again"
            assert requests["session"] - before["session"] <= 1
            assert _extractions(cache_root) == []

            # Re-raising one stored exception would grow its traceback on every
            # request; the remembered refusal must hold no exception at all.
            refusal = app.state.session_sub_agent_refusals[SESSION_ID]
            assert not any(
                isinstance(value, BaseException) for value in dataclasses.astuple(refusal)
            )


class _MutableSnapshotServer(NullServerClient):
    """Session GETs whose name and labels the test changes between requests."""

    def __init__(self, sub_agent_name: str) -> None:
        self.sub_agent_name = sub_agent_name
        self.labels: dict[str, str] = {}

    class _Resp:
        status_code = 200

        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload
            self.text = str(payload)

        def json(self) -> dict[str, Any]:
            return self._payload

        def raise_for_status(self) -> None:
            return None

    async def get(self, url: str, **kwargs: Any) -> Any:
        del kwargs
        if url.rstrip("/").endswith(SESSION_ID):
            return self._Resp(
                {
                    "agent_id": PARENT_AGENT_ID,
                    "sub_agent_name": self.sub_agent_name,
                    "parent_session_id": "conv_parent",
                    "created_at": 0,
                    "workspace": None,
                    "labels": self.labels,
                }
            )
        return await super().get(url)


def _parent(*, declares: str | None, child_harness: str = "claude-native") -> AgentSpec:
    """The parent spec, declaring the child *declares* or no child at all."""
    return AgentSpec(
        spec_version=1,
        name="polly",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-sdk"}),
        sub_agents=(
            [
                AgentSpec(
                    spec_version=1,
                    name=declares,
                    executor=ExecutorSpec(type="omnigent", config={"harness": child_harness}),
                )
            ]
            if declares
            else []
        ),
    )


async def _turn_outcome(
    app: Any, client: httpx.AsyncClient, pm: _FakeProcessManager, revision: str
) -> str:
    """Post one user turn and return ``"failed:<code>"`` or the harness it spawned."""
    turn = await client.post(
        f"/v1/sessions/{SESSION_ID}/events",
        json={
            "type": "message",
            "role": "user",
            "agent_id": PARENT_AGENT_ID,
            "agent_revision": revision,
            "content": [{"type": "input_text", "text": "hi"}],
        },
    )
    assert turn.status_code == 202, turn.text
    spawned_before = len(pm.get_client_calls)
    for _ in range(300):
        queue = app.state.session_event_queues.get(SESSION_ID)
        while queue is not None and not queue.empty():
            event = queue.get_nowait()
            if event.get("type") == "session.status" and event.get("status") == "failed":
                return f"failed:{event['error'].get('code')}"
        if len(pm.get_client_calls) > spawned_before:
            return pm.get_client_calls[-1][1]
        await asyncio.sleep(0.01)
    raise AssertionError(f"turn never settled; spawned {pm.get_client_calls[spawned_before:]!r}")


@pytest.mark.asyncio
async def test_redeclaring_the_child_retires_the_refusal() -> None:
    """Once the bundle declares the child again, its next turn runs it, with no runner restart.

    The bundle edit reaches the runner as a new ``agent_revision`` on the turn.
    """
    parent = {"spec": _parent(declares=None)}

    async def resolve(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return parent["spec"]

    pm = _FakeProcessManager(
        _ScriptedHarnessClient(
            [
                _sse({"type": "response.created", "response": {"id": "r1"}}),
                _sse({"type": "response.completed", "response": {"id": "r1"}}),
            ]
        )
    )
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=resolve,
        server_client=_MutableSnapshotServer(STALE_NAME),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        assert await _turn_outcome(app, client, pm, "rev-1") == "failed:sub_agent_unresolved"
        parent["spec"] = _parent(declares=STALE_NAME)
        assert await _turn_outcome(app, client, pm, "rev-2") == "claude-native"


@pytest.mark.asyncio
async def test_mirror_labelled_after_a_refusal_resolves_again() -> None:
    """A native transcript mirror whose labels land after it was refused is not kept refused."""
    resolver_calls = 0

    async def resolve(agent_id: str, session_id: str | None = None) -> AgentSpec:
        nonlocal resolver_calls
        del agent_id, session_id
        resolver_calls += 1
        return _parent(declares=None)

    server = _MutableSnapshotServer("general-purpose")
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=resolve,
        server_client=server,  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        refused = await client.get(f"/v1/sessions/{SESSION_ID}/resources")
        assert refused.status_code == 410, refused.text
        server.labels = dict(MIRROR_LABELS)
        resolved = await client.get(f"/v1/sessions/{SESSION_ID}/resources")
        assert resolved.status_code == 200, resolved.text
    assert resolver_calls == 2


def _init_body(revision: str) -> dict[str, Any]:
    """The server's session-init request for the stale child at *revision*."""
    child = Conversation(
        id=SESSION_ID,
        kind="sub_agent",
        agent_id=PARENT_AGENT_ID,
        sub_agent_name=STALE_NAME,
        parent_conversation_id="conv_parent",
        runner_id="runner_test",
        created_at=0,
        updated_at=0,
        root_conversation_id="conv_parent",
    )
    return build_runner_session_init_payload(
        child, server_version="0.0.0-test", agent_revision=revision
    )


@pytest.mark.asyncio
async def test_redeclaring_the_child_lets_session_init_recover() -> None:
    """A server that only retries session init sees the re-declared child, with no turn.

    The same revision keeps refusing without fetching the bundle; the bundle
    edit's new revision on init retires the refusal.
    """
    parent = {"spec": _parent(declares=None)}
    resolver_calls = 0

    async def resolve(agent_id: str, session_id: str | None = None) -> AgentSpec:
        nonlocal resolver_calls
        del agent_id, session_id
        resolver_calls += 1
        return parent["spec"]

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=resolve,
        server_client=_MutableSnapshotServer(STALE_NAME),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        refused = await client.post("/v1/sessions", json=_init_body("rev-1"))
        assert refused.status_code == 410, refused.text
        parent["spec"] = _parent(declares=STALE_NAME, child_harness="hermes")

        still_refused = await client.post("/v1/sessions", json=_init_body("rev-1"))
        assert still_refused.status_code == 410, still_refused.text
        assert resolver_calls == 1

        recovered = await client.post("/v1/sessions", json=_init_body("rev-2"))
        assert recovered.status_code == 201, recovered.text
    assert resolver_calls == 2


class _NoMcpServers:
    """MCP manager for a bundle that declares no MCP servers."""

    async def schemas_for(self, spec: AgentSpec) -> McpSchemasResult:
        del spec
        return McpSchemasResult(schemas=[], tool_names=set(), failures={})


async def _mcp_tools_list(client: httpx.AsyncClient) -> httpx.Response:
    """List the session's MCP tools, as a harness does before its tool calls."""
    return await client.post(
        f"/v1/sessions/{SESSION_ID}/mcp/execute", json={"method": "tools/list"}
    )


DECLARED_NAME = "worker"
PARENT_WITH_CHILD_BUNDLE = bundle_files(
    {
        "config.yaml": (
            b"spec_version: 1\nname: polly\nexecutor:\n  config:\n    harness: claude-sdk\n"
            b"tools:\n  agents:\n    - worker\n"
        ),
        "agents/worker/config.yaml": (
            b"spec_version: 1\nname: worker\nexecutor:\n  config:\n    harness: hermes\n"
        ),
    }
)


@pytest.mark.parametrize(
    ("sub_agent_name", "labels"),
    [(DECLARED_NAME, {}), ("general-purpose", MIRROR_LABELS)],
    ids=["resolved-child", "mirror"],
)
@pytest.mark.asyncio
async def test_healthy_sub_agent_reuses_its_cached_spec(
    tmp_path: Path, sub_agent_name: str, labels: dict[str, str]
) -> None:
    """A resolved child and a mirror download their bundle once, however often they are read.

    Resource reads, MCP tool listing and skills lookups all reuse the cached spec.

    Guards the cached-spec check against a miss on healthy sessions, which
    would download and extract the bundle on every resource read.

    :param sub_agent_name: The session's sub-agent name.
    :param labels: The session's labels.
    """
    downloads = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal downloads
        path = request.url.path
        if path == f"/v1/sessions/{SESSION_ID}":
            return httpx.Response(
                200,
                json={
                    "agent_id": PARENT_AGENT_ID,
                    "sub_agent_name": sub_agent_name,
                    "created_at": 0,
                    "workspace": None,
                    "labels": labels,
                },
            )
        if path == f"/v1/sessions/{SESSION_ID}/agent/contents":
            downloads += 1
            return httpx.Response(200, content=PARENT_WITH_CHILD_BUNDLE)
        return httpx.Response(200, json={})

    workdirs = _SessionSpecWorkdirs()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server.test"
    ) as server:
        app = create_runner_app(
            process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
            spec_resolver=_session_spec_resolver(
                server, _AgentSpecCache(tmp_path / "bundle-cache"), workdirs
            ),
            spec_workdir_cleanup=workdirs.release,
            spec_workdir_discard=workdirs.discard,
            server_client=server,
            mcp_manager=_NoMcpServers(),  # type: ignore[arg-type]
        )
        async with _runner_client(app) as client:
            for _ in range(3):
                read = await client.get(f"/v1/sessions/{SESSION_ID}/resources")
                assert read.status_code == 200, read.text
                listed = await _mcp_tools_list(client)
                assert listed.status_code == 200, listed.text
                skill = await client.post(
                    f"/v1/sessions/{SESSION_ID}/skills/resolve", json={"name": "absent"}
                )
                assert skill.status_code == 404, skill.text
    assert downloads == 1


@pytest.mark.asyncio
async def test_parent_cached_during_an_outage_never_serves_the_refused_child(
    tmp_path: Path,
) -> None:
    """Once a child is refused, a parent cached before its name was known serves nothing.

    A metadata outage hides ``sub_agent_name``, so the first turn caches the
    parent. After recovery the next turn refuses the child. Terminal ensure,
    resource reads, skills and MCP tool listing must then refuse too, rather
    than reuse the parent or its skills, and do so without downloading the
    bundle again.
    """
    requests: Counter[str] = Counter()
    metadata_up = False

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/v1/sessions/{SESSION_ID}":
            requests["session"] += 1
            if not metadata_up:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "agent_id": PARENT_AGENT_ID,
                    "sub_agent_name": STALE_NAME,
                    "parent_session_id": "conv_parent",
                    "created_at": 0,
                    "workspace": None,
                    "labels": {},
                },
            )
        if path == f"/v1/sessions/{SESSION_ID}/agent/contents":
            requests["contents"] += 1
            return httpx.Response(200, content=PARENT_BUNDLE)
        return httpx.Response(200, json={})

    pm = _FakeProcessManager(
        _ScriptedHarnessClient(
            [
                _sse({"type": "response.created", "response": {"id": "r1"}}),
                _sse({"type": "response.completed", "response": {"id": "r1"}}),
            ]
        )
    )
    workdirs = _SessionSpecWorkdirs()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server.test"
    ) as server:
        app = create_runner_app(
            process_manager=pm,  # type: ignore[arg-type]
            spec_resolver=_session_spec_resolver(
                server, _AgentSpecCache(tmp_path / "bundle-cache"), workdirs
            ),
            spec_workdir_cleanup=workdirs.release,
            spec_workdir_discard=workdirs.discard,
            server_client=server,
            terminal_registry=TerminalRegistry(),
            mcp_manager=_NoMcpServers(),  # type: ignore[arg-type]
        )
        async with _runner_client(app) as client:
            # The outage hides the child's name, so this turn runs as the parent,
            # and the parent's skills get cached for the session.
            assert await _turn_outcome(app, client, pm, "rev-1") == "claude-sdk"
            skill = await client.post(
                f"/v1/sessions/{SESSION_ID}/skills/resolve", json={"name": "absent"}
            )
            assert skill.status_code == 404, skill.text
            metadata_up = True
            assert await _turn_outcome(app, client, pm, "rev-1") == "failed:sub_agent_unresolved"
            spawned = len(pm.get_client_calls)

            before = requests.copy()
            ensure = await client.post(
                f"/v1/sessions/{SESSION_ID}/resources/terminals",
                json={"terminal": "hermes", "session_key": "main", "ensure_native_terminal": True},
            )
            assert ensure.status_code == 410, ensure.text
            assert ensure.json()["error"]["code"] == "sub_agent_unresolved"
            read = await client.get(f"/v1/sessions/{SESSION_ID}/resources")
            assert read.status_code == 410, read.text
            skill = await client.post(
                f"/v1/sessions/{SESSION_ID}/skills/resolve", json={"name": "absent"}
            )
            assert skill.status_code == 410, f"skills came from the cached parent: {skill.text}"
            for _ in range(2):
                before_call = requests.copy()
                listed = await _mcp_tools_list(client)
                assert listed.status_code == 410, listed.text
                assert requests["session"] - before_call["session"] <= 1
            assert requests["contents"] == before["contents"], "the bundle was fetched again"
    assert len(pm.get_client_calls) == spawned, "a refused child started a harness"


@pytest.mark.asyncio
async def test_parent_skills_never_serve_a_child_named_by_session_init(tmp_path: Path) -> None:
    """Skills cached from a parent stop serving once session init names the child.

    A metadata outage caches the parent and its skills. A session init that
    names the child then fails retryably, so no turn refuses it. After
    recovery, skills must come from the child's own decision, a 410, not
    from the parent's cached catalog.
    """
    metadata_up = False

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/v1/sessions/{SESSION_ID}":
            if not metadata_up:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "agent_id": PARENT_AGENT_ID,
                    "sub_agent_name": STALE_NAME,
                    "parent_session_id": "conv_parent",
                    "created_at": 0,
                    "workspace": None,
                    "labels": {},
                },
            )
        if path == f"/v1/sessions/{SESSION_ID}/agent/contents":
            return httpx.Response(200, content=PARENT_BUNDLE)
        return httpx.Response(200, json={})

    pm = _FakeProcessManager(
        _ScriptedHarnessClient(
            [
                _sse({"type": "response.created", "response": {"id": "r1"}}),
                _sse({"type": "response.completed", "response": {"id": "r1"}}),
            ]
        )
    )
    workdirs = _SessionSpecWorkdirs()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server.test"
    ) as server:
        app = create_runner_app(
            process_manager=pm,  # type: ignore[arg-type]
            spec_resolver=_session_spec_resolver(
                server, _AgentSpecCache(tmp_path / "bundle-cache"), workdirs
            ),
            spec_workdir_cleanup=workdirs.release,
            spec_workdir_discard=workdirs.discard,
            server_client=server,
        )
        async with _runner_client(app) as client:
            assert await _turn_outcome(app, client, pm, "rev-1") == "claude-sdk"
            skill = await client.post(
                f"/v1/sessions/{SESSION_ID}/skills/resolve", json={"name": "absent"}
            )
            assert skill.status_code == 404, skill.text
            init = await client.post(
                "/v1/sessions",
                json={
                    "session_id": SESSION_ID,
                    "agent_id": PARENT_AGENT_ID,
                    "sub_agent_name": STALE_NAME,
                },
            )
            assert init.status_code == 503, init.text

            metadata_up = True
            skill = await client.post(
                f"/v1/sessions/{SESSION_ID}/skills/resolve", json={"name": "absent"}
            )
            assert skill.status_code == 410, f"skills came from the cached parent: {skill.text}"

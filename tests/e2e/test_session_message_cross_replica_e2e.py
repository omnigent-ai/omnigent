"""A lead's messages reach a worker whose host lives on another replica.

Two server replicas share one database behind an ingress that routes every
request and tunnel by its slice key, as a host-sharded deployment does. The
worker's host routes by its id, so it lives on replica B; unkeyed traffic
reaches the default replica A. The lead's host routes unkeyed
(``OMNIGENT_HOST_SLICE_KEY_ENABLED=0``), so the lead runner's message first
reaches A, which refuses it with ``wrong_replica`` and names the worker's key.
Before any message, the lead's ``sys_session_get_info`` reads the worker through A,
which lacks the worker's tunnel, and must still see its runner online. Both replicas,
both hosts, their runners and the ``openai-agents`` harness are real processes; only
the model is scripted.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import secrets
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
import yaml
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.datastructures import Headers, QueryParams
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from dev.repro_env.runtime import write_model_config
from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.testing.process_reaper import reap_leaked_omnigent_processes
from tests._helpers.host import isolated_host
from tests._helpers.live_server import find_free_port
from tests._helpers.mock_llm import captured_tool_result
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle, send_user_text
from tests.e2e.conftest import configure_mock_llm, get_mock_requests, set_fallback_mock_llm

pytestmark = [pytest.mark.timeout(240), pytest.mark.min_runner_version("0.25.0")]

_REPO = Path(__file__).resolve().parents[2]
# Replicas behind a slice-keyed ingress run host-sharded; the CLI has no switch for it.
_SHARDED_SERVER = """
import functools
import omnigent.server.app as server_app
server_app.create_app = functools.partial(server_app.create_app, host_sharded=True)
from omnigent.cli import main
main()
"""
_SLICE_KEY_QUERY_PARAM = "omnigent_slice_key"
_REQUEST_HOP_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "keep-alive",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_RESPONSE_HOP_HEADERS = _REQUEST_HOP_HEADERS - {"content-length"}
# Handshake headers the relay's own upstream connection sets.
_HANDSHAKE_HEADERS = frozenset(
    {
        "connection",
        "host",
        "sec-websocket-extensions",
        "sec-websocket-key",
        "sec-websocket-protocol",
        "sec-websocket-version",
        "upgrade",
        "user-agent",
    }
)
_DELIVERY_TIMEOUT_S = 20.0


class SliceKeyIngress:
    """Route each request and tunnel by its slice key, like a host-sharded ingress.

    The slice-key header wins, then the query parameter. A key a replica owns
    reaches it; any other key, or none, reaches the default replica. Every hop
    is recorded. Nothing is answered here except a 502 for an unreachable replica.
    """

    def __init__(
        self, replicas: dict[str, str], *, default: str, owners: dict[str, str], log: Path
    ) -> None:
        self.replicas = replicas
        self.default = default
        self.owners = owners
        self.hops: list[dict[str, Any]] = []
        self.port = find_free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self._log = log
        self._client: httpx.AsyncClient | None = None
        app = Starlette(
            routes=[
                Route(
                    "/{path:path}",
                    self._forward,
                    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                ),
                WebSocketRoute("/{path:path}", self._relay),
            ],
            lifespan=self._lifespan,
        )
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            ws="websockets-sansio",
            ws_max_size=100 * 1024 * 1024,
            ws_ping_interval=None,
            timeout_graceful_shutdown=5,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, name="ingress", daemon=True)

    def __enter__(self) -> SliceKeyIngress:
        self._thread.start()
        poll_until(lambda: self._server.started, timeout_s=15, interval_s=0.05)
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=15)

    @contextlib.asynccontextmanager
    async def _lifespan(self, app: Starlette) -> AsyncIterator[None]:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30, read=None), trust_env=False
        ) as client:
            self._client = client
            yield

    def _route(self, headers: Headers, params: QueryParams) -> tuple[str | None, str]:
        key = headers.get(OMNIGENT_SLICE_KEY_HEADER) or params.get(_SLICE_KEY_QUERY_PARAM) or None
        return key, self.owners.get(key, self.default) if key else self.default

    def _target(self, replica: str, scope: dict[str, Any], *, websocket: bool = False) -> str:
        base = self.replicas[replica]
        if websocket:
            base = "ws://" + base.removeprefix("http://")
        path = (scope.get("raw_path") or scope["path"].encode()).decode("latin-1")
        query = scope.get("query_string", b"").decode("latin-1")
        return f"{base}{path}?{query}" if query else f"{base}{path}"

    def _record(self, hop: dict[str, Any]) -> None:
        self.hops.append(hop)
        with self._log.open("a") as log:
            log.write(json.dumps(hop) + "\n")

    async def _forward(self, request: Request) -> Response:
        key, replica = self._route(request.headers, request.query_params)
        hop: dict[str, Any] = {
            "method": request.method,
            "path": request.url.path,
            "query": request.url.query,
            "key": key,
            "replica": replica,
            "source": request.headers.get(ORCHESTRATION_SOURCE_HEADER),
        }
        headers = [(k, v) for k, v in request.headers.items() if k not in _REQUEST_HOP_HEADERS]
        assert self._client is not None
        try:
            upstream = await self._client.send(
                self._client.build_request(
                    request.method,
                    self._target(replica, request.scope),
                    headers=headers,
                    content=await request.body(),
                ),
                stream=True,
            )
        except httpx.TransportError as exc:
            self._record({**hop, "status": 502, "error": type(exc).__name__})
            return Response(status_code=502)
        hop["status"] = upstream.status_code
        response_headers = {
            k: v for k, v in upstream.headers.items() if k.lower() not in _RESPONSE_HOP_HEADERS
        }
        if upstream.status_code != 400:
            self._record(hop)
            return StreamingResponse(
                upstream.aiter_raw(),
                status_code=upstream.status_code,
                headers=response_headers,
                background=BackgroundTask(upstream.aclose),
            )
        # A refusal is small JSON; record the code and the key it asks for.
        body = await upstream.aread()
        await upstream.aclose()
        self._record({**hop, **_refusal(body)})
        for decoded in ("content-encoding", "content-length"):
            response_headers.pop(decoded, None)
        return Response(body, status_code=400, headers=response_headers)

    async def _relay(self, websocket: WebSocket) -> None:
        key, replica = self._route(websocket.headers, websocket.query_params)
        hop: dict[str, Any] = {
            "method": "WEBSOCKET",
            "path": websocket.url.path,
            "key": key,
            "replica": replica,
        }
        headers = [(k, v) for k, v in websocket.headers.items() if k not in _HANDSHAKE_HEADERS]
        try:
            upstream = await connect(
                self._target(replica, websocket.scope, websocket=True),
                additional_headers=headers,
                user_agent_header=websocket.headers.get("user-agent"),
                compression=None,
                max_size=None,
                ping_interval=None,
                open_timeout=30,
            )
        except InvalidStatus as exc:
            self._record({**hop, "status": exc.response.status_code})
            if "websocket.http.response" in websocket.scope.get("extensions", {}):
                await websocket.send_denial_response(
                    Response(exc.response.body, status_code=exc.response.status_code)
                )
            else:
                await websocket.close(code=1008)
            return
        except (OSError, TimeoutError) as exc:
            self._record({**hop, "status": 502, "error": type(exc).__name__})
            await websocket.close(code=1011)
            return
        self._record({**hop, "status": 101})
        await websocket.accept()
        pumps = {
            asyncio.ensure_future(_pump_to_replica(websocket, upstream)),
            asyncio.ensure_future(_pump_to_client(upstream, websocket)),
        }
        try:
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pump in pumps:
                pump.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            await upstream.close()


async def _pump_to_replica(websocket: WebSocket, upstream: ClientConnection) -> None:
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            await upstream.close(code=_sendable_close_code(message.get("code")))
            return
        if message.get("bytes") is not None:
            await upstream.send(message["bytes"])
        elif message.get("text") is not None:
            await upstream.send(message["text"])


async def _pump_to_client(upstream: ClientConnection, websocket: WebSocket) -> None:
    with contextlib.suppress(ConnectionClosed):
        async for frame in upstream:
            if isinstance(frame, bytes):
                await websocket.send_bytes(frame)
            else:
                await websocket.send_text(frame)
    with contextlib.suppress(RuntimeError, WebSocketDisconnect):
        await websocket.close(
            code=_sendable_close_code(upstream.close_code), reason=upstream.close_reason or ""
        )


def _sendable_close_code(code: int | None) -> int:
    """Map the codes a peer may not send (none, 1005, 1006, 1015) to sendable ones."""
    if code in (None, 1005):
        return 1000
    if code in (1006, 1015):
        return 1011
    return code


def _refusal(body: bytes) -> dict[str, Any]:
    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError):
        return {}
    if not isinstance(error, dict):
        return {}
    return {"code": error.get("code"), "named_key": error.get("slice_key")}


def _create_session(
    client: httpx.Client,
    title: str,
    host_id: str,
    workspace: Path,
    mock: str,
    headers: dict[str, str],
) -> str:
    spec = {
        "name": title.lower(),
        "prompt": "Coordinate session work.",
        "spawn": True,
        "executor": {
            "harness": "openai-agents",
            "model": "gpt-4o",
            "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock}/v1"},
        },
        "skills_filter": "none",
    }
    workspace.mkdir()
    response = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
        metadata={"title": title, "host_id": host_id, "workspace": str(workspace)},
        headers=headers,
    )
    response.raise_for_status()
    return response.json()["session_id"]


def _runner_online(client: httpx.Client, session_id: str, headers: dict[str, str]) -> bool:
    runner_id = client.get(f"/v1/sessions/{session_id}", headers=headers).json().get("runner_id")
    if not runner_id:
        return False
    status = client.get(f"/v1/runners/{runner_id}/status", headers=headers)
    return status.status_code == 200 and status.json().get("online") is True


def _host_answers(client: httpx.Client, host_id: str, headers: dict[str, str]) -> bool:
    response = client.get(f"/v1/hosts/{host_id}/filesystem", params={"limit": 1}, headers=headers)
    return response.status_code == 200


def _transcript(client: httpx.Client, session_id: str, headers: dict[str, str]) -> str:
    response = client.get(
        f"/v1/sessions/{session_id}/items", params={"limit": 100}, headers=headers
    )
    response.raise_for_status()
    return json.dumps(response.json()["data"])


def _message_worker_through_lead(
    client: httpx.Client, mock: str, lead: str, worker: str, label: str, to_worker: dict[str, str]
) -> dict[str, Any]:
    """Script one lead turn that messages the worker; report what each side saw."""
    ask, sent = f"LEAD_ASK_{label}", f"LEAD_SENT_{label}"
    task, done = f"WORKER_TASK_{label}", f"WORKER_DONE_{label}"
    call_id = f"message-{label}"
    call = {
        "name": "sys_session_message",
        "arguments": json.dumps({"session_id": worker, "message": task}),
        "call_id": call_id,
    }
    tools = ["sys_session_message"]
    configure_mock_llm(mock, [{"text": done}], match=task, required_tools=tools)
    configure_mock_llm(
        mock, [{"tool_calls": [call]}, {"text": sent}], match=ask, required_tools=tools
    )
    send_user_text(client, session_id=lead, text=ask)
    poll_until(lambda: sent in _transcript(client, lead, {}), timeout_s=90)
    with contextlib.suppress(AssertionError):
        poll_until(
            lambda: done in _transcript(client, worker, to_worker),
            timeout_s=_DELIVERY_TIMEOUT_S,
        )
    worker_text = _transcript(client, worker, to_worker)
    return {
        "label": label,
        "result": captured_tool_result(get_mock_requests(mock), call_id),
        "delivered": task in worker_text,
        "replied": done in worker_text,
    }


def _read_worker_info_through_lead(
    client: httpx.Client, mock: str, lead: str, worker: str, run: str
) -> str:
    """Script one lead turn that reads the worker's info; return the tool result."""
    # Shorter than the message turns' markers, so their later turns keep their own scripts.
    ask, read = f"INFO_ASK_{run}", f"INFO_READ_{run}"
    call_id = f"info-{run}"
    call = {
        "name": "sys_session_get_info",
        "arguments": json.dumps({"session_id": worker}),
        "call_id": call_id,
    }
    configure_mock_llm(
        mock,
        [{"tool_calls": [call]}, {"text": read}],
        match=ask,
        required_tools=["sys_session_get_info"],
    )
    send_user_text(client, session_id=lead, text=ask)
    poll_until(lambda: read in _transcript(client, lead, {}), timeout_s=90)
    return captured_tool_result(get_mock_requests(mock), call_id)


def _result_field(tool_result: str, field: str) -> object:
    """One field of a session tool's result; the harness hands it back as a repr."""
    for parse in (ast.literal_eval, json.loads):
        try:
            parsed = parse(tool_result)
        except (ValueError, SyntaxError):
            continue
        return parsed.get(field) if isinstance(parsed, dict) else None
    return None


def _describe(hop: dict[str, Any], worker_host: str) -> str:
    key = "worker host's key" if hop["key"] == worker_host else hop["key"] or "no key"
    refusal = f" {hop['code']}" if hop.get("code") else ""
    return f"  {key:<17} -> replica {hop['replica'].upper()}: HTTP {hop['status']}{refusal}"


def _assert_reaped(data_dir: Path) -> None:
    _, survivors = reap_leaked_omnigent_processes(data_dir)
    assert not survivors, f"Processes survived cleanup for {data_dir}: {survivors}"


def test_unkeyed_lead_messages_reach_worker_on_another_replica(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    """Each message is refused by the lead's replica, then delivered by the worker's.

    First the lead reads the worker's info through replica A and must see its runner online.
    """
    mock = isolated_mock_llm_server_url
    config = tmp_path / "config"
    write_model_config(config, mock, "claude-sonnet-4-20250514", "gpt-4o")
    # Keep the suite's private harness root so these hosts never sweep a shared one.
    allowed = {"PATH", "LANG", "TMPDIR", "OMNIGENT_HARNESS_TMP_PARENT"}
    base_env = {k: v for k, v in os.environ.items() if k in allowed}
    env = {
        "OMNIGENT_FEATURES": "sibling_sessions",
        "OMNIGENT_DISABLE_CATALOG_LOOKUP": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
        "OMNIGENT_AUTH_PROVIDER": "header",
        "OMNIGENT_LOCAL_SINGLE_USER": "1",
    }
    server_env = {**env, "OMNIGENT_CONFIG_HOME": str(config)}
    lead_host, worker_host = uuid.uuid4().hex, uuid.uuid4().hex
    to_lead: dict[str, str] = {}
    to_worker = {OMNIGENT_SLICE_KEY_HEADER: worker_host}
    run = uuid.uuid4().hex[:12]
    with ExitStack() as resources:
        # Replicas of one deployment share their store, artifacts and runner token.
        token = secrets.token_urlsafe(32)
        replica_a = resources.enter_context(
            server_runner(
                tmp_path / "a",
                server_cwd=_REPO,
                server_bootstrap=_SHARDED_SERVER,
                server_env=server_env,
                base_env=base_env,
                binding_token=token,
            )
        )
        replica_b = resources.enter_context(
            server_runner(
                tmp_path / "b",
                server_cwd=_REPO,
                server_bootstrap=_SHARDED_SERVER,
                server_env=server_env,
                base_env=base_env,
                binding_token=token,
                database_uri=replica_a.database_uri,
                artifact_location=replica_a.artifact_location,
            )
        )
        ingress = resources.enter_context(
            SliceKeyIngress(
                {"a": replica_a.base_url, "b": replica_b.base_url},
                default="a",
                owners={worker_host: "b"},
                log=tmp_path / "ingress.jsonl",
            )
        )
        client = resources.enter_context(
            httpx.Client(
                base_url=ingress.url,
                headers={"x-omnigent-background-session-titles": "off"},
                timeout=60,
                trust_env=False,
            )
        )
        for name, host_id, slice_key_setting in (
            ("lead", lead_host, "0"),
            ("worker", worker_host, "1"),
        ):
            root = tmp_path / f"{name}-host"
            # isolated_host's data dir, which the host's runners inherit.
            resources.callback(_assert_reaped, root / "home" / ".omnigent")
            host = resources.enter_context(
                isolated_host(
                    root,
                    ingress.url,
                    env={**env, "OMNIGENT_HOST_SLICE_KEY_ENABLED": slice_key_setting},
                    base_env=base_env,
                    config={"runner": {"idle_timeout_s": 0}},
                    host_id=host_id,
                    name=f"{name}-host",
                )
            )
            host.wait_online(client, timeout=60)
        # Each tunnel serves through its own replica; the worker's only by its key.
        poll_until(lambda: _host_answers(client, lead_host, to_lead), timeout_s=60)
        poll_until(lambda: _host_answers(client, worker_host, to_worker), timeout_s=60)
        lead = _create_session(client, "Lead", lead_host, tmp_path / "lead-ws", mock, to_lead)
        worker = _create_session(
            client, "Worker", worker_host, tmp_path / "worker-ws", mock, to_worker
        )
        poll_until(lambda: _runner_online(client, lead, to_lead), timeout_s=60)
        poll_until(lambda: _runner_online(client, worker, to_worker), timeout_s=60)
        set_fallback_mock_llm(mock, key="_policy_llm_", text='{"action":"allow","reason":""}')
        # No message has cached the worker's host yet, so this read stays unkeyed.
        worker_info = _read_worker_info_through_lead(client, mock, lead, worker, run)
        tunnel_on_a = _runner_online(client, worker, to_lead)
        # The second message starts with the worker's host cached by the lead's runner.
        # Equal-length labels let the mock pick each turn's own script.
        outcomes = [
            _message_worker_through_lead(client, mock, lead, worker, label, to_worker)
            for label in (f"1_{run}", f"2_{run}")
        ]
        info_reads = [
            hop["replica"]
            for hop in ingress.hops
            if hop["method"] == "GET"
            and hop["path"] == f"/v1/sessions/{worker}"
            and "include_live_status=true" in hop["query"]
        ]
        attempts = [
            hop
            for hop in ingress.hops
            if hop["method"] == "POST"
            and hop["path"] == f"/v1/sessions/{worker}/events"
            and hop["source"] == lead
        ]
    route = "\n".join(_describe(hop, worker_host) for hop in attempts)
    first = attempts[0] if attempts else {"key": "(no request)"}
    # Unkeyed is the opt-out under test; the lead's own host key would also reach A.
    assert (first["key"], first.get("replica"), first.get("code"), first.get("named_key")) == (
        None,
        "a",
        "wrong_replica",
        worker_host,
    ), f"The lead's first message was not sent unkeyed and refused by replica A:\n{route}"
    assert (info_reads, tunnel_on_a) == (["a"], False), (
        f"The lead's info read did not reach replica A without the worker's tunnel: "
        f"read on {info_reads}, tunnel on A: {tunnel_on_a}"
    )
    failures = []
    if _result_field(worker_info, "runner_online") is not True:
        failures.append(
            f"the lead's sys_session_get_info did not see the worker's runner online: "
            f"{worker_info}"
        )
    for outcome in outcomes:
        if _result_field(outcome["result"], "queued") is not True:
            failures.append(
                f"message {outcome['label']}: the lead's sys_session_message returned "
                f"{outcome['result']}"
            )
        if not outcome["delivered"]:
            failures.append(
                f"message {outcome['label']}: the worker never received it "
                f"within {_DELIVERY_TIMEOUT_S:g}s"
            )
        elif not outcome["replied"]:
            failures.append(f"message {outcome['label']}: the worker never answered it")
    if failures:
        pytest.fail(
            "\n".join([*failures, "The lead's message requests through the ingress:", route]),
            pytrace=False,
        )

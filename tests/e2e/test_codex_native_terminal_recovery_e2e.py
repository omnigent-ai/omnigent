"""Real Codex/tmux recovery against an isolated local model endpoint.

Use empty CODEX_HOME and OMNIGENT_CONFIG_HOME.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent._wrapper_labels import (
    CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
    CODEX_NATIVE_WRAPPER_VALUE,
    UI_MODE_LABEL_KEY,
    UI_MODE_TERMINAL_VALUE,
    WRAPPER_LABEL_KEY,
)
from omnigent.harnesses.codex_native.bridge import bridge_dir_for_bridge_id, read_bridge_state
from omnigent.harnesses.codex_native.main import _materialize_codex_agent_spec
from tests._helpers.operator_agents import post_operator_session
from tests._helpers.session import bundle_files, send_user_text
from tests.e2e.conftest import configure_mock_llm, release_mock_gate
from tests.e2e.test_host_codex_native_e2e import _poll_for_assistant_marker

_SYSTEM_CODEX_CONFIG = Path("/etc/codex/managed_config.toml")
pytestmark = [
    pytest.mark.skipif(
        shutil.which("codex") is None or shutil.which("tmux") is None,
        reason="requires real Codex and tmux binaries",
    ),
    pytest.mark.skipif(
        _SYSTEM_CODEX_CONFIG.exists() and bool(_SYSTEM_CODEX_CONFIG.read_text().strip()),
        reason="requires isolated Codex system config to keep model requests local",
    ),
]


def _wait_for(check: Callable[[], Any], description: str, timeout: float = 60.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {description}")


def _app_server_pid(listen_url: str) -> int:
    output = subprocess.run(
        ["ps", "-ww", "-eo", "pid=,ppid=,args="],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout
    processes = {
        int(pid): int(ppid)
        for pid, ppid, args in (line.split(maxsplit=2) for line in output.splitlines())
        if listen_url in args and "app-server" in args
    }
    # npm's Node launcher passes the same arguments to the native child.
    matches = [pid for pid in processes if pid not in processes.values()]
    assert len(matches) == 1, f"Expected one app-server, found PIDs {matches}"
    return matches[0]


def _tmux(socket: str, *args: str) -> str:
    return subprocess.run(
        ["tmux", "-S", socket, "-f", os.devnull, *args],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout.strip()


def _wait_for_pane_text(socket: str, text: str) -> None:
    try:
        _wait_for(
            lambda: text in _tmux(socket, "capture-pane", "-p", "-S", "-1000"),
            f"replacement TUI to display {text!r}",
        )
    except AssertionError as exc:
        pane = _tmux(socket, "capture-pane", "-p", "-S", "-1000")
        raise AssertionError(f"{exc}\nLast pane contents:\n{pane}") from exc


@pytest.mark.timeout(240)
@pytest.mark.parametrize(
    (
        "first_entrypoint",
        "rotate_session",
        "rotation_command",
        "gate_admission",
        "spawn_native_child",
    ),
    [
        pytest.param("terminal", False, None, False, False, id="terminal"),
        pytest.param("web", False, None, False, False, id="web"),
        pytest.param("terminal", True, "/new", False, False, id="terminal-rotate"),
        pytest.param("web", True, "/new", False, False, id="web-rotate"),
        pytest.param("terminal", True, "/clear", False, False, id="terminal-clear"),
        pytest.param("web", True, "/clear", False, False, id="web-clear"),
        pytest.param("terminal", True, "/new", True, False, id="terminal-pending-new"),
        pytest.param("terminal", True, "/clear", True, False, id="terminal-pending-clear"),
        pytest.param("web", False, None, False, True, id="native-child"),
    ],
)
def test_fresh_codex_terminal_prices_its_first_turn_from_an_observed_zero(
    tmp_path: Path,
    first_entrypoint: str,
    rotate_session: bool,
    rotation_command: str | None,
    gate_admission: bool,
    spawn_native_child: bool,
    record_property,
) -> None:
    """Real runner admission and the first native hook publish before model work."""
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id
    from omnigent.harnesses.codex_native.app_server import client_for_transport
    from omnigent.harnesses.codex_native.bridge import codex_terminal_interactive
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests._helpers.operator_agents import operator_agent_store
    from tests._helpers.server_runner import server_runner
    from tests.e2e._codex_loopback_resume import clean_codex_env
    from tests.e2e.test_codex_gateway_stale_bearer_e2e import (
        FRESH_TOKEN,
        _FakeGateway,
        _FakeGatewayHandler,
        _sse_text_response,
    )

    request_contexts = []
    request_details = []
    session_id = None
    store = None
    stack = None
    bridge_dir = None
    main_thread_id = None
    spawn_sent = threading.Event()
    spawn_prompt = "Use the native spawn_agent tool to start one fresh child and finish."

    def current_context(target_session_id: str | None = None):
        target_session_id = target_session_id or session_id
        assert store is not None and session_id is not None
        assert target_session_id is not None
        with store._session("test_observe_initial_native_pricing") as database:
            return database.scalar(
                select(SqlConversationMetadata.launch_pricing_context_id).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == target_session_id,
                )
            )

    class ObserveBeforeResponse(_FakeGatewayHandler):
        def _observe_request(self, body: bytes) -> None:
            payload = json.loads(body)
            target_session_id = session_id
            observed_bridge = (
                read_bridge_state(bridge_dir)
                if gate_admission and bridge_dir is not None
                else None
            )
            if observed_bridge is not None and observed_bridge.thread_id == (
                payload.get("client_metadata") or {}
            ).get("thread_id"):
                target_session_id = observed_bridge.session_id
            native_thread_id = (payload.get("client_metadata") or {}).get("thread_id")
            if spawn_native_child and native_thread_id and native_thread_id != main_thread_id:
                children = store.list_conversations(
                    kind="sub_agent", parent_conversation_id=session_id, limit=100
                ).data
                matches = [
                    child.id
                    for child in children
                    if child.labels.get(CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY)
                    == native_thread_id
                ]
                target_session_id = matches[0] if len(matches) == 1 else None
            context_id = (
                current_context(target_session_id) if target_session_id is not None else None
            )
            request_details.append(
                {
                    "context_id": context_id,
                    "observed_session_id": target_session_id,
                    "observed_bridge_thread_id": observed_bridge.thread_id
                    if observed_bridge
                    else None,
                    "path": self.path,
                    "generate": payload.get("generate"),
                    "model": payload.get("model"),
                    "prompt_cache_key": payload.get("prompt_cache_key"),
                    "native_session_id": self.headers.get("session_id"),
                    "native_conversation_id": self.headers.get("conversation_id"),
                    "native_thread_id": (payload.get("client_metadata") or {}).get("thread_id"),
                    "originator": self.headers.get("originator"),
                    "client_metadata_keys": sorted(payload.get("client_metadata") or {}),
                    "response_format": (payload.get("text") or {}).get("format"),
                    "keys": sorted(payload),
                    "has_turn_prompt": (
                        f"Reply with a greeting for {first_entrypoint} turn" in body.decode()
                    ),
                }
            )

        def do_POST(self) -> None:
            if not spawn_native_child:
                super().do_POST()
                return
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self._observe_request(body)
            auth = self.headers.get("Authorization", "")
            self.server.auth_headers_seen.append(auth)
            assert auth == f"Bearer {FRESH_TOKEN}"
            payload = json.loads(body)
            if (
                (payload.get("client_metadata") or {}).get("thread_id") == main_thread_id
                and spawn_prompt in body.decode()
                and not spawn_sent.is_set()
            ):
                candidates = []
                for tool in payload.get("tools", []):
                    namespace = tool.get("name") if tool.get("type") == "namespace" else None
                    definitions = tool.get("tools", []) if namespace else [tool]
                    for definition in definitions:
                        if definition.get("name") == "spawn_agent":
                            candidates.append((namespace, definition))
                assert len(candidates) == 1, payload.get("tools")
                namespace, definition = candidates[0]
                assert "fork_context" in definition["parameters"]["properties"]
                call = {
                    "type": "function_call",
                    "id": "fc-native-pricing-child",
                    "call_id": "native-pricing-child",
                    "name": definition["name"],
                    "arguments": json.dumps(
                        {"message": "Reply with a greeting.", "fork_context": False}
                    ),
                }
                if namespace:
                    call["namespace"] = namespace
                spawn_sent.set()
                record_property(
                    "native_child_spawn_tool",
                    json.dumps({"name": definition["name"], "namespace": namespace}),
                )
                self._send(200, "text/event-stream", _sse_text_response("", native_items=[call]))
                return
            self._send(200, "text/event-stream", _sse_text_response("gateway says hello"))

    gateway = _FakeGateway()
    gateway.RequestHandlerClass = ObserveBeforeResponse
    thread = threading.Thread(target=gateway.serve_forever, daemon=True)
    thread.start()
    try:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        source_home = tmp_path / "source-codex-home"
        source_home.mkdir()
        (source_home / "config.toml").write_text(
            "analytics.enabled=false\nfeedback.enabled=false\nfeatures.plugins=false\n"
            'otel.metrics_exporter="none"\ncheck_for_update_on_startup=false\n'
            + ("features.multi_agent=true\n" if spawn_native_child else "")
        )
        config_home = tmp_path / "config"
        config_home.mkdir()
        provider = {
            "kind": "key",
            "default": True,
            "openai": {
                "base_url": gateway.host + "/v1",
                "api_key": FRESH_TOKEN,
                "pricing": {"input_per_million": 7, "output_per_million": 11},
            },
        }
        config_path = config_home / "config.yaml"
        config_path.write_text(yaml.safe_dump({"providers": {"first-native": provider}}))
        environment = {
            "CODEX_HOME": str(source_home),
            "OMNIGENT_CONFIG_HOME": str(config_home),
            "OMNIGENT_LAUNCH_PRICING_CONTEXTS": "1",
            "OPENAI_API_KEY": FRESH_TOKEN,
            "OPENAI_BASE_URL": gateway.host + "/v1",
            "OMNIGENT_LOG_LEVEL": "DEBUG",
            "OMNIGENT_HARNESS_STDERR_ENABLED": "1",
        }
        admission_gate = tmp_path / "session-admission"
        admission_gate.mkdir()
        server_bootstrap = None
        if gate_admission:
            server_bootstrap = f"""
import asyncio
from pathlib import Path
import omnigent.server.app as server_app

gate = Path({str(admission_gate)!r})
original_create_app = server_app.create_app

class SessionAdmissionGate:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope['type'] == 'http' and scope['method'] == 'POST'
                and scope['path'] == '/v1/sessions' and (gate / 'armed').exists()):
            (gate / 'entered').touch()
            while not (gate / 'release').exists():
                await asyncio.sleep(0.01)
        await self.app(scope, receive, send)

def create_app(*args, **kwargs):
    app = original_create_app(*args, **kwargs)
    app.add_middleware(SessionAdmissionGate)
    return app

server_app.create_app = create_app
from omnigent.cli import main
main()
"""
        with server_runner(
            tmp_path / "stack",
            workspace=workspace,
            base_env=clean_codex_env(tmp_path),
            server_env=environment,
            server_bootstrap=server_bootstrap,
        ) as stack:
            stack.start_runner(env=environment)
            store = SqlAlchemyConversationStore(stack.database_uri)
            with (
                operator_agent_store(stack.base_url, stack.database_uri, stack.artifact_location),
                httpx.Client(base_url=stack.base_url, timeout=60, trust_env=False) as client,
            ):
                spec = yaml.safe_load(
                    _materialize_codex_agent_spec(tmp_path, model="mock-model").read_text()
                )
                spec["name"] = f"first-native-{uuid.uuid4().hex[:8]}"
                spec["spawn"] = False
                spec["os_env"]["cwd"] = str(workspace)
                created = post_operator_session(
                    client.post,
                    "/v1/sessions",
                    bundle_files({"codex-native-ui.yaml": yaml.safe_dump(spec).encode()}),
                    metadata={
                        "workspace": str(workspace),
                        "labels": {
                            WRAPPER_LABEL_KEY: CODEX_NATIVE_WRAPPER_VALUE,
                            UI_MODE_LABEL_KEY: UI_MODE_TERMINAL_VALUE,
                        },
                    },
                )
                assert created.is_success, created.text
                session_id = created.json()["session_id"]
                bound = client.patch(
                    f"/v1/sessions/{session_id}", json={"runner_id": stack.runner_id}
                )
                assert bound.is_success, bound.text
                terminal = client.post(
                    f"/v1/sessions/{session_id}/resources/terminals",
                    json={
                        "terminal": "codex",
                        "session_key": "main",
                        "ensure_native_terminal": True,
                    },
                )
                assert terminal.status_code == 200, terminal.text
                bridge_dir = (
                    stack.runner_home
                    / ".omnigent"
                    / "codex-native"
                    / bridge_dir_for_bridge_id(session_id).name
                )
                state = _wait_for(lambda: read_bridge_state(bridge_dir), "fresh TUI thread")
                main_thread_id = state.thread_id
                record_property("native_first_thread_id", state.thread_id)
                assert current_context() is None, "a thread ID must not fabricate a zero baseline"
                original_pid = _app_server_pid(state.socket_path)
                metadata = terminal.json()["metadata"]
                hooks = json.loads((Path(state.codex_home) / "hooks.json").read_text())
                assert "PreModelRequest" in hooks["hooks"]

                async def list_hooks():
                    observer = client_for_transport(
                        state.socket_path, client_name="native-pricing-inspection"
                    )
                    await observer.connect()
                    try:
                        return await observer.request("hooks/list", {"cwds": [str(workspace)]})
                    finally:
                        await observer.close()

                record_property(
                    "native_first_registered_hooks", json.dumps(asyncio.run(list_hooks()))
                )
                if first_entrypoint == "terminal":
                    _wait_for(
                        lambda: codex_terminal_interactive(
                            bridge_dir,
                            _tmux(metadata["tmux_socket"], "capture-pane", "-p", "-S", "-1000"),
                        ),
                        "interactive native composer",
                    )
                observations = []

                def submit(entrypoint: str, prompt: str, target_session_id: str) -> None:
                    if entrypoint == "terminal":
                        _tmux(
                            metadata["tmux_socket"],
                            "send-keys",
                            "-t",
                            metadata["tmux_target"],
                            "-l",
                            prompt,
                        )
                        _wait_for_pane_text(metadata["tmux_socket"], prompt)
                        _tmux(
                            metadata["tmux_socket"],
                            "send-keys",
                            "-t",
                            metadata["tmux_target"],
                            "Enter",
                        )
                    else:
                        send_user_text(client, session_id=target_session_id, text=prompt)

                def accounted(expected):
                    conversation = store.get_conversation(session_id)
                    usage = conversation.session_usage if conversation is not None else None
                    return usage if usage and usage.get("input_tokens") == expected else None

                for turn in (1, 2):
                    prompt = f"Reply with a greeting for {first_entrypoint} turn {turn}"
                    entrypoint = first_entrypoint if turn == 1 else "web"
                    submit(entrypoint, prompt, session_id)
                    try:
                        usage = _wait_for(
                            lambda expected=turn: accounted(expected),
                            f"native turn {turn} accounting",
                        )
                    except AssertionError:
                        with contextlib.suppress(subprocess.SubprocessError, OSError):
                            record_property(
                                "native_first_failure_pane",
                                _tmux(
                                    metadata["tmux_socket"], "capture-pane", "-p", "-S", "-1000"
                                ),
                            )
                        raise
                    record_property(f"native_first_usage_after_turn_{turn}", json.dumps(usage))
                    assert usage["output_tokens"] == turn
                    assert usage["total_cost_usd"] == pytest.approx(turn * 0.000018)
                    record_property(
                        f"native_first_pane_after_turn_{turn}",
                        _tmux(metadata["tmux_socket"], "capture-pane", "-p", "-S", "-1000"),
                    )
                    _wait_for(
                        lambda: (s := read_bridge_state(bridge_dir)) and s.active_turn_id is None,
                        f"native turn {turn} completion",
                    )
                    assert _app_server_pid(state.socket_path) == original_pid
                    observations.append({"turn": turn, "entrypoint": entrypoint, "usage": usage})
                    provider["openai"]["pricing"] = {
                        "input_per_million": 70,
                        "output_per_million": 110,
                    }
                    config_path.write_text(
                        yaml.safe_dump({"providers": {"first-native": provider}})
                    )
                _poll_for_assistant_marker(
                    client, session_id=session_id, marker="gateway says hello", timeout=60
                )
                _wait_for_pane_text(metadata["tmux_socket"], "gateway says hello")
                context_id = current_context()
                primary_requests = [
                    item for item in request_details if item["native_thread_id"] == state.thread_id
                ]
                request_contexts = [item["context_id"] for item in primary_requests]
                assert context_id is not None and request_contexts
                assert set(request_contexts) == {context_id}, "publish before the model request"
                assert len(primary_requests) == 2
                assert all(item["model"] == "mock-model" for item in primary_requests)
                assert set(gateway.auth_headers_seen) == {f"Bearer {FRESH_TOKEN}"}
                assert store.launch_pricing is not None
                record = store.launch_pricing.get(session_id, context_id)
                assert record is not None
                artifact = json.loads(
                    LocalArtifactStore(str(stack.artifact_location)).get(record.artifact_key)
                )
                assert artifact["baseline"] == {
                    "input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 0,
                    "cache_creation_input_tokens": 0,
                }
                assert artifact["identity"]["provider_name"] == "first-native"
                assert artifact["identity"]["rates"]["input_per_million"] == 7
                record_property("native_fresh_tui_ledger_verified", "true")
                record_property("native_first_entrypoint", first_entrypoint)
                record_property("native_first_request_contexts", json.dumps(request_contexts))
                record_property("native_first_request_details", json.dumps(request_details))
                record_property("native_first_primary_model", "mock-model")
                record_property("native_fresh_tui_observations", json.dumps(observations))
                if spawn_native_child:
                    submit("web", spawn_prompt, session_id)

                    def priced_child():
                        children = store.list_conversations(
                            kind="sub_agent", parent_conversation_id=session_id, limit=100
                        ).data
                        matches = [
                            child
                            for child in children
                            if child.labels.get(CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY)
                            and child.session_usage
                            and child.session_usage.get("input_tokens") == 1
                        ]
                        return matches[0] if len(matches) == 1 else None

                    child = _wait_for(priced_child, "actual native child first-turn accounting")
                    child_thread_id = child.labels[CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY]
                    assert child_thread_id != state.thread_id and child.id != session_id
                    assert child.runner_id == stack.runner_id
                    assert child.agent_id == store.get_conversation(session_id).agent_id
                    assert child.session_usage["output_tokens"] == 1
                    assert child.session_usage["total_cost_usd"] == pytest.approx(0.000018)
                    child_context = current_context(child.id)
                    assert child_context is not None and child_context != context_id
                    child_requests = [
                        row
                        for row in request_details
                        if row["native_thread_id"] == child_thread_id
                    ]
                    assert len(child_requests) == 1
                    assert child_requests[0]["observed_session_id"] == child.id
                    assert child_requests[0]["context_id"] == child_context
                    assert store.launch_pricing.get(session_id, child_context) is None
                    assert store.launch_pricing.get(child.id, context_id) is None
                    child_record = store.launch_pricing.get(child.id, child_context)
                    assert child_record is not None
                    child_artifact = json.loads(
                        LocalArtifactStore(str(stack.artifact_location)).get(
                            child_record.artifact_key
                        )
                    )
                    assert child_artifact["baseline"] == artifact["baseline"]
                    assert child_artifact["identity"] == artifact["identity"]

                    def parent_settled():
                        parent_requests = [
                            row
                            for row in request_details
                            if row["native_thread_id"] == state.thread_id
                        ]
                        current = read_bridge_state(bridge_dir)
                        own = accounted(len(parent_requests))
                        return own if own and current and current.active_turn_id is None else None

                    own = _wait_for(parent_settled, "native parent accounting after delegation")
                    assert own["input_tokens"] >= 4
                    assert own["output_tokens"] == own["input_tokens"]
                    assert own["total_cost_usd"] == pytest.approx(own["input_tokens"] * 0.000018)
                    assert current_context() == context_id
                    assert _app_server_pid(state.socket_path) == original_pid
                    record_property("native_child_session_id", child.id)
                    record_property("native_child_thread_id", child_thread_id)
                    record_property("native_child_context_id", child_context)
                    record_property("native_child_usage", json.dumps(child.session_usage))
                    record_property("native_child_parent_usage", json.dumps(own))
                    record_property("native_child_requests", json.dumps(child_requests))
                    record_property("native_child_actual_ledger_verified", "true")
                if rotate_session:
                    original_session_id = session_id
                    original_context_id = context_id
                    _wait_for(
                        lambda: codex_terminal_interactive(
                            bridge_dir,
                            _tmux(metadata["tmux_socket"], "capture-pane", "-p", "-S", "-1000"),
                        ),
                        "native composer before session reset",
                    )
                    assert rotation_command in {"/new", "/clear"}
                    pending_witness = "Native pricing waiting for session admission: thread="
                    if gate_admission:
                        (admission_gate / "armed").touch()
                    try:
                        submit("terminal", rotation_command, original_session_id)
                        if gate_admission:
                            _wait_for(
                                lambda: (admission_gate / "entered").exists(),
                                "replacement creation to enter admission barrier",
                            )
                            assert current_context() == original_context_id
                            submit(
                                first_entrypoint,
                                f"Reply with a greeting for {first_entrypoint} turn 3",
                                original_session_id,
                            )
                            pending_thread_id = _wait_for(
                                lambda: next(
                                    (
                                        line.split(pending_witness, 1)[1].split()[0]
                                        for log in stack.root.rglob("*.log")
                                        for line in log.read_text(errors="replace").splitlines()
                                        if pending_witness in line
                                    ),
                                    None,
                                ),
                                "first model hook to wait for actual session admission",
                            )
                            assert pending_thread_id != state.thread_id
                            assert read_bridge_state(bridge_dir).session_id == original_session_id
                            requests_before_admission = [
                                item
                                for item in request_details
                                if item["native_thread_id"] == pending_thread_id
                            ]
                            assert not requests_before_admission
                            record_property(
                                "native_rotation_pre_admission_request_details",
                                json.dumps(request_details),
                            )
                            assert current_context() == original_context_id
                    finally:
                        if gate_admission:
                            (admission_gate / "release").touch()
                    rotated = _wait_for(
                        lambda: (
                            (current := read_bridge_state(bridge_dir))
                            and current.session_id != original_session_id
                            and current.thread_id != state.thread_id
                            and current
                        ),
                        "replacement session and native thread",
                    )
                    session_id = rotated.session_id
                    assert rotated.socket_path == state.socket_path
                    if gate_admission:
                        assert rotated.thread_id == pending_thread_id
                        assert any(
                            pending_witness + rotated.thread_id in log.read_text(errors="replace")
                            for log in stack.root.rglob("*.log")
                        )
                        record_property("native_rotation_admission_gate_verified", "true")
                        record_property(
                            "native_rotation_pending_witness", pending_witness + rotated.thread_id
                        )
                        record_property(
                            "native_rotation_requests_before_admission",
                            len(requests_before_admission),
                        )
                    else:
                        assert current_context() is None
                        submit(
                            first_entrypoint,
                            f"Reply with a greeting for {first_entrypoint} turn 3",
                            session_id,
                        )
                    usage = _wait_for(
                        lambda: accounted(1), "replacement session first-turn pricing"
                    )
                    assert usage["output_tokens"] == 1
                    assert usage["total_cost_usd"] == pytest.approx(0.000018)
                    context_id = current_context()
                    assert context_id is not None and context_id != original_context_id
                    primary = [
                        item
                        for item in request_details
                        if item["native_thread_id"] == rotated.thread_id
                    ]
                    assert len(primary) == 1 and primary[0]["model"] == "mock-model"
                    assert primary[0]["context_id"] == context_id
                    if gate_admission:
                        assert primary[0]["observed_session_id"] == rotated.session_id
                        assert primary[0]["observed_bridge_thread_id"] == rotated.thread_id
                    original = store.get_conversation(original_session_id)
                    assert original is not None and original.session_usage is not None
                    assert original.session_usage["input_tokens"] == 2
                    assert original.session_usage["output_tokens"] == 2
                    assert original.session_usage["total_cost_usd"] == pytest.approx(0.000036)
                    assert store.launch_pricing.get(session_id, original_context_id) is None
                    assert store.launch_pricing.get(original_session_id, context_id) is None
                    record = store.launch_pricing.get(session_id, context_id)
                    assert record is not None
                    artifact = json.loads(
                        LocalArtifactStore(str(stack.artifact_location)).get(record.artifact_key)
                    )
                    assert artifact["baseline"] == {
                        "input_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "output_tokens": 0,
                        "cache_creation_input_tokens": 0,
                    }
                    assert artifact["identity"]["provider_name"] == "first-native"
                    assert artifact["identity"]["rates"]["input_per_million"] == 7
                    assert _app_server_pid(rotated.socket_path) == original_pid
                    _wait_for_pane_text(metadata["tmux_socket"], "gateway says hello")
                    witness = (
                        "Native clear pricing witness: observed creation for thread="
                        + rotated.thread_id
                    )
                    assert any(
                        witness in log.read_text(errors="replace")
                        for log in stack.root.rglob("*.log")
                    )
                    record_property("native_rotation_creation_witness", witness)
                    record_property("native_rotation_command", rotation_command)
                    record_property("native_rotation_first_entrypoint", first_entrypoint)
                    record_property("native_rotation_session_id", session_id)
                    record_property("native_rotation_original_session_id", original_session_id)
                    record_property("native_rotation_thread_id", rotated.thread_id)
                    record_property("native_rotation_context_id", context_id)
                    record_property("native_rotation_usage", json.dumps(usage))
                    record_property("native_rotation_request_details", json.dumps(request_details))
                    record_property("native_rotation_tui_ledger_verified", "true")
    except Exception:
        if stack is not None:
            record_property("native_first_stack_logs", stack.log_tail())
            for log in stack.root.rglob("*.log"):
                lines = log.read_text(errors="replace").splitlines()
                selected = [
                    line
                    for line in lines
                    if any(
                        value in line.lower()
                        for value in (
                            "pricing",
                            "hook",
                            "terminal",
                            "thread",
                            "error",
                            "forwarder",
                        )
                    )
                ]
                if selected:
                    record_property(
                        "native_first_hook_log_" + str(log.relative_to(stack.root)),
                        "\n".join(selected[-160:]),
                    )
        record_property("native_first_request_contexts", json.dumps(request_contexts))
        record_property("native_first_request_details", json.dumps(request_details))
        raise
    finally:
        gateway.shutdown()
        gateway.server_close()
        thread.join(timeout=5)


def test_codex_terminal_recovery_preserves_inflight_turn(
    http_client: httpx.Client,
    live_runner_id: str,
    mock_llm_server_url: str | None,
    tmp_path: Path,
) -> None:
    """A lost remote TUI cannot interrupt its backend's ongoing model request."""
    if mock_llm_server_url is None:
        pytest.skip("requires the local mock model endpoint")
    model = f"mock-codex-recovery-{uuid.uuid4().hex[:8]}"
    spec = yaml.safe_load(_materialize_codex_agent_spec(tmp_path, model=model).read_text())
    spec["name"] = f"codex-recovery-{uuid.uuid4().hex[:8]}"
    spec["executor"]["auth"] = {
        "type": "api_key",
        "api_key": "mock-key",
        "base_url": f"{mock_llm_server_url}/v1",
    }
    spec["spawn"] = False
    spec["os_env"]["cwd"] = str(tmp_path)
    payload = bundle_files({"codex-native-ui.yaml": yaml.safe_dump(spec).encode()})

    create = post_operator_session(
        http_client.post,
        "/v1/sessions",
        payload,
        metadata={
            "workspace": str(tmp_path),
            "labels": {
                WRAPPER_LABEL_KEY: CODEX_NATIVE_WRAPPER_VALUE,
                UI_MODE_LABEL_KEY: UI_MODE_TERMINAL_VALUE,
            },
        },
    )
    assert create.is_success, create.text
    session_id = create.json()["session_id"]
    binding = http_client.patch(f"/v1/sessions/{session_id}", json={"runner_id": live_runner_id})
    assert binding.is_success, binding.text
    bridge_dir = bridge_dir_for_bridge_id(session_id)
    terminal_url = f"/v1/sessions/{session_id}/resources/terminals"
    evidence: list[dict[str, Any]] = []

    def ensure_terminal() -> dict[str, Any]:
        response = http_client.post(
            terminal_url,
            json={"terminal": "codex", "session_key": "main", "ensure_native_terminal": True},
            timeout=60,
        )
        assert response.status_code == 200, response.text[:1000]
        return response.json()

    def terminal_gone() -> bool:
        response = http_client.get(f"{terminal_url}/terminal_codex_main", timeout=10)
        assert response.status_code in (200, 404), response.text[:1000]
        return response.status_code == 404

    try:
        terminal = ensure_terminal()
        state = _wait_for(lambda: read_bridge_state(bridge_dir), "Codex thread creation")
        original_pid = _app_server_pid(state.socket_path)
        original_thread = state.thread_id
        print(f"E2E started: app_server_pid={original_pid}, thread={original_thread}", flush=True)

        # Persist the thread before testing recovery.
        marker = f"READY_{uuid.uuid4().hex}"
        configure_mock_llm(mock_llm_server_url, [{"text": marker}], key=model)
        send_user_text(http_client, session_id=session_id, text="Reply with the ready marker")
        _poll_for_assistant_marker(http_client, session_id=session_id, marker=marker, timeout=60)
        previous_reply = marker

        for failure in ("tui_exit", "tmux_server_loss"):
            marker = f"RECOVERED_{uuid.uuid4().hex}"
            prompt = f"Recovery probe {failure}"
            # Codex also generates titles on this model; only the recovery
            # prompt may consume the gated response.
            configure_mock_llm(
                mock_llm_server_url, [{"text": marker, "block": True}], match=prompt
            )
            send_user_text(http_client, session_id=session_id, text=prompt)
            _wait_for(
                lambda: httpx.get(
                    f"{mock_llm_server_url}/gate/pending", timeout=5, trust_env=False
                ).json()["pending"],
                "in-flight Codex model request",
            )
            state = _wait_for(
                lambda: s if (s := read_bridge_state(bridge_dir)) and s.active_turn_id else None,
                "active Codex turn id",
            )
            active_turn = state.active_turn_id
            socket = terminal["metadata"]["tmux_socket"]
            target = terminal["metadata"]["tmux_target"]
            pane_pid = int(_tmux(socket, "list-panes", "-t", target, "-F", "#{pane_pid}"))
            print(f"E2E injecting {failure}: pane_pid={pane_pid}, turn={active_turn}", flush=True)
            if failure == "tui_exit":
                os.kill(pane_pid, signal.SIGTERM)
            else:
                _tmux(socket, "kill-server")
            _wait_for(terminal_gone, "terminal resource eviction")
            assert _app_server_pid(state.socket_path) == original_pid

            terminal = ensure_terminal()
            recovered = read_bridge_state(bridge_dir)
            assert recovered is not None
            assert _app_server_pid(recovered.socket_path) == original_pid
            assert recovered.thread_id == original_thread
            assert recovered.active_turn_id == active_turn
            assert terminal["metadata"]["tmux_socket"] != socket
            assert (
                _tmux(terminal["metadata"]["tmux_socket"], "list-panes", "-F", "#{pane_dead}")
                == "0"
            )
            _wait_for_pane_text(terminal["metadata"]["tmux_socket"], previous_reply)
            recovered = read_bridge_state(bridge_dir)
            assert recovered is not None and recovered.active_turn_id == active_turn

            release_mock_gate(mock_llm_server_url)
            _poll_for_assistant_marker(
                http_client, session_id=session_id, marker=marker, timeout=60
            )
            _wait_for_pane_text(terminal["metadata"]["tmux_socket"], marker)
            previous_reply = marker
            items = http_client.get(
                f"/v1/sessions/{session_id}/items", params={"limit": 100}
            ).json()
            replies = [item for item in items["data"] if marker in json.dumps(item)]
            assert len(replies) == 1, "The existing forwarder must publish exactly one reply"
            requests = httpx.get(
                f"{mock_llm_server_url}/mock/requests",
                params={"key": model},
                timeout=5,
                trust_env=False,
            ).json()
            probe_requests = [
                request
                for request in requests["requests"]
                if request["input"][-1].get("role") == "user"
                and request["input"][-1].get("content") == [{"type": "input_text", "text": prompt}]
            ]
            assert len(probe_requests) == 1, "Recovery must not replay the model request"
            evidence.append(
                {
                    "failure": failure,
                    "app_server_pid": original_pid,
                    "thread_id": original_thread,
                    "turn_id": active_turn,
                    "reply": marker,
                }
            )
            print(
                f"E2E recovered {failure}: same backend/thread/turn, one forwarded reply",
                flush=True,
            )
        (tmp_path / "recovery-evidence.json").write_text(json.dumps(evidence, indent=2))
    finally:
        log_dir = Path(os.environ["OMNIGENT_DATA_DIR"]) / "logs"
        if log_dir.exists():
            shutil.copytree(log_dir, tmp_path / "logs", dirs_exist_ok=True)
        transcript = http_client.get(f"/v1/sessions/{session_id}/items", params={"limit": 100})
        (tmp_path / "transcript.json").write_text(transcript.text)
        captured = httpx.get(f"{mock_llm_server_url}/mock/requests", timeout=5, trust_env=False)
        (tmp_path / "model-requests.json").write_text(captured.text)
        release_mock_gate(mock_llm_server_url)
        http_client.delete(f"/v1/sessions/{session_id}", timeout=30)

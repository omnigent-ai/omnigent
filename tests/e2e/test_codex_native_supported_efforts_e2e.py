"""Real Codex turns honor model capabilities through the server and runner.

Only Responses replies are mocked. The installed Codex binary supplies the
catalog, runs its app-server and TUI, and sends the recorded HTTP requests.
Set ``OMNIGENT_TEST_CODEX_STANDARD_MODEL`` to change the low..xhigh model,
``OMNIGENT_TEST_CODEX_EXTENDED_MODEL`` for max/ultra, and
``OMNIGENT_TEST_CODEX_SWITCH_MODEL`` for a different default effort.
All replies stay on the local mock server, including with these overrides.
Run with ``uv run --no-sync pytest tests/e2e/test_codex_native_supported_efforts_e2e.py -v -s``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import time
import tomllib
import traceback
import uuid
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.codex_native.app_server import client_for_transport
from omnigent.harnesses.codex_native.bridge import (
    CodexNativeBridgeState,
    read_bridge_state,
    read_bridge_state_result,
)
from tests._helpers.live_server import terminate_process
from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import ServerRunner, server_runner

# Keep capability roles explicit: substituting a model must preserve the assertions.
_STANDARD_MODEL = os.environ.get("OMNIGENT_TEST_CODEX_STANDARD_MODEL", "gpt-5.5")
_EXTENDED_MODEL = os.environ.get("OMNIGENT_TEST_CODEX_EXTENDED_MODEL", "gpt-6-sol")
_SWITCH_MODEL = os.environ.get("OMNIGENT_TEST_CODEX_SWITCH_MODEL", "gpt-5.6-sol")

_REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("codex_effort_rig", [30], indirect=True)
def test_terminal_only_work_survives_runner_inactivity(codex_effort_rig: _Rig) -> None:
    """A real native turn pins a runner until it settles, without a web message."""
    rig = codex_effort_rig
    with _session(rig, _STANDARD_MODEL, "medium") as session:
        _assert_turn(rig, session, _STANDARD_MODEL, "medium", terminal=True)
        terminate_process(rig.stack.runner)
        rig.stack.runner = None
        rig.stack.start_runner(cwd=_REPO_ROOT, env=rig.runner_env)
        session.ensure_terminal(rig)
        runner_log = max((rig.stack.runner_home / ".omnigent/logs/runner").glob("*.log"))
        assert "Runner session initialization started" not in runner_log.read_text()
        marker = f"TERMINAL_ONLY_{uuid.uuid4().hex}"
        _json(rig.model.post("/mock/reset"))
        _json(
            rig.model.post(
                "/mock/configure",
                json={"key": _STANDARD_MODEL, "responses": [{"text": marker, "block": True}] * 12},
            )
        )
        before = len(_json(rig.model.get("/mock/requests"))["requests"])
        session.tmux("send-keys", "-l", f"Reply with {marker}")
        time.sleep(0.5)
        session.tmux("send-keys", "Enter")
        deadline = time.monotonic() + 20
        next_submit = time.monotonic() + 1
        submits_remaining = 10
        while time.monotonic() < deadline:
            state = read_bridge_state(session.bridge)
            requests = _json(rig.model.get("/mock/requests"))["requests"][before:]
            own = [
                request
                for request in requests
                if state is not None and request.get("prompt_cache_key") == state.thread_id
            ]
            snapshot = _json(rig.api.get(f"/v1/sessions/{session.id}"))
            if own and snapshot.get("status") == "running":
                break
            sent = any(marker in json.dumps(request.get("input")) for request in requests)
            # The TUI can drop Enter while it is still classifying a paste.
            if not sent and submits_remaining and next_submit <= time.monotonic() < deadline:
                session.tmux("send-keys", "Enter")
                submits_remaining -= 1
                next_submit = time.monotonic() + 1
            time.sleep(0.2)
        else:
            pytest.fail(
                "Terminal input did not reach the mock provider.\n"
                f"{session.tmux('capture-pane', '-p')}"
            )
        assert len(own) == 1
        assert state is not None
        assert rig.stack.runner is not None
        held_at = time.monotonic()
        try:
            # Do not send runner requests or keep a terminal WebSocket attached here.
            while time.monotonic() - held_at < 36:
                assert rig.stack.runner.poll() is None, rig.stack.log_tail()
                time.sleep(0.25)
            held_seconds = time.monotonic() - held_at
            (rig.stack.root / "held-terminal.txt").write_text(session.tmux("capture-pane", "-p"))
            while _json(rig.model.post("/gate/release"))["released"]:
                pass
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                items = _json(
                    rig.api.get(f"/v1/sessions/{session.id}/items", params={"limit": 100})
                )["data"]
                replies = [
                    item
                    for item in items
                    if item.get("role") == "assistant"
                    and marker in json.dumps(item.get("content"))
                ]
                state = read_bridge_state(session.bridge)
                snapshot = _json(rig.api.get(f"/v1/sessions/{session.id}"))
                if replies and snapshot.get("status") == "idle":
                    break
                time.sleep(0.2)
            else:
                pytest.fail(f"Terminal turn did not settle.\n{rig.stack.log_tail()}")
            assert len(replies) == 1
            assert len([item for item in items if item.get("role") == "user"]) == 2
            return_code = rig.stack.runner.wait(timeout=50)
            assert return_code == 0, rig.stack.log_tail()
            log = runner_log.read_text()
            assert "idle timeout reached" in log, log[-4000:]
            assert "Runner session initialization started" not in log
            (rig.stack.root / "terminal-only-evidence.json").write_text(
                json.dumps(
                    {
                        "held_seconds": held_seconds,
                        "idle_timeout_s": 30,
                        "requests": own,
                        "reply_count": len(replies),
                        "runner_exit": return_code,
                    },
                    indent=2,
                )
            )
        finally:
            while _json(rig.model.post("/gate/release"))["released"]:
                pass


pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.timeout(240),
    pytest.mark.skipif(
        shutil.which("codex") is None or shutil.which("tmux") is None,
        reason="requires real Codex and tmux binaries",
    ),
]


def _json(response: httpx.Response) -> Any:
    response.raise_for_status()
    return response.json()


@dataclass(frozen=True)
class _FreshTerminalSample:
    ordinal: int
    bridge_read_status: str
    bridge_errno: int | None
    thread_present: bool
    session_matches: bool
    mock_read_status: str
    total: int | None = None
    key_present: int | None = None
    nonempty_string: int | None = None
    matching: int | None = None


def _fresh_terminal_sample(
    model: httpx.Client, bridge: Path, session_id: str, ordinal: int
) -> tuple[CodexNativeBridgeState | None, _FreshTerminalSample]:
    """Keep raw ledger data and failures out of the polling frame."""
    result = state = response = payload = requests = current = linked = None
    errors: list[BaseException] = []
    seen: set[int] = set()
    bridge_status, bridge_errno = "error", None
    thread_present = session_matches = False
    mock_status = "bridge_error"
    total = key_present = nonempty_string = matching = None
    try:
        try:
            result = read_bridge_state_result(bridge)
            if result.status not in {
                "ready",
                "missing",
                "not_file",
                "unreadable",
                "invalid_encoding",
                "invalid_json",
                "invalid_state",
            }:
                raise ValueError
            bridge_status = result.status
            bridge_errno = result.os_errno if type(result.os_errno) is int else None
            state = result.state
            thread_present = bool(state is not None and state.thread_id)
            session_matches = bool(state is not None and state.session_id == session_id)
            mock_status = "transport_error"
            response = model.get("/mock/requests")
            mock_status = "http_error"
            response.raise_for_status()
            mock_status = "decode_error"
            payload = response.json()
            mock_status = "invalid_response"
            if isinstance(payload, dict) and isinstance(payload.get("requests"), list):
                requests = payload["requests"]
                mock_status = "invalid_entry"
                if all(isinstance(request, dict) for request in requests):
                    total = len(requests)
                    key_present = sum("prompt_cache_key" in request for request in requests)
                    nonempty_string = sum(
                        isinstance(request.get("prompt_cache_key"), str)
                        and bool(request.get("prompt_cache_key"))
                        for request in requests
                    )
                    matching = sum(
                        1
                        for request in requests
                        if state is not None and request.get("prompt_cache_key") == state.thread_id
                    )
                    mock_status = "ready"
        except BaseException as error:
            if isinstance(error, KeyboardInterrupt):
                mock_status = "interrupted"
            elif isinstance(error, SystemExit):
                mock_status = "system_exit"
            errors.append(error)
            while errors:
                current = errors.pop()
                if id(current) in seen:
                    continue
                seen.add(id(current))
                for linked in (current.__cause__, current.__context__):
                    if linked is not None:
                        errors.append(linked)
                if isinstance(current, BaseExceptionGroup):
                    errors.extend(current.exceptions)
                traceback.clear_frames(current.__traceback__)
                current.__traceback__ = current.__cause__ = current.__context__ = None
        return (
            state if mock_status == "ready" and matching == 1 else None,
            _FreshTerminalSample(
                ordinal,
                bridge_status,
                bridge_errno,
                thread_present,
                session_matches,
                mock_status,
                total,
                key_present,
                nonempty_string,
                matching,
            ),
        )
    finally:
        # Tracebacks can outlive both successful and failed samples under --showlocals.
        model = bridge = session_id = None
        result = state = response = payload = requests = current = linked = None
        errors.clear()


def _wait_for_fresh_terminal_request(
    model: httpx.Client, session: _Session
) -> CodexNativeBridgeState:
    samples: deque[_FreshTerminalSample] = deque(maxlen=8)
    omitted = ordinal = matching = resubmits = 0
    state = None
    try:
        deadline = time.monotonic() + 20
        next_submit = time.monotonic() + 1
        while time.monotonic() < deadline:
            ordinal += 1
            state, sample = _fresh_terminal_sample(model, session.bridge, session.id, ordinal)
            if len(samples) == 8:
                omitted += 1
            samples.append(sample)
            if sample.mock_read_status == "interrupted":
                raise KeyboardInterrupt from None
            if sample.mock_read_status == "system_exit":
                raise SystemExit(1) from None
            assert sample.mock_read_status == "ready", (tuple(samples), omitted)
            matching = sample.matching
            if matching:
                break
            # A busy TUI can read Enter in the same batch as the typed prompt and insert it as
            # a pasted newline instead of submitting; press Enter again until a request arrives.
            if sample.total == 0 and resubmits < 10 and time.monotonic() >= next_submit:
                session.tmux("send-keys", "Enter")
                resubmits += 1
                next_submit = time.monotonic() + 1
            time.sleep(0.1)
        assert matching == 1, (
            "Passive samples; input acceptance unknown",
            tuple(samples),
            "omitted",
            omitted,
            "Enter resubmissions",
            resubmits,
        )
        return state
    finally:
        model = session = state = None


@dataclass
class _Rig:
    stack: ServerRunner
    api: httpx.Client
    model: httpx.Client
    source_home: Path
    catalog: dict[str, Any]
    runner_env: dict[str, str]

    def capabilities(self, model: str) -> set[str]:
        row = next((row for row in self.catalog["models"] if row["slug"] == model), None)
        if row is None:
            if any(
                os.environ.get(name) == model
                for name in (
                    "OMNIGENT_TEST_CODEX_STANDARD_MODEL",
                    "OMNIGENT_TEST_CODEX_EXTENDED_MODEL",
                    "OMNIGENT_TEST_CODEX_SWITCH_MODEL",
                )
            ):
                pytest.fail(
                    f"Configured test model {model!r} is absent from the installed Codex catalog"
                )
            pytest.skip(f"installed Codex does not advertise {model}")
        return {level["effort"] for level in row["supported_reasoning_levels"]}


@pytest.fixture(scope="module")
def codex_effort_rig(
    tmp_path_factory: pytest.TempPathFactory,
    mock_llm_server_url: str,
    request: pytest.FixtureRequest,
) -> Iterator[_Rig]:
    """Own a real server, runner, and private Codex home without ambient credentials."""
    root = tmp_path_factory.mktemp("codex-supported-efforts")
    source = root / "codex-source"
    config = root / "config"
    source.mkdir()
    config.mkdir()
    (config / "config.yaml").write_text(
        json.dumps(
            {
                "runner": {"idle_timeout_s": getattr(request, "param", 0)},
                "providers": {
                    "effort-test": {
                        "kind": "key",
                        "default": ["openai"],
                        "openai": {
                            "base_url": f"{mock_llm_server_url}/v1",
                            "api_key": "mock-key",
                            "wire_api": "responses",
                            "models": {"default": _STANDARD_MODEL},
                        },
                    }
                },
            }
        )
    )
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    env = {
        "OMNIGENT_CONFIG_HOME": str(config),
        "CODEX_HOME": str(source),
        "TERM": "xterm-256color",
    }
    catalog = json.loads(
        subprocess.run(
            ["codex", "debug", "models", "--bundled"],
            env={**base_env, **env, "HOME": str(root)},
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        ).stdout
    )
    (root / "bundled-catalog.json").write_text(json.dumps(catalog, indent=2))
    version = subprocess.check_output(["codex", "--version"], text=True).strip()
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=_REPO_ROOT, text=True)
    print(f"Real harness: {version}; checkout: {revision.strip()}; evidence: {root}", flush=True)
    with (
        server_runner(root, base_env=base_env, server_env=env, server_cwd=_REPO_ROOT) as stack,
        httpx.Client(base_url=stack.base_url, timeout=30, trust_env=False) as api,
        httpx.Client(base_url=mock_llm_server_url, timeout=10, trust_env=False) as model,
    ):
        stack.start_runner(cwd=_REPO_ROOT, env=env)
        yield _Rig(stack, api, model, source, catalog, env)


@dataclass
class _Session:
    id: str
    bridge: Path
    terminal: dict[str, Any]

    def ensure_terminal(self, rig: _Rig) -> None:
        self.terminal = _json(
            rig.api.post(
                f"/v1/sessions/{self.id}/resources/terminals",
                json={"terminal": "codex", "session_key": "main", "ensure_native_terminal": True},
                timeout=90,
            )
        )
        deadline = time.monotonic() + 60
        pane = ""
        while time.monotonic() < deadline:
            pane = self.tmux("capture-pane", "-p")
            # Ultra uses a double chevron; the final composer follows earlier user turns.
            composers = [
                line.lstrip()[1:].strip()
                for line in pane.splitlines()
                if line.lstrip().startswith(("›", "»"))
            ]
            disabled = {"Input disabled.", "Shutting down...", "Answer the questions to continue."}
            if read_bridge_state(self.bridge) and composers and composers[-1] not in disabled:
                return
            time.sleep(0.2)
        pytest.fail(f"Codex terminal never became interactive.\n{pane}\n{rig.stack.log_tail()}")

    def tmux(self, *args: str) -> str:
        metadata = self.terminal["metadata"]
        return subprocess.run(
            [
                "tmux",
                "-S",
                metadata["tmux_socket"],
                args[0],
                "-t",
                metadata["tmux_target"],
                *args[1:],
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout


@contextmanager
def _session(rig: _Rig, model: str, effort: str, *, inherited: bool = False) -> Iterator[_Session]:
    source_effort = effort if inherited else "medium"
    source_config = f'model = "{model}"\nmodel_reasoning_effort = "{source_effort}"\n'
    # Record the user's choice to keep the model instead of accepting an upgrade.
    migrations = {
        row["slug"]: row["upgrade"]["model"]
        for row in rig.catalog["models"]
        if isinstance(row.get("upgrade"), dict) and row["upgrade"].get("model")
    }
    source_config += "\n[notice.model_migrations]\n" + "".join(
        f"{json.dumps(old)} = {json.dumps(new)}\n" for old, new in migrations.items()
    )
    (rig.source_home / "config.toml").write_text(source_config)
    metadata: dict[str, Any] = {"workspace": str(rig.stack.workspace)}
    if not inherited:
        metadata["reasoning_effort"] = effort
    created = create_native_session(
        rig.api, rig.stack.base_url, harness="codex", model=model, metadata=metadata
    )
    session_id = created["session_id"]
    bridge_id = hashlib.sha256(session_id.encode()).hexdigest()[:32]
    bridge = rig.stack.runner_home / ".omnigent" / "codex-native" / bridge_id
    try:
        _json(rig.api.patch(f"/v1/sessions/{session_id}", json={"runner_id": rig.stack.runner_id}))
        session = _Session(session_id, bridge, {})
        session.ensure_terminal(rig)
        yield session
        assert (rig.source_home / "config.toml").read_text() == source_config
    finally:
        # The transcript is diagnostic only; deleting the session must still happen.
        with suppress(httpx.HTTPError, OSError):
            transcript = rig.api.get(f"/v1/sessions/{session_id}/items", params={"limit": 100})
            (rig.stack.root / f"{session_id}-transcript.json").write_text(transcript.text)
        rig.api.delete(f"/v1/sessions/{session_id}")


async def _native_settings(session: _Session, model: str) -> dict[str, Any]:
    state = read_bridge_state(session.bridge)
    assert state is not None
    client = client_for_transport(state.socket_path, client_name="effort-e2e-observer")
    await client.connect()
    try:
        cursor = None
        while True:
            response = await client.request(
                "model/list", {"includeHidden": True, "cursor": cursor, "limit": 100}
            )
            result = response["result"]
            for row in result["data"]:
                if model in (row.get("id"), row.get("model")):
                    thread = await client.request(
                        "thread/read", {"threadId": state.thread_id, "includeTurns": False}
                    )
                    return {"model": row, "thread": thread["result"]["thread"]}
            cursor = result.get("nextCursor")
            assert cursor, f"Real Codex model/list did not advertise {model}"
    finally:
        await client.close()


def _assert_turn(
    rig: _Rig, session: _Session, model: str, expected: str, *, terminal: bool = False
) -> None:
    marker = f"EFFORT_OK_{uuid.uuid4().hex}"
    prompt = f"Reply with {marker}"
    # Background title requests share the prompt; they must not exhaust the turn's reply.
    _json(
        rig.model.post("/mock/configure", json={"key": marker, "responses": [], "match": marker})
    )
    _json(rig.model.post("/mock/set_fallback", json={"key": marker, "text": marker}))
    before = len(_json(rig.model.get("/mock/requests"))["requests"])
    if terminal:
        metadata = session.terminal["metadata"]
        subprocess.run(
            [
                "tmux",
                "-S",
                metadata["tmux_socket"],
                "send-keys",
                "-t",
                metadata["tmux_target"],
                "-l",
                "--",
                prompt,
            ],
            check=True,
            timeout=10,
        )
        # Let Codex finish classifying the burst as pasted text before Enter.
        time.sleep(0.3)
        session.tmux("send-keys", "Enter")
        # A slow TUI can still be absorbing the paste when Enter lands, which drops
        # the submit; resend it until the turn's request reaches the model.
        for _ in range(10):
            time.sleep(1)
            sent = _json(rig.model.get("/mock/requests"))["requests"][before:]
            if any(marker in json.dumps(request) for request in sent):
                break
            session.tmux("send-keys", "Enter")
    else:
        _json(
            rig.api.post(
                f"/v1/sessions/{session.id}/events",
                json={
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": prompt}]},
                },
            )
        )
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        items = _json(rig.api.get(f"/v1/sessions/{session.id}/items", params={"limit": 100}))[
            "data"
        ]
        snapshot = _json(rig.api.get(f"/v1/sessions/{session.id}"))
        assert snapshot.get("status") != "failed", snapshot.get("status_error")
        state = read_bridge_state(session.bridge)
        replied = any(
            item.get("role") == "assistant" and marker in json.dumps(item.get("content"))
            for item in items
        )
        if replied and state is not None and state.active_turn_id is None:
            break
        time.sleep(0.2)
    else:
        pytest.fail(
            f"No completed Codex reply.\n{session.tmux('capture-pane', '-p')}\n"
            f"{rig.stack.log_tail()}"
        )
    requests = _json(rig.model.get("/mock/requests"))["requests"][before:]
    requests = [request for request in requests if marker in json.dumps(request.get("input"))]
    (rig.stack.root / f"{marker}-all-requests.json").write_text(json.dumps(requests, indent=2))
    assert state is not None
    # Codex's background title threads echo the same prompt but can use another model.
    # Select the user thread by identity, leaving model and effort assertions unfiltered.
    background_requests = sum(
        request.get("prompt_cache_key") != state.thread_id for request in requests
    )
    requests = [
        request for request in requests if request.get("prompt_cache_key") == state.thread_id
    ]
    (rig.stack.root / f"{marker}-requests.json").write_text(json.dumps(requests, indent=2))
    assert requests, "The real Codex process must send a Responses request for this turn"
    assert {request["model"] for request in requests} == {model}
    efforts = [request.get("reasoning", {}).get("effort") for request in requests]
    settings = asyncio.run(_native_settings(session, model))
    thread = settings["thread"]
    if "reasoningEffort" in thread:
        native_effort = thread["reasoningEffort"]
        effort_source = "thread/read"
    else:
        # Older Codex exposes this setting in its rollout instead of thread/read.
        contexts = [
            row["payload"]
            for line in Path(thread["path"]).read_text().splitlines()
            if (row := json.loads(line)).get("type") == "turn_context"
        ]
        assert contexts, "Codex must persist the completed turn's context"
        native_effort = contexts[-1]["effort"]
        effort_source = "rollout"
    state = read_bridge_state(session.bridge)
    assert state is not None
    config = tomllib.loads((Path(state.codex_home) / "config.toml").read_text())
    evidence = {
        "thread_id": state.thread_id,
        "background_requests": background_requests,
        "model": model,
        "expected": expected,
        "wire_efforts": efforts,
        "config_effort": config.get("model_reasoning_effort"),
        "native_effort": native_effort,
        "native_effort_source": effort_source,
        "advertised": settings["model"]["supportedReasoningEfforts"],
    }
    (rig.stack.root / f"{marker}.json").write_text(json.dumps(evidence, indent=2))
    print(json.dumps(evidence), flush=True)
    # Codex preserves ultra internally but serializes it as max on Responses.
    assert set(efforts) == {"max" if expected == "ultra" else expected}, evidence
    assert config.get("model_reasoning_effort") == expected, evidence
    assert native_effort == expected, evidence
    assert expected in {
        level["reasoningEffort"] for level in settings["model"]["supportedReasoningEfforts"]
    }, evidence
    deadline = time.monotonic() + 10
    while snapshot.get("reasoning_effort") != expected and time.monotonic() < deadline:
        time.sleep(0.2)
        snapshot = _json(rig.api.get(f"/v1/sessions/{session.id}"))
    assert snapshot.get("reasoning_effort") == expected, snapshot


@pytest.mark.parametrize("entry_point", ["launch", "inherited", "existing"])
@pytest.mark.parametrize(
    ("model", "requested", "expected"),
    [
        (_STANDARD_MODEL, "minimal", "low"),
        (_STANDARD_MODEL, "max", "xhigh"),
        (_SWITCH_MODEL, "minimal", "low"),
    ],
)
def test_codex_clamps_unsupported_effort(
    codex_effort_rig: _Rig, entry_point: str, model: str, requested: str, expected: str
) -> None:
    """Fresh and existing native sessions send only the model's advertised efforts."""
    rig = codex_effort_rig
    offered = rig.capabilities(model)
    assert requested not in offered and expected in offered, offered
    # The picker must be corrected even when clamping leaves the native effort unchanged.
    initial = expected if entry_point == "existing" else requested
    with _session(rig, model, initial, inherited=entry_point == "inherited") as session:
        if entry_point == "existing":
            _assert_turn(rig, session, model, expected)
            _json(
                rig.api.patch(f"/v1/sessions/{session.id}", json={"reasoning_effort": requested})
            )
        # Launch goes through the TUI so turn-dispatch clamping cannot mask a launch bug.
        _assert_turn(rig, session, model, expected, terminal=entry_point != "existing")


@pytest.mark.parametrize(
    ("model", "effort"),
    [(_STANDARD_MODEL, "xhigh"), (_EXTENDED_MODEL, "max"), (_EXTENDED_MODEL, "ultra")],
)
def test_codex_preserves_supported_effort(codex_effort_rig: _Rig, model: str, effort: str) -> None:
    """Supported high levels survive both launch and subsequent settings changes."""
    rig = codex_effort_rig
    assert effort in rig.capabilities(model)
    with _session(rig, model, effort) as session:
        _assert_turn(rig, session, model, effort, terminal=True)
        _json(rig.api.patch(f"/v1/sessions/{session.id}", json={"reasoning_effort": effort}))
        _assert_turn(rig, session, model, effort)


def test_codex_model_switch_clamps_inherited_effort(codex_effort_rig: _Rig) -> None:
    """Changing only the model revalidates the existing session's supported max effort."""
    rig = codex_effort_rig
    assert "max" in rig.capabilities(_EXTENDED_MODEL)
    assert "max" not in rig.capabilities(_STANDARD_MODEL)
    with _session(rig, _EXTENDED_MODEL, "max") as session:
        _assert_turn(rig, session, _EXTENDED_MODEL, "max")
        _json(
            rig.api.patch(f"/v1/sessions/{session.id}", json={"model_override": _STANDARD_MODEL})
        )
        _assert_turn(rig, session, _STANDARD_MODEL, "xhigh")


@pytest.mark.parametrize("main_turn_first", [True, False], ids=["after_main_turn", "side_first"])
def test_codex_side_chat_uses_switched_model_and_effort(
    codex_effort_rig: _Rig, main_turn_first: bool
) -> None:
    """A /side fork opened after a model and effort switch sends the parent's new settings."""
    rig = codex_effort_rig
    assert "max" in rig.capabilities(_EXTENDED_MODEL)
    assert "max" not in rig.capabilities(_STANDARD_MODEL)
    with _session(rig, _STANDARD_MODEL, "high") as session:
        _assert_turn(rig, session, _STANDARD_MODEL, "high")
        _json(
            rig.api.patch(
                f"/v1/sessions/{session.id}",
                json={"model_override": _EXTENDED_MODEL, "reasoning_effort": "max"},
            )
        )
        if main_turn_first:
            _assert_turn(rig, session, _EXTENDED_MODEL, "max")

        # Longer than the turn markers, which the fork's inherited history also contains.
        marker = f"SIDE_CHAT_REPLY_OK_{uuid.uuid4().hex}"
        _json(
            rig.model.post(
                "/mock/configure", json={"key": marker, "responses": [], "match": marker}
            )
        )
        _json(rig.model.post("/mock/set_fallback", json={"key": marker, "text": marker}))
        before = len(_json(rig.model.get("/mock/requests"))["requests"])
        rig.api.post(
            f"/v1/sessions/{session.id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"/side Reply with {marker}"}],
                },
            },
        ).raise_for_status()
        deadline = time.monotonic() + 90
        side_requests: list[dict[str, Any]] = []
        replied = False
        while time.monotonic() < deadline and not (side_requests and replied):
            requests = _json(rig.model.get("/mock/requests"))["requests"][before:]
            side_requests = [
                request for request in requests if marker in json.dumps(request.get("input"))
            ]
            children = _json(rig.api.get(f"/v1/sessions/{session.id}/child_sessions"))["data"]
            replied = any(
                item.get("role") == "assistant" and marker in json.dumps(item.get("content"))
                for child in children
                for item in _json(
                    rig.api.get(f"/v1/sessions/{child['id']}/items", params={"limit": 100})
                )["data"]
            )
            time.sleep(0.5)
        observed = [
            (request.get("model"), request.get("reasoning", {}).get("effort"))
            for request in side_requests
        ]
        assert side_requests, f"The side fork never reached the model.\n{rig.stack.log_tail()}"
        assert set(observed) == {(_EXTENDED_MODEL, "max")}, observed
        assert replied, f"The side chat never showed its reply.\n{rig.stack.log_tail()}"


def test_codex_model_pick_recreates_closed_terminal(codex_effort_rig: _Rig) -> None:
    """A model pick restores an exited TUI and keeps the live Codex thread."""
    rig = codex_effort_rig
    assert "high" in rig.capabilities("gpt-6-sol")
    assert "low" in rig.capabilities("gpt-6-astra")
    with _session(rig, "gpt-6-sol", "high") as session:
        _assert_turn(rig, session, "gpt-6-sol", "high")
        original = read_bridge_state(session.bridge)
        assert original is not None
        terminal_path = f"/v1/sessions/{session.id}/resources/terminals/{session.terminal['id']}"
        _json(rig.api.delete(terminal_path))
        assert rig.api.get(terminal_path).status_code == 404

        _json(
            rig.api.patch(
                f"/v1/sessions/{session.id}",
                json={"model_override": "gpt-6-astra", "reasoning_effort": "low"},
            )
        )
        session.terminal = _json(rig.api.get(terminal_path))
        recovered = read_bridge_state(session.bridge)
        assert recovered is not None
        assert recovered.thread_id == original.thread_id
        assert recovered.socket_path == original.socket_path
        _assert_turn(rig, session, "gpt-6-astra", "low", terminal=True)
        _assert_turn(rig, session, "gpt-6-astra", "low")


def test_codex_effort_reset_survives_next_turn(codex_effort_rig: _Rig) -> None:
    """Clearing the picker uses the real model default without restoring the saved effort."""
    rig = codex_effort_rig
    assert "xhigh" in rig.capabilities(_STANDARD_MODEL)
    with _session(rig, _STANDARD_MODEL, "xhigh") as session:
        _assert_turn(rig, session, _STANDARD_MODEL, "xhigh")
        settings = asyncio.run(_native_settings(session, _STANDARD_MODEL))
        default = settings["model"]["defaultReasoningEffort"]
        assert default != "xhigh", "Reset must select a different effort than the prior setting"
        # REST's default selection forwards an explicit effort:null to the native runner.
        _json(rig.api.patch(f"/v1/sessions/{session.id}", json={"reasoning_effort": "default"}))
        _assert_turn(rig, session, _STANDARD_MODEL, default, terminal=True)
        _assert_turn(rig, session, _STANDARD_MODEL, default)


def test_codex_combined_model_and_reset_uses_target_default(codex_effort_rig: _Rig) -> None:
    """A combined public update selects the new model's real advertised default."""
    rig = codex_effort_rig
    supported = rig.capabilities(_SWITCH_MODEL)
    assert "xhigh" in rig.capabilities(_STANDARD_MODEL)
    with _session(rig, _STANDARD_MODEL, "xhigh") as session:
        _assert_turn(rig, session, _STANDARD_MODEL, "xhigh")
        previous = asyncio.run(_native_settings(session, _STANDARD_MODEL))["model"]
        target = asyncio.run(_native_settings(session, _SWITCH_MODEL))["model"]
        default = target["defaultReasoningEffort"]
        assert previous["defaultReasoningEffort"] != default
        assert previous["defaultReasoningEffort"] in supported
        _json(
            rig.api.patch(
                f"/v1/sessions/{session.id}",
                json={"model_override": _SWITCH_MODEL, "reasoning_effort": "default"},
            )
        )
        _assert_turn(rig, session, _SWITCH_MODEL, default, terminal=True)
        _assert_turn(rig, session, _SWITCH_MODEL, default)


def test_codex_resume_clamps_persisted_effort(codex_effort_rig: _Rig) -> None:
    """Restart the real runner, resume the same Codex thread, and send from its TUI."""
    rig = codex_effort_rig
    assert "minimal" not in rig.capabilities(_STANDARD_MODEL)
    with _session(rig, _STANDARD_MODEL, "medium") as session:
        _assert_turn(rig, session, _STANDARD_MODEL, "medium")
        original = read_bridge_state(session.bridge)
        assert original is not None
        terminate_process(rig.stack.runner)
        rig.stack.runner = None
        deadline = time.monotonic() + 15
        status = _json(rig.api.get(f"/v1/runners/{rig.stack.runner_id}/status"))
        while status["online"] and time.monotonic() < deadline:
            time.sleep(0.2)
            status = _json(rig.api.get(f"/v1/runners/{rig.stack.runner_id}/status"))
        assert not status["online"], "The old runner must be offline before changing saved effort"
        _json(rig.api.patch(f"/v1/sessions/{session.id}", json={"reasoning_effort": "minimal"}))
        saved = _json(rig.api.get(f"/v1/sessions/{session.id}"))
        assert saved["reasoning_effort"] == "minimal", "Resume must load an unsupported setting"
        rig.stack.start_runner(cwd=_REPO_ROOT, env=rig.runner_env)
        session.ensure_terminal(rig)
        resumed = read_bridge_state(session.bridge)
        assert resumed is not None
        assert resumed.socket_path != original.socket_path, "A new app-server must own the resume"
        assert resumed.thread_id == original.thread_id, "Resume must retain the existing thread"
        _assert_turn(rig, session, _STANDARD_MODEL, "low", terminal=True)


def test_fresh_terminal_turn_reports_running_before_first_model_output(
    codex_effort_rig: _Rig,
) -> None:
    """Fresh subscription recovers running status before any model output arrives."""
    rig = codex_effort_rig
    with _session(rig, _STANDARD_MODEL, "medium") as session:
        marker = f"FRESH_QUIET_{uuid.uuid4().hex}"
        _json(rig.model.post("/mock/reset"))
        _json(
            rig.model.post(
                "/mock/configure",
                json={"key": _STANDARD_MODEL, "responses": [{"text": marker, "block": True}] * 12},
            )
        )
        logs = rig.stack.runner_home / ".omnigent/logs/runner"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if any(
                "not ready yet (no/empty rollout)" in path.read_text()
                for path in logs.glob("*.log")
            ):
                break
            time.sleep(0.1)
        else:
            pytest.fail("The fresh native thread never reached its no-rollout subscription wait")
        session.tmux("send-keys", "-l", f"Reply with {marker}")
        time.sleep(0.5)
        session.tmux("send-keys", "Enter")
        try:
            state = _wait_for_fresh_terminal_request(rig.model, session)
            assert state is not None

            async def native_snapshot() -> dict[str, Any]:
                observer = client_for_transport(
                    state.socket_path, client_name="fresh-turn-observer"
                )
                await observer.connect()
                try:
                    response = await observer.request(
                        "thread/read", {"threadId": state.thread_id, "includeTurns": True}
                    )
                    return response["result"]["thread"]
                finally:
                    await observer.close()

            native = asyncio.run(native_snapshot())
            (rig.stack.root / "fresh-native-thread.json").write_text(json.dumps(native, indent=2))
            assert len(native["turns"]) == 1
            turn = native["turns"][0]
            assert turn["status"] == "inProgress", native
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                snapshot = _json(rig.api.get(f"/v1/sessions/{session.id}"))
                bridge = read_bridge_state(session.bridge)
                # Running status and the user transcript arrive through separate posts.
                items = _json(
                    rig.api.get(f"/v1/sessions/{session.id}/items", params={"limit": 100})
                )["data"]
                if (
                    snapshot.get("status") == "running"
                    and bridge is not None
                    and bridge.active_turn_id == turn["id"]
                    and any(item.get("role") == "user" for item in items)
                ):
                    break
                time.sleep(0.1)
            (rig.stack.root / "fresh-quiet-terminal.txt").write_text(
                session.tmux("capture-pane", "-p")
            )
            (rig.stack.root / "fresh-session-before-output.json").write_text(
                json.dumps(snapshot, indent=2)
            )
            assert snapshot.get("status") == "running", snapshot.get("status")
            assert bridge is not None and bridge.active_turn_id == turn["id"]
            assert len([item for item in items if item.get("role") == "user"]) == 1
            assert not any(item.get("role") == "assistant" for item in items)
        finally:
            while _json(rig.model.post("/gate/release"))["released"]:
                pass
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            snapshot = _json(rig.api.get(f"/v1/sessions/{session.id}"))
            items = _json(rig.api.get(f"/v1/sessions/{session.id}/items", params={"limit": 100}))[
                "data"
            ]
            replies = [
                item
                for item in items
                if item.get("role") == "assistant" and marker in json.dumps(item.get("content"))
            ]
            if snapshot.get("status") == "idle" and replies:
                break
            time.sleep(0.1)
        assert len(replies) == 1
        assert len([item for item in items if item.get("role") == "user"]) == 1
        assert snapshot.get("status") == "idle"
        bridge = read_bridge_state(session.bridge)
        assert bridge is not None and bridge.active_turn_id is None


def test_codex_approval_mode_change_queues_until_turn_settles(
    codex_effort_rig: _Rig,
) -> None:
    """Mid-turn picks do not interrupt Codex; only the latest applies afterward."""
    rig = codex_effort_rig
    with _session(rig, _STANDARD_MODEL, "medium") as session:
        marker = f"APPROVAL_QUEUE_{uuid.uuid4().hex}"
        prompt = f"Reply with exactly one word: {marker}"
        _json(rig.model.post("/mock/reset"))
        _json(
            rig.model.post(
                "/mock/configure",
                json={
                    "key": marker,
                    "match": marker,
                    "responses": [{"text": marker, "block": True, "gate": marker}],
                },
            )
        )
        _json(
            rig.api.post(
                f"/v1/sessions/{session.id}/events",
                json={
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": prompt}]},
                },
            )
        )
        active_turn_id = None
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = read_bridge_state(session.bridge)
            snapshot = _json(rig.api.get(f"/v1/sessions/{session.id}"))
            assert snapshot.get("status") != "failed", snapshot.get("status_error")
            if (
                state is not None
                and state.active_turn_id is not None
                and _json(rig.model.get("/gate/pending"))["pending"]
            ):
                active_turn_id = state.active_turn_id
                break
            time.sleep(0.1)
        assert active_turn_id is not None, session.tmux("capture-pane", "-p")

        try:
            for mode in ("full-access", "approve-for-me"):
                response = rig.api.patch(
                    f"/v1/sessions/{session.id}", json={"approval_mode": mode}
                )
                assert response.status_code == 200, response.text
                assert response.json()["labels"]["omnigent.codex_native.approval_mode"] == mode
                state = read_bridge_state(session.bridge)
                assert state is not None and state.active_turn_id == active_turn_id
                pane = session.tmux("capture-pane", "-p")
                assert "Permissions updated to " not in pane
                assert "Permission selection requested: " not in pane
            assert _json(rig.model.get("/gate/pending"))["pending"]
        finally:
            while _json(rig.model.post("/gate/release"))["released"]:
                pass

        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            items = _json(rig.api.get(f"/v1/sessions/{session.id}/items", params={"limit": 100}))[
                "data"
            ]
            snapshot = _json(rig.api.get(f"/v1/sessions/{session.id}"))
            assert snapshot.get("status") != "failed", snapshot.get("status_error")
            state = read_bridge_state(session.bridge)
            pane = session.tmux("capture-pane", "-p")
            replied = any(
                item.get("role") == "assistant" and marker in json.dumps(item.get("content"))
                for item in items
            )
            if (
                replied
                and state is not None
                and state.active_turn_id is None
                and (
                    "Permissions updated to Approve for me" in pane
                    or "Permission selection requested: Approve for me" in pane
                )
            ):
                break
            time.sleep(0.2)
        else:
            pytest.fail(
                f"Queued approval mode did not settle with the turn.\n{pane}\n"
                f"{rig.stack.log_tail()}"
            )
        assert "Permissions updated to Full Access" not in pane
        assert "Permission selection requested: Full Access" not in pane
        assert any(
            item.get("role") == "user" and prompt in json.dumps(item.get("content"))
            for item in items
        )

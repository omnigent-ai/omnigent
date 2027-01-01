"""A managed gateway-helper Claude session with no model selected still replies.

A managed sandbox whose owner linked Databricks routes Claude Code through the
workspace gateway with the broker's ``apiKeyHelper``. Until the host's
background gateway configuration has written a model (or when it is not
available at all), the launch has only the gateway connection itself. A session
created with ``model_override: null`` (the web and mobile default) must still
launch on a model the gateway serves instead of refusing to start.

Real: server, managed-host provisioning, the credential broker route, the
host's connect flow, runner, tmux and the Claude Code binary. Substituted: cloud
allocation, the owner's stored Databricks link (a placeholder bearer), and the
workspace, a local stand-in that lists its served Claude models and forwards
gateway traffic to the scripted mock LLM.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from omnigent.onboarding.ambient import CLAUDE_CODE_MANAGED_SETTINGS_PATHS
from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import server_runner
from tests.e2e._managed_gateway_host_server import (
    HOST_ENV_PREFIX,
    PLACEHOLDER_BEARER,
    PROVIDER,
    ROOT_ENV,
    WORKSPACE_ENV,
)
from tests.e2e.conftest import get_mock_requests, set_fallback_mock_llm

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CLAUDE = shutil.which("claude")
_TMUX = shutil.which("tmux")

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.timeout(420),
    pytest.mark.skipif(_CLAUDE is None or _TMUX is None, reason="requires Claude Code and tmux"),
    # Machine-wide managed settings override the launch env, so the real Claude
    # Code would route to that deployment's gateway instead of this test's.
    pytest.mark.skipif(
        any(path.exists() for path in CLAUDE_CODE_MANAGED_SETTINGS_PATHS),
        reason="machine-wide Claude Code managed settings would override the test gateway",
    ),
]

# What the workspace serves, in its own spelling; none is a bare Anthropic id.
_SERVED = {
    "opus": "system.ai.claude-opus-5-6",
    "sonnet": "system.ai.claude-sonnet-5-6",
    "haiku": "system.ai.claude-haiku-5-5",
}
_ANSWER = "MANAGED_DEFAULT_MODEL_REPLY_OK"
_PROMPT = "Reply with the managed default model marker."
_UNDELIVERED = "could not be delivered"
_REFUSAL = "No Claude model is configured"


class _Workspace(BaseHTTPRequestHandler):
    """Lists served Claude models and forwards gateway traffic to the mock LLM."""

    mock_url = ""
    #: Bearers presented on inference requests, not on model discovery.
    bearers: list[str] = []

    def log_message(self, *args: object) -> None:
        pass

    def _record_bearer(self) -> None:
        auth = self.headers.get("Authorization", "")
        self.bearers.append(auth.removeprefix("Bearer ").strip())

    def do_GET(self) -> None:
        if self.path.startswith("/api/2.1/unity-catalog/model-services"):
            body = {
                "model_services": [
                    {"name": f"model-services/{model}", "supported_api_types": ["anthropic"]}
                    for model in _SERVED.values()
                ]
            }
            self._send(200, json.dumps(body).encode(), "application/json")
            return
        self._send(404, b"{}", "application/json")

    def do_POST(self) -> None:
        if not self.path.startswith("/ai-gateway/anthropic/"):
            self._send(404, b"{}", "application/json")
            return
        self._record_bearer()
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in {"host", "content-length", "authorization", "connection"}
        }
        upstream = httpx.post(
            f"{self.mock_url}{self.path}",
            content=body,
            headers=headers,
            timeout=120,
            trust_env=False,
        )
        self._send(
            upstream.status_code,
            upstream.content,
            upstream.headers.get("content-type", "application/json"),
        )

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextlib.contextmanager
def _workspace(mock_url: str) -> Iterator[tuple[str, list[str]]]:
    handler = type("_BoundWorkspace", (_Workspace,), {"mock_url": mock_url, "bearers": []})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", handler.bearers
    finally:
        server.shutdown()
        server.server_close()


def _host_env(root: Path, host_tmp: Path) -> dict[str, str]:
    """The sandbox host's allowlisted environment: no gateway setup tool, isolated state."""
    home = root / "host-home"
    bin_dir = root / "host-bin"
    workspace = root / "workspace"
    for path in (home / ".claude", bin_dir, workspace):
        path.mkdir(parents=True, exist_ok=True)
    # Only Claude Code and tmux come from the machine, so no gateway setup tool
    # configures a default model for the host before the session launches.
    assert _CLAUDE is not None and _TMUX is not None
    (bin_dir / "claude").symlink_to(_CLAUDE)
    (bin_dir / "tmux").symlink_to(_TMUX)
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "hasCompletedOnboarding": True,
                "theme": "dark",
                "projects": {str(workspace.resolve()): {"hasTrustDialogAccepted": True}},
            }
        )
    )
    path = os.pathsep.join([str(bin_dir), str(Path(sys.executable).parent), "/usr/bin", "/bin"])
    return {
        "PATH": path,
        "HOME": str(home),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TMPDIR": str(host_tmp),
        "OMNIGENT_DATA_DIR": str(root / "host-data"),
        "OMNIGENT_CONFIG_HOME": str(root / "host-config"),
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }


def _wait(check, description: str, timeout: float):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.5)
    raise AssertionError(f"Timed out waiting for {description}")


def test_managed_gateway_session_without_model_replies(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
    request: pytest.FixtureRequest,
) -> None:
    """``model_override: null`` launches on a served gateway model and answers."""
    mock_url = isolated_mock_llm_server_url
    set_fallback_mock_llm(mock_url, key="_policy_llm_", text='{"action":"allow","reason":""}')
    for model in _SERVED.values():
        set_fallback_mock_llm(mock_url, key=model, text=_ANSWER)
    root = tmp_path / "sandbox"
    root.mkdir()
    # Terminal sockets live under TMPDIR, and AF_UNIX paths are capped near 108 bytes.
    host_tmp = Path(tempfile.mkdtemp(prefix="omg-e2e-", dir="/tmp"))
    request.addfinalizer(lambda: shutil.rmtree(host_tmp, ignore_errors=True))
    base_env = {
        key: value for key, value in os.environ.items() if key in {"PATH", "LANG", "TMPDIR"}
    }
    with _workspace(mock_url) as (workspace_url, bearers):
        server_env: dict[str, str | None] = {
            ROOT_ENV: str(root),
            WORKSPACE_ENV: workspace_url,
            "OMNIGENT_CONFIG_HOME": str(tmp_path / "server-config"),
            "OMNIGENT_RUNNER_TUNNEL_TOKEN": None,
            "OPENAI_API_KEY": "mock-key",
            "OPENAI_BASE_URL": f"{mock_url}/v1",
            **{
                f"{HOST_ENV_PREFIX}{key}": value
                for key, value in _host_env(root, host_tmp).items()
            },
        }
        with (
            server_runner(
                tmp_path / "stack",
                server_bootstrap=(
                    "from tests.e2e._managed_gateway_host_server import main; main()"
                ),
                server_env=server_env,
                base_env=base_env,
                server_cwd=_REPO_ROOT,
            ) as stack,
            httpx.Client(
                base_url=stack.base_url,
                trust_env=False,
                timeout=60,
                headers={"x-omnigent-background-session-titles": "off"},
            ) as client,
        ):
            seed = create_native_session(client, stack.base_url, harness="claude")
            response = client.post(
                "/v1/sessions",
                json={
                    "agent_id": seed["agent_id"],
                    "host_type": "managed",
                    "sandbox_provider": PROVIDER,
                    "model_override": None,
                },
            )
            assert response.status_code == 201, response.text
            session_id = response.json()["id"]

            def snapshot() -> dict:
                row = client.get(f"/v1/sessions/{session_id}")
                row.raise_for_status()
                return row.json()

            assert snapshot()["model_override"] is None
            try:
                bound = _wait(
                    lambda: row if (row := snapshot()).get("runner_id") else None,
                    "managed host and runner registration",
                    timeout=120,
                )
                assert bound["host_id"]
                sidecar = root / "host-home" / ".omnigent-databricks-broker.json"
                assert sidecar.exists(), "the host never took the connected-owner broker path"
                response = client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "message",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": _PROMPT}],
                        },
                    },
                )
                assert response.status_code == 202, response.text

                def outcome() -> str | None:
                    row = snapshot()
                    if row.get("last_task_error"):
                        return f"error: {json.dumps(row['last_task_error'])}"
                    items = client.get(f"/v1/sessions/{session_id}/items").text
                    if _ANSWER in items:
                        return "replied"
                    # A failed launch surfaces on the session or as a transcript error.
                    for text in (json.dumps(row), items):
                        for marker in (_REFUSAL, _UNDELIVERED):
                            if marker in text:
                                start = max(text.index(marker) - 200, 0)
                                return f"error: {text[start : start + 600]}"
                    return None

                result = _wait(outcome, "Claude's reply or a launch error", timeout=180)
                assert _REFUSAL not in result, f"the launch refused to start: {result}"
                assert result == "replied", result
                requests = [
                    row for row in get_mock_requests(mock_url) if _PROMPT in json.dumps(row)
                ]
                assert requests, "the prompt never reached the gateway"
                assert requests[0]["model"].removesuffix("[1m]") in set(_SERVED.values())
                # The broker's apiKeyHelper, not an ambient credential, authenticated it.
                assert PLACEHOLDER_BEARER in bearers
            except Exception as exc:
                host_log = root / "host.log"
                host_tail = (
                    host_log.read_text(errors="replace")[-8000:] if host_log.exists() else ""
                )
                detail = f"{stack.log_tail()}\n--- host ---\n{host_tail}"
                raise AssertionError(f"{exc}\n{detail}") from exc
            finally:
                for sid in (session_id, seed["session_id"]):
                    with contextlib.suppress(Exception):
                        client.delete(f"/v1/sessions/{sid}")

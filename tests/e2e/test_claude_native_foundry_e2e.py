"""A ``kind: foundry`` provider runs the real Claude Code CLI in Microsoft Foundry mode."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from omnigent.harnesses.claude_native import main as claude_native
from omnigent.onboarding.ambient import CLAUDE_CODE_MANAGED_SETTINGS_PATHS
from omnigent.onboarding.provider_config import load_providers
from tests.server.integration.mock_llm_server import anthropic_sse_text_response

_CLAUDE_BINARY = shutil.which("claude")

pytestmark = [
    pytest.mark.skipif(_CLAUDE_BINARY is None, reason="requires the Claude Code CLI"),
    pytest.mark.timeout(180),
]

_REPLY = "reply from the mock Foundry resource"
_DEPLOYMENT = "claude-sonnet-5-5"
_KEY = "test-foundry-key"


@contextmanager
def _mock_foundry(requests: list[dict[str, Any]]) -> Iterator[str]:
    """Serve the Foundry Claude endpoint (``/anthropic/v1/messages``) on loopback."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def _send(self, status: int, payload: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            self._send(404, b'{"message":"not found"}', "application/json")

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            path = self.path.split("?", 1)[0]
            if path != "/anthropic/v1/messages":
                self._send(200, b'{"input_tokens":10}', "application/json")
                return
            requests.append(
                {
                    "path": path,
                    "model": body.get("model"),
                    "x-api-key": self.headers.get("x-api-key"),
                    "authorization": self.headers.get("authorization"),
                }
            )
            payload = anthropic_sse_text_response(_REPLY, model=body.get("model", "mock-model"))
            self._send(200, payload.encode(), "text/event-stream")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_foundry_provider_launch_reaches_the_foundry_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider entry's launch env makes Claude Code call the Foundry deployment."""
    if any(
        path.is_file() and path.read_text().strip() for path in CLAUDE_CODE_MANAGED_SETTINGS_PATHS
    ):
        pytest.skip("requires clean system config so machine policy cannot reroute test calls")
    requests: list[dict[str, Any]] = []
    with _mock_foundry(requests) as resource_url:
        # base_url goes through the config's $VAR expansion, the same path an
        # operator uses to keep an endpoint out of config.yaml.
        monkeypatch.setenv("TEST_FOUNDRY_BASE_URL", resource_url)
        monkeypatch.setenv("TEST_FOUNDRY_KEY", _KEY)
        entry = load_providers(
            {
                "providers": {
                    "foundry": {
                        "kind": "foundry",
                        "base_url": "$TEST_FOUNDRY_BASE_URL",
                        "api_key_ref": "env:TEST_FOUNDRY_KEY",
                        "anthropic": {"models": {"default": _DEPLOYMENT}},
                    }
                }
            }
        )["foundry"]
        claude_config = claude_native._foundry_config_for_native_claude(entry)
        assert claude_config is not None
        config_dir = tmp_path / "claude-config"
        config_dir.mkdir()
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            **claude_native.build_native_claude_terminal_env(claude_config),
        }
        for name in claude_native.native_claude_auth_env_unset(claude_config):
            env.pop(name, None)
        result = subprocess.run(
            [
                str(_CLAUDE_BINARY),
                "-p",
                "Reply with one short sentence.",
                "--model",
                str(claude_config.model),
                "--no-session-persistence",
            ],
            cwd=tmp_path,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    detail = f"exit={result.returncode} stdout={result.stdout!r} stderr={result.stderr[-2000:]!r}"
    assert result.returncode == 0 and _REPLY in result.stdout, detail
    assert requests, "Claude Code never reached the Foundry endpoint: " + detail
    assert {request["model"] for request in requests} == {_DEPLOYMENT}
    assert {request["x-api-key"] for request in requests} == {_KEY}

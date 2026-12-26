"""Deliver a message to a real Claude CLI that would offer its fullscreen renderer.

Claude Code shows "Try the new fullscreen renderer?" at startup to existing
users whose renderer flag is off. It fires no hook, and its pre-selected answer
restarts Claude into a renderer Omnigent does not read. Omnigent's pre-launch
config seeding must decline it so the first message is delivered.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native import bridge
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.terminals import TerminalRegistry
from tests._helpers.polling import wait_for_terminal_screen
from tests.server.integration.mock_llm_server import anthropic_sse_text_response

_CLAUDE_BINARY = os.environ.get("OMNIGENT_E2E_CLAUDE_FULLSCREEN_UPSELL_BIN") or shutil.which(
    "claude"
)

pytestmark = [
    pytest.mark.skipif(
        _CLAUDE_BINARY is None or shutil.which("tmux") is None,
        reason="requires Claude Code and tmux",
    ),
    pytest.mark.timeout(120),
]

_MODEL = "claude-opus-4-8"
_UPSELL = "Try the new fullscreen renderer?"
_MESSAGE = "fullscreen-upsell-e2e: reply with ok"


@contextmanager
def _local_gateway() -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path.split("?", 1)[0] == "/v1/messages" and body.get("stream"):
                payload = anthropic_sse_text_response("ok", model=_MODEL).encode()
                content_type = "text/event-stream"
            else:
                payload, content_type = b'{"input_tokens":10}', "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


async def test_real_claude_fullscreen_upsell_does_not_block_first_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeded config keeps the offer away, so the message reaches the composer."""
    config_dir = tmp_path / "claude-config"
    workspace = tmp_path / "workspace"
    config_dir.mkdir()
    workspace.mkdir()
    # An existing install: no firstStartVersion, so Claude does not default a
    # fresh install to fullscreen, and a fetched renderer flag that is off.
    (config_dir / ".claude.json").write_text(
        json.dumps(
            {
                "numStartups": 50,
                "firstStartTime": "2025-01-01T00:00:00.000Z",
                "theme": "dark",
                "cachedGrowthBookFeatures": {"tengu_pewter_brook": False},
            }
        )
    )
    (config_dir / "settings.json").write_text(json.dumps({"disableAllHooks": True}))
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    session_id = uuid.uuid4().hex
    bridge_dir = bridge.prepare_bridge_dir(session_id, workspace=workspace, launch_model=_MODEL)
    terminals = TerminalRegistry()
    with _local_gateway() as base_url:
        env = {
            name: os.environ[name]
            for name in ("PATH", "HOME", "USER", "LANG", "TMPDIR")
            if name in os.environ
        }
        env.update(
            CLAUDE_CONFIG_DIR=str(config_dir),
            ANTHROPIC_AUTH_TOKEN="local-fullscreen-upsell-test",
            ANTHROPIC_BASE_URL=base_url,
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            CLAUDE_CODE_GB_DISK_CACHE_WHEN_TELEMETRY_OFF="1",
            CLAUDE_CODE_DISABLE_CLAUDE_MDS="1",
            DISABLE_AUTOUPDATER="1",
            DISABLE_TELEMETRY="1",
            DISABLE_ERROR_REPORTING="1",
            TERM="xterm-256color",
        )
        # The same seeding the runner applies before every Claude launch.
        bridge.ensure_claude_workspace_trusted(workspace, env=env)
        try:
            terminal = await terminals.launch(
                session_id,
                "claude",
                "main",
                TerminalEnvSpec(
                    command=_CLAUDE_BINARY,
                    args=[
                        "--model",
                        _MODEL,
                        "--strict-mcp-config",
                        "--mcp-config",
                        '{"mcpServers":{}}',
                    ],
                    env=env,
                    inherit_env=False,
                    os_env=OSEnvSpec(
                        type="caller_process",
                        cwd=str(workspace),
                        sandbox=OSEnvSandboxSpec(type="none"),
                    ),
                ),
            )
            subprocess.run(
                [
                    "tmux",
                    "-S",
                    str(terminal.socket_path),
                    "resize-window",
                    "-t",
                    terminal.tmux_target,
                    "-x",
                    "140",
                    "-y",
                    "45",
                ],
                check=True,
                timeout=5,
            )
            bridge.write_tmux_target(
                bridge_dir, socket_path=terminal.socket_path, tmux_target=terminal.tmux_target
            )
            # Deliver while Claude boots, as a session's first message is: the
            # offer renders after the delivery's pre-flight has passed.
            await asyncio.to_thread(
                bridge.inject_user_message, bridge_dir, content=_MESSAGE, timeout_s=20
            )

            delivered = await wait_for_terminal_screen(
                terminal,
                lambda pane: _MESSAGE in pane,
                description="the delivered message in Claude's transcript",
            )
            assert _UPSELL not in delivered
            config = json.loads((config_dir / ".claude.json").read_text())
            assert config["fullscreenUpsellSeenCount"] >= 3
        finally:
            await terminals.shutdown()

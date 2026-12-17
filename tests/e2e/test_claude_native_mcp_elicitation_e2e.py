"""A native Claude MCP form reaches the session and its answer reaches the tool."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import httpx
import pexpect
import pytest

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.session import post_session_bundle
from tests.e2e._native_resume_helpers import wait_for_terminal_ready
from tests.e2e.conftest import build_agent_bundle, find_free_port, wait_for_server
from tests.e2e.test_claude_question_message_repl_e2e import (
    _capture_pane,
    _environment,
    _remove_test_history,
    _stop,
    _wait_for,
)
from tests.e2e.test_host_claude_native_e2e import _online_host_id

_ROOT = Path(__file__).resolve().parents[2]
pytestmark = [
    pytest.mark.skipif(
        os.environ.get("OMNIGENT_E2E_CLAUDE_NATIVE") != "1",
        reason="requires live Claude credentials",
    ),
    pytest.mark.timeout(240),
]


@pytest.mark.parametrize("verdict", ["accept", "decline", "cancel"])
@pytest.mark.parametrize("mode", ["form", "url"])
def test_native_mcp_form_round_trip(
    tmp_path: Path, request: pytest.FixtureRequest, verdict: str, mode: str
) -> None:
    for binary in ("claude", "tmux"):
        assert shutil.which(binary), f"requires {binary}"
    profile = request.config.getoption("--profile")
    api_key = request.config.getoption("--llm-api-key")
    assert profile and api_key and api_key != "mock-key"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _environment(tmp_path, profile=profile, api_key=api_key)
    config = tmp_path / "claude" / ".claude.json"
    settings = json.loads(config.read_text())
    settings["mcpServers"] = {
        "fixture": {
            "type": "stdio",
            "command": sys.executable,
            "args": [
                str(
                    _ROOT
                    / (
                        "tests/tools/fixtures/elicitation_enum_mcp_server.py"
                        if mode == "form"
                        else "tests/tools/fixtures/elicitation_url_mcp_server.py"
                    )
                )
            ],
        }
    }
    config.write_text(json.dumps(settings))
    port = find_free_port()
    server_url = f"http://127.0.0.1:{port}"
    tool = "deploy" if mode == "form" else "authorize"
    question = (
        "Which environment would you like to deploy to?"
        if mode == "form"
        else "Please authorize this fixture."
    )
    prompt = f"Call the fixture MCP {tool} tool now. Wait for the user and report the tool result."
    processes: list[subprocess.Popen[bytes]] = []
    repl: pexpect.spawn | None = None
    session_id: str | None = None
    with ExitStack() as stack:
        client = stack.enter_context(httpx.Client(base_url=server_url, timeout=30))
        try:
            for name, args in (
                (
                    "server",
                    [
                        "-m",
                        "omnigent.cli",
                        "server",
                        "--port",
                        str(port),
                        "--database-uri",
                        f"sqlite:///{tmp_path / 'server.db'}",
                        "--artifact-location",
                        str(tmp_path / "artifacts"),
                    ],
                ),
                ("host", ["-m", "omnigent.host._daemon_entry", "--server", server_url]),
            ):
                log = stack.enter_context((tmp_path / f"{name}.log").open("w"))
                proc = subprocess.Popen(
                    [sys.executable, *args],
                    env=env,
                    cwd=workspace,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                processes.append(proc)
                if name == "server":
                    wait_for_server(server_url, timeout=45)
            host_id = _online_host_id(client, timeout=45)
            agent_dir = tmp_path / "agent"
            agent_dir.mkdir()
            (agent_dir / "config.yaml").write_text(
                "spec_version: 1\nname: mcp-form-repro\nprompt: Follow the user's instructions.\n"
                "executor:\n  type: omnigent\n  config:\n    harness: claude-native\n"
                "os_env:\n  type: caller_process\n  cwd: .\n  sandbox:\n    type: none\n"
            )
            created = post_session_bundle(
                client.post,
                "/v1/sessions",
                build_agent_bundle(agent_dir),
                metadata={"host_id": host_id, "workspace": str(workspace)},
                headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
                timeout=60,
            )
            created.raise_for_status()
            session_id = created.json()["session_id"]
            wait_for_terminal_ready(
                client, conversation_id=session_id, harness="claude", timeout=90
            )
            repl = pexpect.spawn(
                sys.executable,
                ["-m", "omnigent.cli", "attach", session_id, "--server", server_url],
                env=env,
                cwd=workspace,
                encoding="utf-8",
                codec_errors="replace",
                dimensions=(50, 180),
                timeout=120,
            )
            repl.expect("❯", timeout=60)
            repl.send(prompt + "\r")
            approved: set[str] = set()

            def pending_form() -> dict | None:
                with contextlib.suppress(pexpect.TIMEOUT):
                    repl.read_nonblocking(size=65536, timeout=0.05)
                response = client.get(f"/v1/sessions/{session_id}")
                response.raise_for_status()
                for event in response.json().get("pending_elicitations", []):
                    params = event.get("params", {})
                    if params.get("message") == question:
                        return event
                    if (
                        f"mcp__fixture__{tool}" in json.dumps(params)
                        and event["elicitation_id"] not in approved
                    ):
                        result = client.post(
                            f"/v1/sessions/{session_id}/elicitations/{event['elicitation_id']}/resolve",
                            json={"action": "accept"},
                        )
                        result.raise_for_status()
                        approved.add(event["elicitation_id"])
                return None

            pending = _wait_for(pending_form, description="native MCP form", timeout=90)
            assert pending["params"]["mode"] == mode
            if mode == "form":
                assert pending["params"]["requestedSchema"]["properties"]["answer"]["enum"] == [
                    "dev",
                    "staging",
                    "prod",
                ]
            else:
                assert pending["params"]["url"] == "https://example.com/authorize"
            result = {"action": verdict}
            if verdict == "accept" and mode == "form":
                result["content"] = {"answer": "prod"}
            response = client.post(
                f"/v1/sessions/{session_id}/elicitations/{pending['elicitation_id']}/resolve",
                json=result,
            )
            response.raise_for_status()
            expected = (
                ("elicit_answer:prod" if verdict == "accept" else "elicit_answer:declined")
                if mode == "form"
                else f"url_answer:{verdict}"
            )
            _wait_for(
                lambda: expected in _capture_pane(client, session_id),
                description=f"MCP result {expected}",
                timeout=60,
            )
        finally:
            if repl is not None and repl.isalive():
                repl.terminate(force=True)
            if session_id is not None:
                with contextlib.suppress(httpx.HTTPError):
                    client.delete(
                        f"/v1/sessions/{session_id}/resources/terminals/terminal_claude_main"
                    )
            for proc in reversed(processes):
                _stop(proc)
            _remove_test_history(prompt)
            trust_file = Path.home() / ".claude.json"
            if trust_file.exists():
                trust = json.loads(trust_file.read_text())
                if trust.get("projects", {}).pop(str(workspace), None) is not None:
                    trust_file.write_text(json.dumps(trust, indent=2) + "\n")

"""Stopping a codex-native session while a shell tool runs keeps codex's own shutdown.

Codex runs a tool's shell command under its own process group (``codex-linux-sandbox``
on Linux). A Stop interrupts the turn first, so codex records the call as aborted and
sends nothing more to the model. A runner stop mid-turn must not run the MCP pre-stop,
which would signal that group ahead of codex and let codex finish the turn.

Journey: a real server, host and runner run a codex-native session on the mock model,
with two stdio MCP servers in the user's codex config. The model calls a slow shell
command; while it runs, the session is stopped through ``stop_session`` (which interrupts
the turn first) or by SIGTERMing the runner as a host stop or replacement does.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import httpx
import psutil  # type: ignore[import-untyped]
import pytest
import yaml

from dev.repro_env.runtime import write_model_config
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle, send_user_text
from tests.e2e.conftest import configure_mock_llm, get_mock_requests, set_fallback_mock_llm

pytestmark = [pytest.mark.timeout(300), pytest.mark.min_runner_version("0.26.0")]

_REPO = Path(__file__).resolve().parents[2]
_MODEL = "gpt-4o"
_TOKEN = "codexstoptoolkumquat"
_CALL_ID = "call_stop_mid_tool"
_ECHO_MCP = _REPO / "tests/tools/fixtures/echo_stdio_mcp_server.py"
_TOOL = """\
import json, os, signal, sys, time
from pathlib import Path
out = Path(sys.argv[1])
def on_term(*_):
    (out.parent / "tool-term.json").write_text(json.dumps({"at": time.time()}))
    sys.exit(143)
signal.signal(signal.SIGTERM, on_term)
out.write_text(json.dumps({"pid": os.getpid(), "pgid": os.getpgid(0), "ppid": os.getppid()}))
time.sleep(120)
"""


def _find(fragment: str) -> psutil.Process | None:
    for process in psutil.process_iter(["cmdline"]):
        with contextlib.suppress(psutil.Error):
            if any(fragment in part for part in process.info["cmdline"] or []):
                return process
    return None


def _chain(fragment: str) -> list[dict]:
    rows = []
    try:
        process = _find(fragment)
        while process is not None and len(rows) < 8:
            rows.append(
                {
                    "pid": process.pid,
                    "pgid": os.getpgid(process.pid),
                    "leader": os.getpgid(process.pid) == process.pid,
                    "name": process.name(),
                    "cmd": [part[-40:] for part in process.cmdline()[:4]],
                }
            )
            process = process.parent()
    except (psutil.Error, OSError):
        pass
    return rows


def _rollout_call_records(rollout: Path) -> list[dict]:
    records = []
    for line in rollout.read_text().splitlines():
        record = json.loads(line)
        payload = record.get("payload") or {}
        kind = payload.get("type")
        text = json.dumps(payload)
        if _CALL_ID in text or kind in {"turn_aborted", "task_complete", "turn_complete"}:
            records.append(
                {
                    "type": record.get("type"),
                    "payload_type": kind,
                    "output": str(payload.get("output", ""))[:160],
                    "reason": payload.get("reason"),
                }
            )
    return records


@pytest.mark.parametrize("stop_via", ["stop_session", "runner_sigterm"])
def test_codex_native_stop_during_tool_call_records_the_interruption(
    tmp_path: Path, isolated_mock_llm_server_url: str, stop_via: str
) -> None:
    codex = shutil.which("codex")
    if codex is None:
        pytest.skip("requires the real codex executable")
    mock = isolated_mock_llm_server_url
    config = tmp_path / "config"
    write_model_config(config, mock, "claude-sonnet-4-20250514", _MODEL)
    codex_source = tmp_path / "codex-config"
    codex_source.mkdir()
    (codex_source / "config.toml").write_text(
        "".join(
            f"[mcp_servers.{name}]\ncommand = {json.dumps(sys.executable)}\n"
            f"args = {json.dumps([str(_ECHO_MCP)])}\n\n"
            for name in ("first_fixture", "second_fixture")
        )
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "codex"
    launcher.write_text(
        f"#!/bin/sh\nexec {shlex.quote(codex)} "
        '-c mcp_servers.omnigent.startup_timeout_sec=60 "$@"\n'
    )
    launcher.chmod(0o755)
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    base_env["PATH"] = f"{bin_dir}{os.pathsep}{base_env['PATH']}"
    env = {
        "OMNIGENT_CONFIG_HOME": str(config),
        "CODEX_HOME": str(codex_source),
        "OMNIGENT_CODEX_NATIVE_STATE_DIR": str(tmp_path / "codex-state"),
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
        "OMNIGENT_SKIP_WEB_UI": "true",
        # The runner logs at debug whether its MCP pre-stop ran.
        "OMNIGENT_LOG_LEVEL": "DEBUG",
    }
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tool = workspace / "slow_tool.py"
    tool.write_text(_TOOL)
    marker = workspace / "tool-started.json"
    command = f"{shlex.quote(sys.executable)} {shlex.quote(str(tool))} {shlex.quote(str(marker))}"
    set_fallback_mock_llm(mock, key="default", text="FALLBACK_REPLY")
    set_fallback_mock_llm(
        mock,
        key="codex-auto-review",
        text='{"risk_level":"low","user_authorization":"high","outcome":"allow",'
        '"rationale":"isolated test"}',
    )
    set_fallback_mock_llm(mock, key="_policy_llm_", text='{"action":"allow","reason":""}')
    for title_marker in (
        "<session>",
        "<user_message>",
        "Generate a concise, single-line task title",
    ):
        configure_mock_llm(mock, [{"text": "Stop test"}], match=title_marker)
    configure_mock_llm(
        mock,
        [
            {
                "native_items": [
                    {
                        "type": "function_call",
                        "id": f"fc-{_CALL_ID}",
                        "call_id": _CALL_ID,
                        "name": "exec_command",
                        "arguments": json.dumps({"cmd": command}),
                    }
                ]
            },
            {"text": "AFTER_TOOL_REPLY"},
        ],
        match=_TOKEN,
    )
    spec = {
        "name": "codex-stop-tool",
        "prompt": "Run the requested command.",
        "executor": {"harness": "codex-native", "model": _MODEL, "yolo": True},
        "spawn": True,
        "skills_filter": "none",
        "os_env": {"type": "caller_process", "cwd": ".", "sandbox": {"type": "none"}},
    }
    observations: dict = {}
    with ExitStack() as resources:
        stack = resources.enter_context(
            server_runner(
                tmp_path / "stack",
                server_cwd=_REPO,
                base_env=base_env,
                server_env={**env, "OMNIGENT_RUNNER_TUNNEL_TOKEN": None},
                workspace=workspace,
                poll_interval=0.2,
            )
        )
        stack.start_host(env=env, cwd=_REPO)
        client = resources.enter_context(
            httpx.Client(
                base_url=stack.base_url,
                trust_env=False,
                timeout=60,
                headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
            )
        )
        created = post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
            metadata={"host_id": stack.host_id, "workspace": str(workspace)},
        )
        created.raise_for_status()
        session_id = created.json()["session_id"]
        send_user_text(client, session_id=session_id, text=f"{_TOKEN}: run the slow tool.")
        poll_until(marker.exists, timeout_s=180)
        time.sleep(0.5)
        observations["tool_chain"] = _chain(str(marker))
        observations["requests_before_stop"] = len(
            [r for r in get_mock_requests(mock) if _TOKEN in json.dumps(r)]
        )
        snapshot = client.get(f"/v1/sessions/{session_id}").json()
        runner_id = snapshot["runner_id"]
        stopped_at = time.time()
        if stop_via == "stop_session":
            stopped = client.post(
                f"/v1/sessions/{session_id}/events", json={"type": "stop_session"}
            )
            assert stopped.status_code == 202, stopped.text
        else:
            assert _find(str(marker)) is not None, "precondition: the tool is running"
            # The host logs each runner it launches with its pid; signal this session's.
            launched = re.search(
                rf"Runner started: {re.escape(runner_id)} \(pid=(\d+)\)",
                stack.log_path("host").read_text(),
            )
            assert launched is not None, f"precondition: found the runner: {_chain(str(marker))}"
            os.kill(int(launched.group(1)), signal.SIGTERM)
        poll_until(
            lambda: not client.get(f"/v1/runners/{runner_id}/status").json()["online"],
            timeout_s=30,
        )
        time.sleep(2.0)
        term = workspace / "tool-term.json"
        observations["tool_got_sigterm"] = term.exists()
        if term.exists():
            observations["tool_sigterm_after_stop_s"] = round(
                json.loads(term.read_text())["at"] - stopped_at, 3
            )
        observations["tool_alive_after_stop"] = _find(str(marker)) is not None
        requests = [r for r in get_mock_requests(mock) if _TOKEN in json.dumps(r)]
        observations["requests_after_stop"] = len(requests)
        observations["requests_with_call_output"] = sum(
            1
            for r in requests
            if "function_call_output" in json.dumps(r) and _CALL_ID in json.dumps(r)
        )
        native_root = stack.runner_home / ".omnigent" / "codex-native"
        rollouts = sorted(native_root.glob("*/codex-home/sessions/**/rollout-*.jsonl"))
        assert rollouts, "precondition: the turn wrote a codex rollout"
        observations["rollout_call_records"] = _rollout_call_records(rollouts[0])
        items = client.get(f"/v1/sessions/{session_id}/items").json()
        observations["session_call_items"] = [
            {
                "type": item.get("type"),
                "status": item.get("status"),
                "output": str(item.get("output", ""))[:120],
            }
            for item in items.get("data", [])
            if item.get("call_id") == _CALL_ID
        ]
        observations["final_status"] = (
            client.get(f"/v1/sessions/{session_id}").json().get("status")
        )
        locks = [
            str(lock.name)
            for lock in native_root.glob("*/codex-home/thread-writer-locks/*.lock")
            if not lock.name.startswith(".")
        ]
        observations["thread_writer_locks"] = locks
        runner_logs = sorted((stack.runner_home / ".omnigent" / "logs" / "runner").glob("*.log"))
        observations["mcp_prestop_lines"] = [
            line.split("| ", 1)[-1]
            for path in runner_logs
            for line in path.read_text(errors="replace").splitlines()
            if "Codex MCP pre-stop" in line
        ]
    summary = json.dumps(observations, indent=2)
    records = observations["rollout_call_records"]
    if stop_via == "stop_session":
        # The stop's interrupt aborts the call before the runner tears down: nothing
        # reaches the model afterwards and the command never reports an exit.
        assert observations["requests_with_call_output"] == 0, summary
        assert observations["requests_after_stop"] == observations["requests_before_stop"], summary
        assert "task_complete" not in [record["payload_type"] for record in records], summary
        assert not any("Process exited with code" in record["output"] for record in records), (
            summary
        )
        assert any("aborted by user" in record["output"] for record in records), summary
        assert {"payload_type": "turn_aborted", "reason": "interrupted"} in [
            {"payload_type": record["payload_type"], "reason": record["reason"]}
            for record in records
        ], summary
    else:
        # Mid-turn the pre-stop never runs. Codex's own shutdown may still report the
        # command's exit to the model, so the turn's outcome isn't asserted here.
        assert observations["mcp_prestop_lines"] == [], summary
    assert observations["thread_writer_locks"] == [], summary

"""Stopping a codex-native session must not wait out codex's MCP shutdown grace.

On SIGTERM, codex signals each stdio MCP server's process group, then polls the group
until it is gone. An exited server stays an unreaped zombie during that poll, so codex
waits its full 2 s grace for every stop. Users with MCP servers in their codex config
(typically a dozen) paid that on each Stop, delete and ``omni host stop``.

Journey: a real server, host and host-launched runner run a codex-native session on the
mock model, with two stdio MCP servers from the user's codex config plus Omnigent's own.
Run a turn, POST ``stop_session``, and expect codex's teardown to finish well inside
that grace while codex still finalizes its rollout and releases its thread lock.

Run: uv run --no-sync pytest tests/e2e/test_codex_native_stop_mcp_servers_e2e.py -v
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import yaml

from dev.repro_env.runtime import write_model_config
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle, send_user_text
from tests.e2e.conftest import set_fallback_mock_llm

pytestmark = [pytest.mark.timeout(300), pytest.mark.min_runner_version("0.26.0")]

_REPO = Path(__file__).resolve().parents[2]
_MODEL = "gpt-4o"
_REPLY = "CODEX_STOP_MCP_REPLY"
_ECHO_MCP = _REPO / "tests/tools/fixtures/echo_stdio_mcp_server.py"
# Codex's own MCP shutdown grace: main always waits it out (2.2-2.3 s measured);
# the fix takes ~0.85 s, so this bound leaves headroom on a loaded machine.
_CODEX_MCP_GRACE_S = 2.0
_TEARDOWN_BOUND_S = _CODEX_MCP_GRACE_S - 0.25
_LOG_LINE = re.compile(r"^\w+\s+(\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}) .*\| (.*)$")


def _log_time(runner_logs: list[Path], pattern: str) -> float | None:
    """Return the first runner-log timestamp of a line matching *pattern*, in seconds."""
    for path in runner_logs:
        for line in path.read_text(errors="replace").splitlines():
            match = _LOG_LINE.match(line)
            if match and re.search(pattern, match.group(2)):
                stamp = f"2000-{match.group(1)} +0000"
                return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S.%f %z").timestamp()
    return None


def test_codex_native_stop_does_not_wait_out_the_mcp_grace(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    codex = shutil.which("codex")
    if codex is None:
        pytest.skip("requires the real codex executable")
    mock = isolated_mock_llm_server_url
    config = tmp_path / "config"
    write_model_config(config, mock, "claude-sonnet-4-20250514", _MODEL)
    # Two stdio MCP servers in the user's codex config, as on real hosts.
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
    # Before "$@": Codex ignores top-level -c once the subcommand has its own.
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
    }
    set_fallback_mock_llm(mock, key="default", text=_REPLY)
    set_fallback_mock_llm(
        mock,
        key="codex-auto-review",
        text='{"risk_level":"low","user_authorization":"high","outcome":"allow",'
        '"rationale":"isolated test"}',
    )
    set_fallback_mock_llm(mock, key="_policy_llm_", text='{"action":"allow","reason":""}')
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    spec = {
        "name": "codex-stop-mcp",
        "prompt": "Reply briefly.",
        "executor": {"harness": "codex-native", "model": _MODEL, "yolo": True},
        "spawn": True,
        "skills_filter": "none",
        "os_env": {"type": "caller_process", "cwd": ".", "sandbox": {"type": "none"}},
    }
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
        send_user_text(client, session_id=session_id, text="Say the marker.")
        finished: dict = {}

        def finished_turn() -> bool:
            snapshot = client.get(f"/v1/sessions/{session_id}").json()
            assert not snapshot.get("last_task_error"), snapshot["last_task_error"]
            finished.update(snapshot)
            return snapshot.get("status") == "idle" and _REPLY in json.dumps(snapshot)

        poll_until(finished_turn, timeout_s=180)
        runner_id = finished["runner_id"]
        native_root = stack.runner_home / ".omnigent" / "codex-native"
        rollouts = sorted(native_root.glob("*/codex-home/sessions/**/rollout-*.jsonl"))
        assert rollouts, "precondition: the turn wrote a codex rollout"

        stopped = client.post(f"/v1/sessions/{session_id}/events", json={"type": "stop_session"})
        assert stopped.status_code == 202, stopped.text
        poll_until(
            lambda: not client.get(f"/v1/runners/{runner_id}/status").json()["online"],
            timeout_s=30,
        )
        runner_logs = sorted((stack.runner_home / ".omnigent" / "logs" / "runner").glob("*.log"))
        poll_until(
            lambda: _log_time(runner_logs, rf"codex-forwarder-{session_id} cancelled"),
            timeout_s=15,
        )

        input_stopped = _log_time(runner_logs, r"^Codex native input stopped")
        app_server_closed = _log_time(runner_logs, rf"codex-forwarder-{session_id} cancelled")
        assert input_stopped is not None and app_server_closed is not None, runner_logs
        # Codex's teardown (app-server SIGTERM to exit) must not wait out its MCP grace.
        teardown_s = app_server_closed - input_stopped
        assert teardown_s < _TEARDOWN_BOUND_S, f"codex teardown took {teardown_s:.2f}s"
        # Codex still finalized the thread: its rollout ends on a whole record, writer lock gone.
        json.loads(rollouts[0].read_text().splitlines()[-1])
        locks = [
            lock
            for lock in native_root.glob("*/codex-home/thread-writer-locks/*.lock")
            if not lock.name.startswith(".")  # codex keeps its .coordination.lock
        ]
        assert not locks, f"codex left thread-writer locks behind: {locks}"

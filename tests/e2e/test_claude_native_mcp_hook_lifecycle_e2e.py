"""The native MCP hook keeps independent waits and clears a killed wait."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

from tests._helpers.polling import poll_until
from tests.e2e.test_claude_native_permission_rate_limited_e2e import _claude_session


@pytest.mark.posix_only
@pytest.mark.min_runner_version("0.26.0")
@pytest.mark.skipif(shutil.which("tmux") is None, reason="requires tmux")
@pytest.mark.timeout(180)
def test_concurrent_mcp_hooks_and_killed_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _claude_session(tmp_path, monkeypatch) as session:
        argv = shlex.split(session.hook_command)
        bridge_dir = Path(argv[argv.index("--bridge-dir") + 1])
        settings = json.loads((bridge_dir / "claude-settings.json").read_text())
        command = settings["hooks"]["Elicitation"][0]["hooks"][0]["command"]
        processes: list[subprocess.Popen[str]] = []

        def start(server: str) -> subprocess.Popen[str]:
            proc = subprocess.Popen(
                ["bash", "-c", command],
                cwd=session.workspace,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            assert proc.stdin is not None
            json.dump(
                {
                    "hook_event_name": "Elicitation",
                    "mode": "form",
                    "message": server,
                    "mcp_server_name": server,
                    "requested_schema": {
                        "type": "object",
                        "properties": {"answer": {"type": "string"}},
                    },
                },
                proc.stdin,
            )
            proc.stdin.close()
            proc.stdin = None
            processes.append(proc)
            return proc

        try:
            first, second = start("first-server"), start("second-server")
            poll_until(lambda: len(session.pending()) == 2, timeout_s=30)
            cards = {e["params"]["message"]: e["elicitation_id"] for e in session.pending()}
            assert cards.keys() == {"first-server", "second-server"}
            assert cards["first-server"] != cards["second-server"]
            for name, proc in [("second-server", second), ("first-server", first)]:
                session.client.post(
                    f"/v1/sessions/{session.session_id}/elicitations/{cards[name]}/resolve",
                    json={"action": "accept", "content": {"answer": name}},
                ).raise_for_status()
                out, err = proc.communicate(timeout=20)
                assert proc.returncode == 0, err
                assert json.loads(out)["hookSpecificOutput"]["content"] == {"answer": name}
                if name == "second-server":
                    assert first.poll() is None
            killed = start("killed-server")
            poll_until(
                lambda: any(e["params"]["message"] == "killed-server" for e in session.pending()),
                timeout_s=30,
            )
            os.killpg(killed.pid, signal.SIGTERM)
            killed.communicate(timeout=10)
            poll_until(lambda: not session.pending(), timeout_s=50)
            recovered = start("after-kill")
            poll_until(
                lambda: any(e["params"]["message"] == "after-kill" for e in session.pending()),
                timeout_s=30,
            )
            card = next(e for e in session.pending() if e["params"]["message"] == "after-kill")
            session.client.post(
                f"/v1/sessions/{session.session_id}/elicitations/{card['elicitation_id']}/resolve",
                json={"action": "decline"},
            ).raise_for_status()
            out, err = recovered.communicate(timeout=20)
            assert recovered.returncode == 0, err
            assert json.loads(out)["hookSpecificOutput"]["action"] == "decline"
        finally:
            for proc in processes:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.communicate(timeout=5)

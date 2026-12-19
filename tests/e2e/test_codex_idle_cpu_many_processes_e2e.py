"""An idle ``harness: codex`` session stays idle on a machine with many processes.

Real server, runner, harness and Codex CLI, with a mock Responses provider. The
test starts thousands of unrelated sleeper processes, finishes one turn, then
measures how much CPU the session's own processes (runner, harness and Codex
app-server) burn while nothing happens. Their cost must not grow with the
number of unrelated processes on the machine.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psutil
import pytest
import yaml

from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import (
    bind_session_runner,
    bundle_files,
    post_session_bundle,
    send_user_text,
)
from tests.e2e._harness_probes import cli_unavailable_reason
from tests.e2e.conftest import configure_mock_llm, get_mock_requests

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MODEL = "gpt-5.4"
_MARKER = "IDLE_CPU_TURN_COMPLETE"
_SLEEPERS = 2000
_IDLE_WINDOW_S = 10.0
# Idle runner + harness + Codex app-server together use about 5% of a core.
# Rescanning every process on the machine every 100 ms costs far more.
_MAX_IDLE_CPU_FRACTION = 0.15


def _start_sleepers(sleepers: list[subprocess.Popen[bytes]], count: int) -> None:
    for _ in range(count):
        sleepers.append(
            subprocess.Popen(
                ["sleep", "600"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        )


def _stop_sleepers(sleepers: list[subprocess.Popen[bytes]]) -> None:
    for sleeper in sleepers:
        if sleeper.poll() is None:
            sleeper.kill()
    for sleeper in sleepers:
        sleeper.wait()


def _cpu_seconds(processes: list[psutil.Process]) -> dict[int, tuple[str, float]]:
    """Each live process's name and total user + system CPU seconds so far."""
    totals = {}
    for process in processes:
        try:
            with process.oneshot():
                times = process.cpu_times()
                name = process.name()
        except psutil.NoSuchProcess:
            continue
        totals[process.pid] = (name, times.user + times.system)
    return totals


@pytest.mark.posix_only
@pytest.mark.timeout(300)
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux process accounting")
def test_idle_codex_session_cpu_does_not_scale_with_machine_process_count(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
) -> None:
    reason = cli_unavailable_reason("codex")
    if reason is not None:
        pytest.skip(reason)

    mock_url = isolated_mock_llm_server_url
    base_env = {
        name: value
        for name, value in os.environ.items()
        if name in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    runtime_env = {
        "OMNIGENT_CONFIG_HOME": str(tmp_path / "config"),
        "CODEX_HOME": str(tmp_path / "codex-home"),
        "OMNIGENT_HARNESS_TMP_PARENT": os.environ.get("OMNIGENT_HARNESS_TMP_PARENT"),
        "OMNIGENT_NO_UPDATE_CHECK": "1",
    }
    config_dir = Path(runtime_env["OMNIGENT_CONFIG_HOME"])
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "idle-test": {
                        "kind": "key",
                        "default": ["openai"],
                        "openai": {
                            "base_url": f"{mock_url}/v1",
                            "api_key": "mock-key",
                            "wire_api": "responses",
                            "models": {"default": _MODEL},
                        },
                    }
                }
            }
        )
    )
    spec = {
        "spec_version": 1,
        "name": "idle-codex",
        "instructions": "Reply briefly.",
        "skills_filter": "none",
        "executor": {
            "type": "omnigent",
            "config": {"harness": "codex"},
            "model": _MODEL,
            "auth": {"type": "provider", "name": "idle-test"},
        },
        "os_env": {"type": "caller_process", "cwd": "."},
    }
    configure_mock_llm(mock_url, [{"text": _MARKER, "stream": True}], key=_MODEL)

    sleepers: list[subprocess.Popen[bytes]] = []
    try:
        _start_sleepers(sleepers, _SLEEPERS)
        with (
            server_runner(
                tmp_path / "stack",
                base_env=base_env,
                server_env=runtime_env,
                server_cwd=_REPO_ROOT,
            ) as stack,
            httpx.Client(
                base_url=stack.base_url,
                timeout=30,
                trust_env=False,
                headers={"x-omnigent-background-session-titles": "off"},
            ) as client,
        ):
            stack.start_runner(env=runtime_env, cwd=_REPO_ROOT)
            created = post_session_bundle(
                client.post,
                "/v1/sessions",
                bundle_files({"config.yaml": yaml.safe_dump(spec).encode()}),
                metadata={"workspace": str(stack.workspace)},
            )
            created.raise_for_status()
            session_id = created.json()["session_id"]
            bind_session_runner(client.patch, stack.base_url, session_id, stack.runner_id)
            send_user_text(client, session_id=session_id, text="Say the marker.")

            def answered() -> bool:
                response = client.get(f"/v1/sessions/{session_id}")
                response.raise_for_status()
                snapshot = response.json()
                if snapshot["status"] == "failed":
                    pytest.fail(f"turn failed: {snapshot.get('last_task_error')}")
                return snapshot["status"] == "idle" and any(
                    item["type"] == "message"
                    and item["data"].get("role") == "assistant"
                    and _MARKER in json.dumps(item["data"].get("content", []))
                    for item in snapshot["items"]
                )

            poll_until(answered, timeout_s=120, interval_s=0.2)
            assert get_mock_requests(mock_url, key=_MODEL), "Codex never reached the mock"

            runner = psutil.Process(stack.runner.pid)
            session_processes = [runner, *runner.children(recursive=True)]
            assert len(session_processes) > 1, "the session started no harness processes"
            machine_processes = len(psutil.pids())

            started = _cpu_seconds(session_processes)
            time.sleep(_IDLE_WINDOW_S)
            finished = _cpu_seconds(session_processes)
            per_process = {
                pid: finished[pid][1] - started[pid][1] for pid in finished if pid in started
            }
            fraction = sum(per_process.values()) / _IDLE_WINDOW_S
            breakdown = ", ".join(
                f"{finished[pid][0]}={seconds * 1000:.0f} ms"
                for pid, seconds in sorted(per_process.items(), key=lambda item: -item[1])
            )
            print(
                f"machine processes={machine_processes}; idle CPU over "
                f"{_IDLE_WINDOW_S:.0f} s: {fraction:.1%} of a core ({breakdown})",
                flush=True,
            )
            assert fraction < _MAX_IDLE_CPU_FRACTION, (
                f"an idle codex session used {fraction:.1%} of a core next to "
                f"{machine_processes} processes (limit {_MAX_IDLE_CPU_FRACTION:.0%}): {breakdown}"
            )
    finally:
        _stop_sleepers(sleepers)

"""A host whose model check fails answers the launch picker with a reason, not a 5xx.

The launch picker asks the selected host which models a harness offers
(``GET /v1/hosts/{id}/harnesses/{harness}/model-options``). In production the
failures were on the users' own machines: a ``claude`` CLI that never answers
the model check, a full disk, a harness with no pre-launch catalog. The server
relayed each as a bare 502, or as a 504 when its 15 s wait ran out first, so
the picker had no models and no reason, and every poll started the check over.

These tests drive a real server and a real host daemon. The host's configured
``claude`` launcher answers ``--version`` but hangs on the model check, as a
stuck CLI does.

Run::

    .venv/bin/python -m pytest tests/e2e/test_host_model_options_probe_failure_e2e.py -v -s
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from dev.repro_env.runtime import write_model_config
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.server_runner import ServerRunner, server_runner

_REPO = Path(__file__).resolve().parents[2]
# The web picker's poll interval (``useHostModelOptions``).
_PICKER_POLL_S = 15.0
# A hung check is given up after two 60 s CLI attempts (structured, then legacy).
_PROBE_GIVE_UP_WINDOW_S = 240.0
# Polls kept after the failure is reported, all inside the host's first backoff.
_POLLS_AFTER_FAILURE = 3

pytestmark = [pytest.mark.posix_only, pytest.mark.timeout(480)]


@dataclass(frozen=True)
class _Answer:
    """One picker request and the server's answer."""

    harness: str
    elapsed_s: float
    duration_s: float
    status: int
    body: object


def _hung_claude_launcher(path: Path, spawn_log: Path) -> Path:
    """A ``claude`` that reports its version but never answers the model check."""
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "2.1.200 (Claude Code)"; exit 0; fi\n'
        f'echo "$(date +%s.%N) $$" >> "{spawn_log}"\n'
        "exec sleep 600\n"
    )
    path.chmod(0o755)
    return path


def _spawns(spawn_log: Path) -> list[float]:
    if not spawn_log.exists():
        return []
    return [float(line.split()[0]) for line in spawn_log.read_text().splitlines() if line.strip()]


@contextlib.contextmanager
def _host_stack(
    tmp_path: Path, mock_url: str, *, claude_command: Path
) -> Iterator[tuple[ServerRunner, httpx.Client]]:
    """Yield a real server with one online host whose ``claude`` is *claude_command*."""
    config = tmp_path / "config"
    write_model_config(config, mock_url, "claude-sonnet-4-20250514", "gpt-5.4-mini")
    settings = json.loads((config / "config.yaml").read_text())
    settings["harness"] = {"claude-native": {"command": str(claude_command)}}
    (config / "config.yaml").write_text(json.dumps(settings))
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    host_env = {
        "OMNIGENT_CONFIG_HOME": str(config),
        "CODEX_HOME": str(tmp_path / "codex-config"),
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
        "OMNIGENT_SKIP_WEB_UI": "true",
    }
    Path(host_env["CODEX_HOME"]).mkdir()
    with (
        server_runner(
            tmp_path / "stack",
            server_cwd=_REPO,
            base_env=base_env,
            server_env={**host_env, "OMNIGENT_RUNNER_TUNNEL_TOKEN": None},
            poll_interval=0.1,
        ) as stack,
        httpx.Client(
            base_url=stack.base_url,
            trust_env=False,
            timeout=60,
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
        ) as client,
    ):
        stack.start_host(env=host_env, cwd=_REPO)
        yield stack, client


def _ask(client: httpx.Client, host_id: str, harness: str, started: float) -> _Answer:
    sent = time.monotonic()
    response = client.get(f"/v1/hosts/{host_id}/harnesses/{harness}/model-options")
    try:
        body: object = response.json()
    except ValueError:
        body = response.text
    return _Answer(
        harness=harness,
        elapsed_s=round(sent - started, 2),
        duration_s=round(time.monotonic() - sent, 2),
        status=response.status_code,
        body=body,
    )


def _evidence(tmp_path: Path, name: str, payload: dict) -> None:
    payload = {
        "commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=_REPO, text=True
        ).strip(),
        "test_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        **payload,
    }
    (tmp_path / f"{name}.json").write_text(json.dumps(payload, indent=2, default=str))
    print(f"EVIDENCE {name} {json.dumps(payload, default=str)[:6000]}", flush=True)


def _reason_text(answer: _Answer) -> str:
    body = answer.body if isinstance(answer.body, dict) else {}
    error = body.get("error")
    return error if isinstance(error, str) else ""


@pytest.mark.min_server_version("0.26.0")
@pytest.mark.min_runner_version("0.26.0")
def test_a_hung_model_check_is_reported_with_a_reason_and_not_restarted_on_every_poll(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    """The picker gets "still checking", then the failure and its reason; no 5xx."""
    spawn_log = tmp_path / "claude-spawns.log"
    launcher = _hung_claude_launcher(tmp_path / "claude-launcher", spawn_log)
    with _host_stack(tmp_path, isolated_mock_llm_server_url, claude_command=launcher) as (
        stack,
        client,
    ):
        started = time.monotonic()
        wall_started = time.time()
        answers: list[_Answer] = []
        # Harnesses with no pre-launch catalog on any host.
        for harness in ("codex", "openai-agents"):
            answers.append(_ask(client, stack.host_id, harness, started))
        # Poll Claude's catalog the way an open picker does.
        failure_at: float | None = None
        polls_after_failure = 0
        while time.monotonic() - started < _PROBE_GIVE_UP_WINDOW_S:
            answer = _ask(client, stack.host_id, "claude-native", started)
            answers.append(answer)
            body = answer.body if isinstance(answer.body, dict) else {}
            if failure_at is None and body.get("status") == "unavailable":
                failure_at = time.time()
            elif failure_at is not None:
                polls_after_failure += 1
                if polls_after_failure >= _POLLS_AFTER_FAILURE:
                    break
            time.sleep(_PICKER_POLL_S)
        spawns = _spawns(spawn_log)

    claude = [answer for answer in answers if answer.harness == "claude-native"]
    catalogless = [answer for answer in answers if answer.harness != "claude-native"]
    spawned_after_failure = [
        round(at - wall_started, 2) for at in spawns if failure_at is not None and at > failure_at
    ]
    _evidence(
        tmp_path,
        "hung_model_check",
        {
            "answers": [answer.__dict__ for answer in answers],
            "spawns_s": [round(at - wall_started, 2) for at in spawns],
            "failure_reported_s": None
            if failure_at is None
            else round(failure_at - wall_started, 2),
            "spawned_after_failure_s": spawned_after_failure,
        },
    )

    # No picker request is a server error, whichever way the host's check went.
    server_errors = [(a.harness, a.elapsed_s, a.status) for a in answers if a.status >= 500]
    assert server_errors == [], f"model-options answered 5xx: {server_errors}"

    # A harness that has no pre-launch catalog says so in words.
    for answer in catalogless:
        assert answer.status == 200
        assert isinstance(answer.body, dict)
        assert answer.body.get("status") == "unsupported", answer.body
        assert answer.body.get("models") == []
        assert answer.harness in _reason_text(answer), answer.body

    # While the check runs the picker hears "still checking"; then the failure, with a reason.
    statuses = [a.body.get("status") for a in claude if isinstance(a.body, dict)]
    assert set(statuses) <= {"pending", "unavailable"}, statuses
    assert "pending" in statuses, statuses
    assert failure_at is not None, f"the hung check was never reported: {statuses}"
    failed = [a for a in claude if isinstance(a.body, dict) and a.body["status"] == "unavailable"]
    assert {a.body.get("reason") for a in failed} == {"probe_timeout"}, failed
    assert all(_reason_text(a) for a in claude), "every non-ready answer carries readable text"
    # Each answer comes back well inside the server's 15 s host wait.
    assert max(a.duration_s for a in claude) < 14.0, [a.duration_s for a in claude]

    # The failed check is not started again for each poll during the host's backoff.
    assert polls_after_failure == _POLLS_AFTER_FAILURE
    assert spawned_after_failure == [], spawned_after_failure


def test_a_host_that_stops_answering_is_still_a_gateway_timeout(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    """Silence from the host stays a 504: the server can't tell it from a slow check."""
    launcher = _hung_claude_launcher(tmp_path / "claude-launcher", tmp_path / "spawns.log")
    with _host_stack(tmp_path, isolated_mock_llm_server_url, claude_command=launcher) as (
        stack,
        client,
    ):
        assert stack.host is not None
        os.kill(stack.host.pid, signal.SIGSTOP)
        try:
            answer = _ask(client, stack.host_id, "claude-native", time.monotonic())
        finally:
            os.kill(stack.host.pid, signal.SIGCONT)
    _evidence(tmp_path, "silent_host", {"answer": answer.__dict__})
    assert answer.status == 504, answer
    assert answer.duration_s >= 14.0, answer

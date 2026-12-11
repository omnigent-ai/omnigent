"""A new Codex session's goal reads say "unavailable", not a gateway error, until Codex starts.

The web polls ``GET /v1/sessions/{id}/codex_goal`` from the moment a session opens.
Until the session's Codex thread starts there is no goal to read, and the runner has
no bridge state for it yet. Reads in that window must answer ``available: false``
(a strict read gets a 503 saying Codex isn't running), and a launch that failed must
still fail. The server, host, host-launched runner, Codex app-server and TUI are
real; only model replies are scripted.

Run::

    .venv/bin/python -m pytest tests/e2e/test_codex_native_goal_read_before_thread_e2e.py -v -s
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from dev.repro_env.runtime import write_model_config
from omnigent.harnesses.codex_native.bridge import (
    CODEX_STARTUP_PENDING_CODE,
    read_bridge_startup_failure,
    read_bridge_state,
)
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import ServerRunner, server_runner
from tests.e2e.conftest import set_fallback_mock_llm

_REPO = Path(__file__).resolve().parents[2]
_MODEL = "gpt-5.4-mini"
_STRICT_READ = {"X-Omnigent-Codex-Goal-Read": "strict"}
# Faster than the web's 5 s poll so the short startup window is sampled many times.
_POLL_INTERVAL_S = 0.1
_STRICT_EVERY = 5
_LAUNCH_TIMEOUT_S = 180.0

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.timeout(480),
    pytest.mark.skipif(
        shutil.which("codex") is None or shutil.which("tmux") is None,
        reason="requires the real codex and tmux executables",
    ),
]


@dataclass(frozen=True)
class _Read:
    """One goal read and whether the session's Codex was launching around it."""

    elapsed_s: float
    strict: bool
    launching: bool
    status: int
    body: object


class _GoalPoller:
    """Read a session's goal the way the web does, recording each answer."""

    def __init__(self, client: httpx.Client, session_id: str, bridge_dir: Path) -> None:
        self._client = client
        self._path = f"/v1/sessions/{session_id}/codex_goal"
        self._bridge_dir = bridge_dir
        self._stop = threading.Event()
        self._started = time.monotonic()
        self.reads: list[_Read] = []
        self._thread = threading.Thread(target=self._run, name="goal-poller", daemon=True)

    def _not_loaded(self) -> bool:
        # The runner created the session's bridge but Codex has published no thread.
        return self._bridge_dir.is_dir() and not (self._bridge_dir / "state.json").exists()

    def _run(self) -> None:
        count = 0
        while not self._stop.is_set():
            count += 1
            strict = count % _STRICT_EVERY == 0
            before = self._not_loaded()
            try:
                response = self._client.get(self._path, headers=_STRICT_READ if strict else None)
                status, body = response.status_code, _body(response)
            except httpx.HTTPError as exc:
                status, body = -1, repr(exc)
            self.reads.append(
                _Read(
                    elapsed_s=round(time.monotonic() - self._started, 2),
                    strict=strict,
                    launching=before and self._not_loaded(),
                    status=status,
                    body=body,
                )
            )
            self._stop.wait(_POLL_INTERVAL_S)

    def __enter__(self) -> _GoalPoller:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=30)


def _wait(
    check: Callable[[], object],
    description: str,
    timeout: float,
    stack: ServerRunner | None = None,
) -> object:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    logs = f"\n{stack.log_tail()}" if stack is not None else ""
    raise AssertionError(f"Timed out waiting for {description}{logs}")


def _body(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return response.text[:500]


def _bridge_dir(stack: ServerRunner, session_id: str) -> Path:
    digest = hashlib.sha256(session_id.encode()).hexdigest()[:32]
    return stack.runner_home / ".omnigent" / "codex-native" / digest


@contextlib.contextmanager
def _codex_stack(
    tmp_path: Path, mock_url: str, *, codex_command: str | None = None
) -> Iterator[tuple[ServerRunner, httpx.Client, str]]:
    """Yield a real server and an online host, a client, and the host's id."""
    config = tmp_path / "config"
    write_model_config(config, mock_url, "claude-sonnet-4-20250514", _MODEL)
    if codex_command is not None:
        settings = json.loads((config / "config.yaml").read_text())
        settings["harness"] = {"codex-native": {"command": codex_command}}
        (config / "config.yaml").write_text(json.dumps(settings))
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    native_env = {
        "OMNIGENT_CONFIG_HOME": str(config),
        "CODEX_HOME": str(tmp_path / "codex-config"),
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
        "OMNIGENT_SKIP_WEB_UI": "true",
        "TERM": "xterm-256color",
    }
    Path(native_env["CODEX_HOME"]).mkdir()
    set_fallback_mock_llm(mock_url, key="default", text="Acknowledged.")
    set_fallback_mock_llm(mock_url, key="_policy_llm_", text='{"action":"allow","reason":""}')
    with (
        server_runner(
            tmp_path / "stack",
            server_cwd=_REPO,
            base_env=base_env,
            server_env={**native_env, "OMNIGENT_RUNNER_TUNNEL_TOKEN": None},
            poll_interval=0.1,
        ) as stack,
        httpx.Client(
            base_url=stack.base_url,
            trust_env=False,
            timeout=90,
            headers={
                "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
                "x-omnigent-background-session-titles": "off",
            },
        ) as client,
    ):
        stack.start_host(env=native_env, cwd=_REPO)
        yield stack, client, stack.host_id


def _open_codex_session(
    stack: ServerRunner, client: httpx.Client, host_id: str
) -> tuple[str, Path]:
    created = create_native_session(
        client,
        stack.base_url,
        harness="codex",
        model=_MODEL,
        metadata={
            "host_id": host_id,
            "workspace": str(stack.workspace),
            "terminal_launch_args": ["-s", "read-only", "-a", "never"],
        },
    )
    session_id = str(created["session_id"])
    return session_id, _bridge_dir(stack, session_id)


def _ensure_codex_terminal(client: httpx.Client, session_id: str) -> httpx.Response:
    # The Terminal view's open: the runner starts Codex for the session.
    return client.post(
        f"/v1/sessions/{session_id}/resources/terminals",
        json={"terminal": "codex", "session_key": "main", "ensure_native_terminal": True},
        timeout=_LAUNCH_TIMEOUT_S,
    )


def _evidence(tmp_path: Path, name: str, payload: dict) -> None:
    payload = {
        "commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=_REPO, text=True
        ).strip(),
        "test_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "codex_version": subprocess.check_output(["codex", "--version"], text=True).strip(),
        **payload,
    }
    (tmp_path / f"{name}.json").write_text(json.dumps(payload, indent=2, default=str))
    print(f"EVIDENCE {name} {json.dumps(payload, default=str)[:4000]}", flush=True)


def test_goal_reads_before_codex_starts_report_the_goal_unavailable(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    """Startup-window reads answer available:false; once Codex runs, goals work."""
    # A launcher wrapper holds real Codex until both kinds of read have sampled startup.
    release = tmp_path / "release-codex"
    launcher = tmp_path / "codex-launcher"
    launcher.write_text(
        f'#!/bin/sh\nwhile [ ! -e "{release}" ]; do sleep 0.05; done\nexec codex "$@"\n'
    )
    launcher.chmod(0o755)
    with _codex_stack(tmp_path, isolated_mock_llm_server_url, codex_command=str(launcher)) as (
        stack,
        client,
        host_id,
    ):
        session_id, bridge_dir = _open_codex_session(stack, client, host_id)
        with _GoalPoller(client, session_id, bridge_dir) as poller:
            ensured: list[httpx.Response] = []
            opener = threading.Thread(
                target=lambda: ensured.append(_ensure_codex_terminal(client, session_id))
            )
            opener.start()
            _wait(
                lambda: (
                    sum(read.launching and not read.strict for read in list(poller.reads)) >= 3
                    and any(read.launching and read.strict for read in list(poller.reads))
                ),
                "goal reads while Codex is starting",
                _LAUNCH_TIMEOUT_S,
                stack,
            )
            release.touch()
            opener.join(timeout=_LAUNCH_TIMEOUT_S)
            assert ensured and ensured[0].is_success, f"{ensured}\n{stack.log_tail()}"
            _wait(
                lambda: read_bridge_state(bridge_dir), "the Codex thread", _LAUNCH_TIMEOUT_S, stack
            )
            # Keep reading until the live app-server answers a background read.
            _wait(
                lambda: any(
                    not read.strict and read.status == 200 and read.body.get("available") is True
                    for read in list(poller.reads)
                    if isinstance(read.body, dict)
                ),
                "a confirmed goal read once Codex runs",
                timeout=60,
            )
        reads = poller.reads
        window = [read for read in reads if read.launching]
        background = [read for read in window if not read.strict]
        strict = [read for read in window if read.strict]
        server_errors = [read for read in reads if not read.strict and read.status >= 500]

        # Once Codex runs, a goal set from the dialog reads back.
        objective = "Keep the goal readable once Codex starts"
        stored = client.put(
            f"/v1/sessions/{session_id}/codex_goal",
            json={"objective": objective, "status": "paused"},
        )
        read_back = client.get(f"/v1/sessions/{session_id}/codex_goal", headers=_STRICT_READ)

        summary = {
            "session_id": session_id,
            "reads": len(reads),
            "startup_window_reads": len(window),
            "startup_window_background": [(r.status, r.body) for r in background][:5],
            "startup_window_strict": [(r.status, r.body) for r in strict][:3],
            "background_5xx": len(server_errors),
            "first_server_error": server_errors[0].body if server_errors else None,
            "goal_set_status": stored.status_code,
            "goal_read_back": _body(read_back),
        }
        _evidence(tmp_path, "startup_window", summary)

        assert len(background) >= 3 and strict, (
            "the poller never sampled the window between the runner creating the session's "
            f"bridge and Codex starting its thread: {summary}"
        )
        assert all(
            read.status == 200 and read.body == {"goal": None, "available": False}
            for read in background
        ), f"a background goal read before Codex started was not 'unavailable': {summary}"
        for read in strict:
            assert read.status == 503, summary
            detail = read.body.get("detail", "") if isinstance(read.body, dict) else ""
            assert "Codex isn't running" in detail, summary
            assert "requires a loaded Codex bridge" not in detail, summary
        assert not server_errors, f"background goal reads failed with 5xx: {summary}"
        assert stored.status_code == 200, f"{stored.text}\n{summary}"
        assert read_back.status_code == 200, f"{read_back.text}\n{summary}"
        assert read_back.json()["goal"]["objective"] == objective, summary


def test_goal_read_after_a_failed_codex_launch_is_still_an_error(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    """A launcher that fails during setup is a recorded failure, not an unavailable goal."""
    # It runs setup for a moment, as wrappers do, so the pane starts before it dies.
    launcher = tmp_path / "codex-launcher"
    launcher.write_text("#!/bin/sh\nsleep 3\necho 'codex-launcher: setup failed' >&2\nexit 3\n")
    launcher.chmod(0o755)
    with _codex_stack(tmp_path, isolated_mock_llm_server_url, codex_command=str(launcher)) as (
        stack,
        client,
        host_id,
    ):
        session_id, bridge_dir = _open_codex_session(stack, client, host_id)
        ensured = _ensure_codex_terminal(client, session_id)
        failure = _wait(
            lambda: (
                (recorded := read_bridge_startup_failure(bridge_dir)) is not None
                and recorded.code != CODEX_STARTUP_PENDING_CODE
                and recorded
            ),
            "the failed launch's startup record",
            _LAUNCH_TIMEOUT_S,
            stack,
        )
        background = client.get(f"/v1/sessions/{session_id}/codex_goal")
        strict = client.get(f"/v1/sessions/{session_id}/codex_goal", headers=_STRICT_READ)
        summary = {
            "session_id": session_id,
            "ensure_status": ensured.status_code,
            "startup_failure_code": failure.code,
            "background": (background.status_code, _body(background)),
            "strict": (strict.status_code, _body(strict)),
        }
        _evidence(tmp_path, "failed_launch", summary)

        for response in (background, strict):
            assert response.status_code >= 500, summary
            body = _body(response)
            assert isinstance(body, dict) and body.get("error") == "codex_native_goal_failed", (
                summary
            )

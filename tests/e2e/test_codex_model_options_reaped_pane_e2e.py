"""E2E: snapshots of a reaped codex-native pane don't re-ask its dead app-server every time.

The native-pane idle reaper closes an idle codex pane and its app-server. Each session
snapshot the web UI reads (``GET /v1/sessions/{id}?refresh_state=true``) drops the
cached model catalog and asks the runner for it again. The runner can't reach the dead
app-server and answers 503, after the server's background fetch has retried it several
times. A fetch that ended without a catalog must hold off the next one, so a page that
keeps reading snapshots doesn't send the runner a burst of requests every few seconds.
Once the pane is back, the picker must fill again.

The test runs a real server and runner, the real ``codex`` CLI in tmux, and the mock LLM
as codex's model provider. Production reaps a pane after a 120 s output-busy window and
a long idle timeout, checking every 60 s. This test shortens those three clocks through
env the runner already reads or a test-only override, then counts the server's own
requests to the runner from the server log.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_codex_model_options_reaped_pane_e2e.py -v
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import httpx
import pytest

from omnigent.server.routes.sessions import _MODEL_OPTIONS_RETRY_DELAYS_S
from tests._helpers.native_session import create_native_session
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner

# Servers hold off a failed catalog fetch from 0.26.0 and log each runner answer
# from 0.28.0. Runners need 0.28.0 for the test-only busy-window and scan-interval
# overrides; older runners keep the production clocks. Compat CI pins older builds.
pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.min_server_version("0.28.0"),
    pytest.mark.min_runner_version("0.28.0"),
    pytest.mark.skipif(
        shutil.which("codex") is None or shutil.which("tmux") is None,
        reason="requires real Codex and tmux binaries",
    ),
]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MODEL = "gpt-5.4-mini"
_WINDOW_S = 45.0
_SNAPSHOT_EVERY_S = 5.0
# The web UI's own snapshot read (``getSessionSlim`` with ``refreshState``).
_WEB_SNAPSHOT_PARAMS = {
    "include_items": "false",
    "include_liveness": "false",
    "include_usage": "false",
    "refresh_state": "true",
}


def _write_codex_config(tmp_path: Path, mock_llm_server_url: str) -> dict[str, str]:
    config = tmp_path / "config"
    source = tmp_path / "codex-source"
    config.mkdir()
    source.mkdir()
    (source / "config.toml").write_text(
        f'model = "{_MODEL}"\n'
        'model_provider = "reaped-pane"\n'
        "features.plugins = false\n"
        "check_for_update_on_startup = false\n"
        "[model_providers.reaped-pane]\n"
        'name = "Reaped pane test"\n'
        f'base_url = "{mock_llm_server_url}/v1"\n'
        'wire_api = "responses"\n'
        "requires_openai_auth = false\n"
        "supports_websockets = false\n"
    )
    (config / "config.yaml").write_text(
        json.dumps(
            {
                "runner": {"idle_timeout_s": 0},
                "providers": {
                    "reaped-pane": {
                        "kind": "cli-config",
                        "cli": "codex",
                        "model_provider": "reaped-pane",
                        "default": True,
                    }
                },
            }
        )
    )
    return {"OMNIGENT_CONFIG_HOME": str(config), "CODEX_HOME": str(source)}


def _runner_asks(server_log: Path, session_id: str) -> list[str]:
    """The HTTP status of every model-options request the server sent the runner."""
    text = server_log.read_text(errors="replace") if server_log.exists() else ""
    needle = f"Runner model-options answer for {session_id}: HTTP "
    return [line.split(needle, 1)[1].split()[0] for line in text.splitlines() if needle in line]


@pytest.mark.timeout(900)
def test_reaped_codex_pane_snapshots_hold_off_failed_model_list_fetches(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    native_env = _write_codex_config(tmp_path, mock_llm_server_url)
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    runner_log = tmp_path / "runner-process.log"
    with (
        server_runner(
            tmp_path / "stack",
            base_env=base_env,
            # The server logs each runner model-options answer at DEBUG.
            server_env={**native_env, "OMNIGENT_LOG_LEVEL": "DEBUG"},
            server_cwd=_REPO_ROOT,
            poll_interval=0.1,
        ) as stack,
        httpx.Client(
            base_url=stack.base_url,
            timeout=30,
            trust_env=False,
            headers={"x-omnigent-background-session-titles": "off"},
        ) as client,
    ):
        server_log = stack.log_path("server")
        stack.start_runner(
            cwd=_REPO_ROOT,
            env={
                **native_env,
                "OMNIGENT_NATIVE_PANE_IDLE_TIMEOUT_S": "5",
                "OMNIGENT_TEST_NATIVE_PANE_OUTPUT_BUSY_WINDOW_S": "5",
                "OMNIGENT_TEST_NATIVE_PANE_REAPER_INTERVAL_S": "1",
                "OMNIGENT_PROCESS_LOG_FILE": str(runner_log),
                "OMNIGENT_LOG_LEVEL": "INFO",
            },
        )
        session_id = create_native_session(
            client,
            stack.base_url,
            harness="codex",
            model=_MODEL,
            metadata={"workspace": str(stack.workspace)},
        )["session_id"]
        client.patch(
            f"/v1/sessions/{session_id}", json={"runner_id": stack.runner_id}
        ).raise_for_status()

        def ensure() -> httpx.Response:
            return client.post(
                f"/v1/sessions/{session_id}/resources/terminals",
                json={"terminal": "codex", "session_key": "main", "ensure_native_terminal": True},
                timeout=90,
            )

        launched = ensure()
        assert launched.status_code == 200, f"first launch failed: {launched.text}"
        # The pane sits idle and unattended until the reaper reclaims it.
        poll_until(
            lambda: (
                f"reaping idle native pane for conversation {session_id}"
                in (runner_log.read_text(errors="replace") if runner_log.exists() else "")
            ),
            timeout_s=360,
            interval_s=1.0,
        )
        settled_at = time.monotonic() + 5
        poll_until(lambda: time.monotonic() >= settled_at, timeout_s=10)

        # A page left open on the session keeps reading snapshots.
        asks_before = len(_runner_asks(server_log, session_id))
        statuses = []
        window_start = time.monotonic()
        next_at = window_start
        while next_at < window_start + _WINDOW_S:
            poll_until(
                lambda due=next_at: time.monotonic() >= due, timeout_s=_SNAPSHOT_EVERY_S + 5
            )
            statuses.append(
                client.get(f"/v1/sessions/{session_id}", params=_WEB_SNAPSHOT_PARAMS).status_code
            )
            next_at += _SNAPSHOT_EVERY_S
        # Let a fetch the last snapshot started finish its retries.
        drained_at = time.monotonic() + 8
        poll_until(lambda: time.monotonic() >= drained_at, timeout_s=15)
        window_asks = _runner_asks(server_log, session_id)[asks_before:]

        # Once the pane is back, the picker fills again.
        relaunched = ensure()
        recovered = False
        if relaunched.status_code == 200:
            try:
                poll_until(
                    lambda: bool(
                        client.get(
                            f"/v1/sessions/{session_id}", params={"include_items": "false"}
                        ).json()["model_options"]
                    ),
                    timeout_s=90,
                    interval_s=2.0,
                )
                recovered = True
            except AssertionError:
                pass

    attempts_per_fetch = len(_MODEL_OPTIONS_RETRY_DELAYS_S) + 1
    print(
        f"snapshots: {len(statuses)} in {_WINDOW_S:.0f} s, statuses {sorted(set(statuses))}; "
        f"runner asked {len(window_asks)} times ({attempts_per_fetch} per fetch): "
        f"{window_asks}; relaunch {relaunched.status_code}, picker refilled: {recovered}"
    )
    assert statuses and set(statuses) == {200}, f"a snapshot failed: {statuses}"
    assert "503" in window_asks, "the runner was never asked for the dead app-server's models"
    assert relaunched.status_code == 200, f"re-creating the pane failed: {relaunched.text}"
    assert recovered, "the model picker never refilled after the pane came back"
    assert len(window_asks) <= 2 * attempts_per_fetch, (
        f"{len(statuses)} snapshots asked the dead app-server {len(window_asks)} times; "
        f"each failed fetch should hold off the next"
    )
    # Request URLs stay out of the server log, even at DEBUG.
    httpx_request_lines = [
        line
        for line in server_log.read_text(errors="replace").splitlines()
        if "HTTP Request:" in line and f"/v1/sessions/{session_id}/model-options" in line
    ]
    assert not httpx_request_lines, f"httpx logged a request URL: {httpx_request_lines[0]}"

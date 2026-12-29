"""E2E: a hung Codex config read in the catalog write-back doesn't freeze the runner.

After answering a codex-native session's model list, the runner writes the rows
back to the shared model catalog. Keying that catalog reads the user's Codex
``config.toml``. If the read runs on the runner's event loop, a slow or hung
filesystem stops every request and keepalive the runner handles, and the server
drops the runner's tunnel with a ping timeout mid-turn.

The test runs a real server and runner, the real ``codex`` CLI in tmux and the
mock LLM as codex's model provider. Once the pane is up, the runner's Codex
config becomes a FIFO with no writer, so opening it blocks like a hung mount. A
session snapshot then asks the runner for the model list, which starts the
write-back. The FIFO gaining a reader proves the write-back reached the read;
meanwhile a probe lists the session's terminals, a request the runner answers.

Run with::

    .venv/bin/python -m pytest \
        tests/e2e/test_codex_catalog_write_back_keeps_runner_responsive_e2e.py -v -s
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import time
from pathlib import Path

import httpx
import pytest

from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.native_session import create_native_session
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.skipif(
        shutil.which("codex") is None or shutil.which("tmux") is None,
        reason="requires real Codex and tmux binaries",
    ),
]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MODEL = "gpt-5.4-mini"
_HELD_S = 15.0
_MAX_LATENCY_S = 5.0
_SNAPSHOT_PARAMS = {
    "include_items": "false",
    "include_liveness": "false",
    "include_usage": "false",
    "refresh_state": "true",
}


def _codex_config_toml(mock_llm_server_url: str) -> str:
    return (
        f'model = "{_MODEL}"\n'
        'model_provider = "write-back"\n'
        "features.plugins = false\n"
        "check_for_update_on_startup = false\n"
        "[model_providers.write-back]\n"
        'name = "Catalog write-back test"\n'
        f'base_url = "{mock_llm_server_url}/v1"\n'
        'wire_api = "responses"\n'
        "requires_openai_auth = false\n"
        "supports_websockets = false\n"
    )


def _codex_home(path: Path, config_toml: str) -> Path:
    path.mkdir()
    (path / "config.toml").write_text(config_toml)
    return path


def _fifo_has_reader(fifo: Path) -> bool:
    """Whether some process has *fifo* open for reading, without blocking."""
    try:
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ENXIO:
            return False
        raise
    os.close(fd)
    return True


def _release_fifo(fifo: Path, text: str) -> None:
    """Answer a blocked reader of *fifo* so its thread can finish."""
    try:
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        return
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


@pytest.mark.timeout(600)
@pytest.mark.parametrize("hung_config", [True, False], ids=["hung-config", "readable-config"])
def test_codex_catalog_write_back_keeps_runner_responsive(
    tmp_path: Path, mock_llm_server_url: str, hung_config: bool
) -> None:
    config_toml = _codex_config_toml(mock_llm_server_url)
    runner_codex_home = _codex_home(tmp_path / "runner-codex", config_toml)
    # The server keeps its own copy, so only the runner meets the hung file.
    server_codex_home = _codex_home(tmp_path / "server-codex", config_toml)
    omnigent_config = tmp_path / "config"
    omnigent_config.mkdir()
    (omnigent_config / "config.yaml").write_text(
        json.dumps(
            {
                "runner": {"idle_timeout_s": 0},
                "providers": {
                    "write-back": {
                        "kind": "cli-config",
                        "cli": "codex",
                        "model_provider": "write-back",
                        "default": True,
                    }
                },
            }
        )
    )
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    config_path = runner_codex_home / "config.toml"
    with (
        server_runner(
            tmp_path / "stack",
            base_env=base_env,
            server_env={
                "OMNIGENT_CONFIG_HOME": str(omnigent_config),
                "CODEX_HOME": str(server_codex_home),
            },
            server_cwd=_REPO_ROOT,
            poll_interval=0.1,
        ) as stack,
        httpx.Client(
            base_url=stack.base_url,
            timeout=90,
            trust_env=False,
            headers={"x-omnigent-background-session-titles": "off"},
        ) as client,
    ):
        stack.start_runner(
            cwd=_REPO_ROOT,
            env={
                "OMNIGENT_CONFIG_HOME": str(omnigent_config),
                "CODEX_HOME": str(runner_codex_home),
                "OMNIGENT_PROCESS_LOG_FILE": str(tmp_path / "runner-process.log"),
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
        launched = client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={"terminal": "codex", "session_key": "main", "ensure_native_terminal": True},
        )
        assert launched.status_code == 200, f"launch failed: {launched.text}"

        if hung_config:
            fifo = runner_codex_home / ".config.fifo"
            os.mkfifo(fifo)
            os.replace(fifo, config_path)
        try:
            with (
                rest_probe(
                    stack.base_url, f"/v1/sessions/{session_id}/resources/terminals"
                ) as call,
                ResponsivenessProbe(call, name="runner terminals") as probe,
            ):
                probe.wait_for_samples(5)
                started = probe.mark()
                snapshot = client.get(f"/v1/sessions/{session_id}", params=_SNAPSHOT_PARAMS)
                assert snapshot.status_code == 200, snapshot.text
                if hung_config:
                    poll_until(lambda: _fifo_has_reader(config_path), timeout_s=120)
                else:
                    poll_until(
                        lambda: bool(
                            client.get(
                                f"/v1/sessions/{session_id}", params={"include_items": "false"}
                            ).json()["model_options"]
                        ),
                        timeout_s=120,
                        interval_s=1.0,
                    )
                held_until = time.monotonic() + _HELD_S
                poll_until(lambda: time.monotonic() >= held_until, timeout_s=_HELD_S + 5)
                if hung_config:
                    assert _fifo_has_reader(config_path), "the write-back read was released early"
                window = probe.window(started, probe.mark(), label="catalog write-back")
        finally:
            if hung_config:
                _release_fifo(config_path, config_toml)

    print(window.describe())
    assert_responsive(window, max_latency_s=_MAX_LATENCY_S, min_samples=5)

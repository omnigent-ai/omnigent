"""E2E: a native Codex terminal on a host with no Codex CLI reports a host setup
problem the user can act on, not a generic startup failure.

Journey through the real product path: a real ``omnigent server`` subprocess
and a real runner subprocess whose ``PATH`` has no ``codex``. The client sends
the same terminal-ensure request a native Codex session sends on its first
message. The runner must answer with ``harness_not_configured`` and a message
that says to install the Codex CLI, rather than ``native_terminal_start_failed``
pointing at the runner log.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import httpx
import pytest

from omnigent._platform import _cli_fallback_dirs
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle

# Every call targets 127.0.0.1; ignore any egress proxy in the environment.
_http = httpx.Client(trust_env=False)

_ENSURE_TIMEOUT_S = 120.0

pytestmark = pytest.mark.skipif(
    shutil.which("tmux") is None,
    reason="native terminals run inside tmux; tmux not installed",
)


def _path_without_codex(tool_dir: Path) -> str:
    """The ambient ``PATH`` minus every directory that holds a ``codex``.

    tmux can share a directory with codex, so *tool_dir* gets a link to it first.
    """
    tmux = shutil.which("tmux")
    assert tmux is not None
    tool_dir.mkdir()
    (tool_dir / "tmux").symlink_to(tmux)
    kept = [
        entry
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry and not (Path(entry) / "codex").exists()
    ]
    return os.pathsep.join([str(tool_dir), *kept])


def _create_session(base_url: str) -> str:
    name = "codex-cli-missing-fixture"
    yaml_text = "\n".join(
        [
            f"name: {name}",
            "description: Minimal fixture agent for the missing Codex CLI e2e.",
            "executor:",
            "  harness: codex-native",
            "prompt: |",
            "  You are a terse smoke-test assistant.",
            "",
        ]
    )
    create = post_session_bundle(
        _http.post,
        f"{base_url}/v1/sessions",
        bundle_files({f"{name}.yaml": yaml_text.encode()}),
        filename=f"{name}.tar.gz",
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
        timeout=30.0,
    )
    create.raise_for_status()
    return str(create.json()["session_id"])


def test_codex_terminal_without_codex_cli_reports_harness_not_configured(
    tmp_path: Path,
) -> None:
    """With no Codex CLI on the host, starting a native Codex terminal returns
    ``harness_not_configured`` and tells the user to install the Codex CLI."""
    with server_runner(tmp_path) as stack:
        # The runner's HOME is private to the test; only system-wide dirs can leak a CLI.
        stray = [
            directory / "codex"
            for directory in _cli_fallback_dirs()
            if not directory.is_relative_to(Path.home()) and (directory / "codex").is_file()
        ]
        if stray:
            pytest.skip(f"a system-wide Codex CLI is installed at {stray[0]}")

        session_id = _create_session(stack.base_url)
        stack.start_runner(
            env={
                "OMNIGENT_RUNNER_PRIMARY_SESSION_ID": session_id,
                "PATH": _path_without_codex(tmp_path / "tools"),
                "OMNIGENT_CODEX_PATH": None,
            }
        )
        _http.patch(
            f"{stack.base_url}/v1/sessions/{session_id}",
            json={"runner_id": stack.runner_id},
            timeout=30.0,
        ).raise_for_status()

        ensure = _http.post(
            f"{stack.base_url}/v1/sessions/{session_id}/resources/terminals",
            json={
                "terminal": "codex",
                "session_key": "main",
                "ensure_native_terminal": True,
            },
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
            timeout=_ENSURE_TIMEOUT_S,
        )

    assert ensure.status_code >= 400, ensure.text
    error = ensure.json()["error"]
    assert error.get("code") == "harness_not_configured", error
    message = str(error.get("message", ""))
    assert "Install the Codex CLI" in message, message
    assert "see the runner log" not in message, message

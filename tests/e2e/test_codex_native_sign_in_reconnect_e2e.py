"""Codex sessions waiting on a Databricks sign-in across runner reconnects and before a message.

A launcher wrapper in front of ``codex`` opens ``$BROWSER`` for a Databricks sign-in
before Codex starts. Real server, runner and tmux panes run such a launcher.
"""

from __future__ import annotations

import json
import shlex
import shutil
import time
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import httpx
import pytest

from tests._helpers.live_server import terminate_process
from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bind_session_runner, send_user_text

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is required"),
    pytest.mark.timeout(240),
]

_WAITING_SESSIONS = 3
_RECONNECT_WINDOW_S = 30.0
_PRE_SEND_WINDOW_S = 30.0


def _launcher_script() -> str:
    """A ``codex`` launcher that opens a browser sign-in and waits for it forever."""
    return (
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "codex-cli 0.158.0"; exit 0; fi\n'
        'url="https://sign-in.example.com/oidc/v1/authorize?client_id=databricks-cli'
        '&response_type=code&state=$$"\n'
        '"$BROWSER" "$url" >/dev/null 2>&1\n'
        "echo 'Signing in to Databricks before starting Codex.'\n"
        'echo "Open this URL to sign in: $url"\n'
        "echo 'Enter the code: QWRT-7XKP'\n"
        "echo 'Waiting for sign-in to complete...'\n"
        "while :; do sleep 1; done\n"
    )


def _opened_pages(log: Path) -> list[str]:
    """Session ids whose launcher opened a sign-in page, one entry per page."""
    return log.read_text().split() if log.exists() else []


def _sign_in_pending(client: httpx.Client, session_id: str) -> bool:
    items = client.get(
        f"/v1/sessions/{session_id}/items", params={"order": "asc", "limit": 100}
    ).json()["data"]
    return any(
        item["type"] == "error" and item.get("code") == "databricks_sign_in_pending"
        for item in items
    )


def _refused_for_sign_in(client: httpx.Client, session_id: str) -> bool:
    snapshot = client.get(f"/v1/sessions/{session_id}").json()
    error = snapshot.get("last_task_error") or {}
    return snapshot["status"] == "failed" and error.get("code") == "databricks_sign_in_pending"


def _item_types(client: httpx.Client, session_id: str) -> list[str]:
    items = client.get(f"/v1/sessions/{session_id}/items", params={"limit": 100}).json()
    return [item["type"] for item in items["data"]]


def _wait(poll, *, timeout: float, describe) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if poll():
            return
        time.sleep(0.5)
    raise AssertionError(describe())


class SignInStack(NamedTuple):
    stack: ServerRunner
    client: httpx.Client
    opened_log: Path
    runner_env: dict[str, str]


@pytest.fixture
def sign_in_stack(tmp_path: Path) -> Iterator[SignInStack]:
    opened_log = tmp_path / "opened-pages.log"
    browser = tmp_path / "browser"
    browser.write_text(
        "#!/bin/sh\n"
        f'echo "$OMNIGENT_TERMINAL_LAUNCH_SESSION_ID" >> {shlex.quote(str(opened_log))}\n'
    )
    launcher = tmp_path / "codex-launcher"
    launcher.write_text(_launcher_script())
    for script in (browser, launcher):
        script.chmod(0o755)
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    # A provider must route Codex, or the runner reports "not signed in" instead.
    (config_home / "config.yaml").write_text(
        json.dumps(
            {
                "harness": {"codex-native": {"command": str(launcher)}},
                "providers": {
                    "stand-in-codex": {
                        "kind": "key",
                        "default": ["openai"],
                        "openai": {
                            "base_url": "http://127.0.0.1:9/v1",
                            "api_key": "stand-in-key",
                            "wire_api": "responses",
                            "models": {"default": "gpt-5.4"},
                        },
                    }
                },
            }
        )
    )
    runner_env = {"BROWSER": str(browser), "OMNIGENT_CONFIG_HOME": str(config_home)}

    with server_runner(tmp_path / "stack") as stack:
        stack.start_runner(env=runner_env)
        with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=60) as client:
            yield SignInStack(stack, client, opened_log, runner_env)


def _start_waiting_sessions(sign_in: SignInStack, count: int) -> list[str]:
    stack, client = sign_in.stack, sign_in.client
    session_ids = []
    for _ in range(count):
        session_id = create_native_session(client, stack.base_url, harness="codex")["session_id"]
        bind_session_runner(client.patch, stack.base_url, session_id, stack.runner_id)
        session_ids.append(session_id)
    _wait(
        lambda: set(session_ids) <= set(_opened_pages(sign_in.opened_log)),
        timeout=60,
        describe=lambda: f"not every launcher opened its sign-in page\n{stack.log_tail()}",
    )
    return session_ids


def test_waiting_codex_sessions_report_sign_in_and_reconnect_opens_no_sign_in_pages(
    sign_in_stack: SignInStack,
) -> None:
    stack, client, opened_log, runner_env = sign_in_stack
    session_ids = _start_waiting_sessions(sign_in_stack, _WAITING_SESSIONS + 1)
    waiting, idle_control = session_ids[:-1], session_ids[-1]
    _wait(
        lambda: all(_sign_in_pending(client, session_id) for session_id in session_ids),
        timeout=_PRE_SEND_WINDOW_S,
        describe=lambda: (
            f"after {_PRE_SEND_WINDOW_S:.0f}s an unsent session reports no pending sign-in; "
            f"item types {[_item_types(client, session_id) for session_id in session_ids]}"
        ),
    )
    for session_id in waiting:
        send_user_text(
            client, session_id=session_id, text="Summarize the README in this workspace."
        )
    _wait(
        lambda: all(_refused_for_sign_in(client, session_id) for session_id in waiting),
        timeout=90,
        describe=lambda: f"the sign-in card never appeared\n{stack.log_tail()}",
    )
    opened_before = len(_opened_pages(opened_log))

    terminate_process(stack.runner)
    stack.runner = None
    stack.start_runner(env=runner_env)

    deadline = time.monotonic() + _RECONNECT_WINDOW_S
    while time.monotonic() < deadline:
        reopened = _opened_pages(opened_log)[opened_before:]
        if len(reopened) > 1:
            break
        time.sleep(0.5)
    reopened = _opened_pages(opened_log)[opened_before:]
    assert idle_control not in reopened, reopened
    assert len(reopened) <= 1, (
        f"runner reconnect opened {len(reopened)} sign-in pages for sessions "
        f"{reopened}; waiting sessions {waiting}"
    )

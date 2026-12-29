"""Messages queued behind a long Claude turn are not reported lost when it ends.

Drives a real server, runner, tmux pane and ``claude`` binary; only the model is
scripted. Claude holds web messages sent while a tool runs in its own queue and
records them when the tool returns. The server's pending entry for a message
has a lease (shortened here so the test runs in seconds) that nothing renews
while Claude's own turn runs. A message sent early outlives it; when Claude
finally records it, its record must settle that message, not a later one with
the same text, which would jump over a different message in between and report
it "not delivered".
"""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from tests._helpers.native_session import create_native_session
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, send_user_text
from tests.e2e._native_resume_helpers import poll_for_assistant_marker, wait_for_terminal_ready
from tests.e2e.conftest import configure_mock_llm, set_fallback_mock_llm

_REPO = Path(__file__).resolve().parents[2]
_MODEL = "claude-sonnet-4-5"
_TERMINAL_PATH = "/v1/sessions/{session_id}/resources/terminals"
# Long enough for a delivery to land, short enough to wait out in the test.
_LEASE_S = 15
_SERVER_BOOT = (
    "import omnigent.runtime.pending_inputs as pending_inputs\n"
    f"pending_inputs._TTL_S = {_LEASE_S}.0\n"
    "from omnigent.cli import main\n"
    "main()\n"
)


def _items(client: httpx.Client, session_id: str) -> list[dict[str, Any]]:
    response = client.get(f"/v1/sessions/{session_id}/items", params={"limit": 100})
    response.raise_for_status()
    return list(response.json().get("data", []))


def _user_texts(items: list[dict[str, Any]]) -> list[str]:
    return [
        block.get("text", "")
        for item in items
        if item.get("type") == "message" and item.get("role") == "user"
        for block in item.get("content") or []
        if isinstance(block, dict)
    ]


@pytest.mark.posix_only
@pytest.mark.timeout(300)
def test_message_queued_past_its_lease_settles_without_a_lost_neighbour(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    """A late record of an old message must not make a newer message look lost."""
    if shutil.which("claude") is None or shutil.which("tmux") is None:
        pytest.skip("requires real Claude Code and tmux")
    if any(
        path.exists()
        for path in (
            Path("/etc/claude-code/managed-settings.json"),
            Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
        )
    ):
        pytest.skip("requires a clean environment without machine-wide Claude routing")

    marker = uuid.uuid4().hex[:10]
    started, release = tmp_path / "tool-started", tmp_path / "tool-release"
    hold_prompt = f"Run the long command. hold-{marker}"
    repeated = f"status check {marker}"
    different = f"here is the report you asked for {marker}"
    replies = [f"ack-{marker}-{index}" for index in range(6)]
    configure_mock_llm(
        isolated_mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "name": "Bash",
                        "arguments": json.dumps(
                            {
                                "command": (
                                    f"touch {started}; "
                                    f"while [ ! -e {release} ]; do sleep 0.2; done; echo released"
                                ),
                                "description": "Wait for the release file",
                            }
                        ),
                        "call_id": f"toolu_hold_{marker}",
                    }
                ]
            },
            *({"text": reply} for reply in replies),
        ],
        match=f"hold-{marker}",
        required_tools=["Bash"],
    )
    set_fallback_mock_llm(isolated_mock_llm_server_url, f"hold-{marker}", replies[-1])

    config = tmp_path / "config"
    config.mkdir()
    config.joinpath("config.yaml").write_text(
        json.dumps(
            {
                "runner": {"idle_timeout_s": 0},
                "providers": {
                    "mock": {
                        "kind": "key",
                        "default": ["anthropic"],
                        "anthropic": {
                            "base_url": isolated_mock_llm_server_url,
                            "api_key": "local-test-key",
                            "models": {"default": _MODEL},
                        },
                    }
                },
            }
        )
    )
    claude_config = tmp_path / "claude-config"
    claude_config.mkdir()
    runtime_env = {
        "OMNIGENT_CONFIG_HOME": str(config),
        "CLAUDE_CONFIG_DIR": str(claude_config),
        "ANTHROPIC_BASE_URL": isolated_mock_llm_server_url,
        "ANTHROPIC_API_KEY": "local-test-key",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "TERM": "xterm-256color",
        "PYTHONPATH": str(_REPO),
    }
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "OMNIGENT_HARNESS_TMP_PARENT"}
    }
    with (
        ExitStack() as cleanup,
        server_runner(
            tmp_path / "stack",
            server_bootstrap=_SERVER_BOOT,
            base_env=base_env,
            server_env=runtime_env,
            server_cwd=_REPO,
            poll_interval=0.1,
        ) as stack,
    ):
        claude_config.joinpath(".claude.json").write_text(
            json.dumps(
                {
                    "hasCompletedOnboarding": True,
                    "theme": "dark",
                    "customApiKeyResponses": {"approved": ["local-test-key"]},
                    "projects": {str(stack.workspace): {"hasTrustDialogAccepted": True}},
                }
            )
        )
        stack.start_runner(env=runtime_env, cwd=_REPO)
        client = cleanup.enter_context(
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=60)
        )
        session_id = str(
            create_native_session(
                client,
                stack.base_url,
                harness="claude",
                metadata={
                    "workspace": str(stack.workspace),
                    "terminal_launch_args": PERMISSION_LAUNCH_ARGS["claude-native"][
                        "bypassPermissions"
                    ],
                },
            )["session_id"]
        )
        bind_session_runner(client.patch, stack.base_url, session_id, stack.runner_id)
        client.post(
            _TERMINAL_PATH.format(session_id=session_id),
            json={"terminal": "claude", "session_key": "main", "ensure_native_terminal": True},
        ).raise_for_status()
        wait_for_terminal_ready(client, conversation_id=session_id, harness="claude", timeout=90)

        send_user_text(client, session_id=session_id, text=hold_prompt)
        poll_until(started.exists, timeout_s=90, interval_s=0.2)
        # Claude is busy in the tool, so these wait in its own queue.
        send_user_text(client, session_id=session_id, text=repeated)
        time.sleep(_LEASE_S + 5)
        send_user_text(client, session_id=session_id, text=different)
        time.sleep(2)
        send_user_text(client, session_id=session_id, text=repeated)
        time.sleep(2)
        release.touch()

        def all_recorded() -> bool:
            texts = _user_texts(_items(client, session_id))
            return texts.count(repeated) >= 2 and different in texts

        poll_until(all_recorded, timeout_s=90, interval_s=0.5)
        poll_for_assistant_marker(
            client, conversation_id=session_id, marker=f"ack-{marker}", timeout=90
        )
        # Late records (a mis-settled message's own) arrive just after.
        time.sleep(3)
        items = _items(client, session_id)
        lost = [
            item
            for item in items
            if item.get("type") == "error" and item.get("code") == "native_prompt_not_recorded"
        ]
        assert lost == [], f"a delivered message was reported not delivered: {lost!r}"
        assert [text for text in _user_texts(items) if marker in text] == [
            hold_prompt,
            repeated,
            different,
            repeated,
        ]

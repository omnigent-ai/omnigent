"""A restarted claude-sdk executor resumes the real Claude CLI's persisted session.

The second executor stands in for a restarted runner: its new CLI reattaches
to the transcript the first CLI persisted, so the model receives the earlier
turn as real messages instead of a replayed "Conversation so far" prompt.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path

import pytest

from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
from omnigent.inner.executor import ExecutorError, Message, TurnComplete
from tests.e2e.conftest import configure_mock_llm, get_mock_requests

pytestmark = pytest.mark.skipif(shutil.which("claude") is None, reason="needs the claude CLI")

_MODEL = "claude-sonnet-4-20250514"
_TURN_BOUND_SECONDS = 120
_REPLAY_MARKER = "Conversation so far:"


async def _run_turn(workspace: Path, messages: list[Message]) -> list[object]:
    """Run one turn on a new executor, as a restarted runner would."""
    executor = ClaudeSDKExecutor(
        cwd=str(workspace),
        model=_MODEL,
        permission_mode="bypassPermissions",
        api_key_helper="printf %s mock-key",
    )
    try:
        async with asyncio.timeout(_TURN_BOUND_SECONDS):
            return [event async for event in executor.run_turn(messages, [], "")]
    finally:
        await executor.close()


def _requests_with(mock_url: str, token: str) -> list[str]:
    return [body for body in map(json.dumps, get_mock_requests(mock_url)) if token in body]


@pytest.mark.timeout(300)
async def test_restarted_executor_resumes_the_claude_session(
    isolated_mock_llm_server_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_url = isolated_mock_llm_server_url
    uid = uuid.uuid4().hex[:6]
    first, second = f"before-{uid}", f"after--{uid}"
    configure_mock_llm(mock_url, [{"text": f"Noted {first}."}] * 3, match=first)
    home = tmp_path / "home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main._CLAUDE_PROJECTS_DIR", home / ".claude" / "projects"
    )
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_url)
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    monkeypatch.setenv("OMNIGENT_CLAUDE_SDK_NO_SANDBOX", "1")
    history: list[Message] = [
        {"role": "user", "content": f"Remember this. {first}", "session_id": uid}
    ]

    events = await _run_turn(workspace, history)
    errors = [event.message for event in events if isinstance(event, ExecutorError)]
    assert not errors, errors
    assert isinstance(events[-1], TurnComplete)

    configure_mock_llm(mock_url, [{"text": "Still here."}] * 3, match=second)
    history += [
        {"role": "assistant", "content": events[-1].response, "session_id": uid},
        {"role": "user", "content": f"Answer briefly. {second}", "session_id": uid},
    ]
    events = await _run_turn(workspace, history)
    errors = [event.message for event in events if isinstance(event, ExecutorError)]
    assert not errors, errors
    assert isinstance(events[-1], TurnComplete)

    resumed = _requests_with(mock_url, second)
    assert resumed, "the turn after the restart never reached the model"
    # The resumed CLI sends the first turn and its reply as earlier messages.
    assert first in resumed[-1] and f"Noted {first}." in resumed[-1]
    assert _REPLAY_MARKER not in resumed[-1]

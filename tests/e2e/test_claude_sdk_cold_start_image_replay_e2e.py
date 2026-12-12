"""A fresh Claude SDK client must replay a history that holds many full-size images."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import random
import shutil
import uuid
from pathlib import Path

import pytest
from PIL import Image

from omnigent.inner import claude_compaction
from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
from omnigent.inner.executor import ExecutorError, Message, TurnComplete
from tests.e2e.conftest import configure_mock_llm

pytestmark = pytest.mark.skipif(shutil.which("claude") is None, reason="needs the claude CLI")

_MODEL = "claude-sonnet-4-20250514"
_TURN_BOUND_SECONDS = 120


def noise_png_data_uri(seed: int) -> str:
    """Return a ~3.2 MB PNG data URI, under the upload budget so it is stored unchanged."""
    width, height = 1050, 1000
    pixels = random.Random(seed).randbytes(width * height * 3)
    buffer = io.BytesIO()
    Image.frombytes("RGB", (width, height), pixels).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def image_history(session_id: str, image_count: int) -> list[Message]:
    """Prior turns that each attached one full-size screenshot and got a reply."""
    messages: list[Message] = []
    for index in range(image_count):
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "input_image", "image_url": noise_png_data_uri(index)},
                    {"type": "input_text", "text": f"Screenshot {index}."},
                ],
                "session_id": session_id,
            }
        )
        messages.append({"role": "assistant", "content": f"Saw screenshot {index}."})
    return messages


async def run_cold_start_turn(
    mock_llm_server_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    image_count: int,
) -> tuple[str, list[object]]:
    """Run one turn on a new executor, so the prior image turns are replayed."""
    uid = uuid.uuid4().hex[:6]
    token = f"COLD-{uid}"
    configure_mock_llm(mock_llm_server_url, [{"text": f"done {token}"}] * 4, match=token)
    home = tmp_path / "home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_llm_server_url)
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    # The CLI sandbox can't see an editable checkout outside the workspace; it isn't under test.
    monkeypatch.setenv("OMNIGENT_CLAUDE_SDK_NO_SANDBOX", "1")
    messages = image_history(uid, image_count)
    messages.append({"role": "user", "content": f"Reply. {token}", "session_id": uid})
    executor = ClaudeSDKExecutor(
        cwd=str(workspace),
        model=_MODEL,
        permission_mode="bypassPermissions",
        api_key_helper="printf %s mock-key",
    )
    try:
        async with asyncio.timeout(_TURN_BOUND_SECONDS):
            events = [event async for event in executor.run_turn(messages, [], "")]
    finally:
        await executor.close()
    return token, events


@pytest.mark.timeout(300)
async def test_fresh_client_replays_history_with_sixteen_full_size_images(
    isolated_mock_llm_server_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The CLI echoes each replayed image as ~0.68 MB of JPEG, so 16 make a stdout line over 10 MiB.
    echoed_replay_bytes: list[int] = []
    observe = claude_compaction.ClaudeCompactionTranscript.observe

    def measure_replay_echo(transcript, frame):
        if frame.get("type") == "user" and frame.get("isReplay"):
            echoed_replay_bytes.append(len(json.dumps(frame, separators=(",", ":"))))
        return observe(transcript, frame)

    monkeypatch.setattr(
        claude_compaction.ClaudeCompactionTranscript, "observe", measure_replay_echo
    )
    token, events = await run_cold_start_turn(
        isolated_mock_llm_server_url, tmp_path, monkeypatch, image_count=16
    )

    errors = [event.message for event in events if isinstance(event, ExecutorError)]
    assert not errors, errors
    completed = [event for event in events if isinstance(event, TurnComplete)]
    assert completed and f"done {token}" in (completed[-1].response or "")
    assert max(echoed_replay_bytes, default=0) > 10 * 1024 * 1024, echoed_replay_bytes

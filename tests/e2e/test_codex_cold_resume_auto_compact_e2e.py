"""E2E: real Codex compacts a rebuilt cold-resume thread that no longer fits.

The production cold-resume seam rebuilds the rollout from server history whose
replayed tool outputs exceed a small configured context window. The installed
``codex`` app-server must restore that context usage from the rollout and
compact before the next turn, rather than send the whole history to the model.
The loopback provider records each request, so no credentials or network are needed.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.e2e._codex_loopback_resume import (
    CANARY_REPLY,
    run_cold_resume_turn,
    write_cold_resume_rollout,
)
from tests.e2e._harness_probes import cli_unavailable_reason

_THREAD_ID = "019e96aa-0be2-7343-8d3b-6f914d60936d"
_SESSION_ID = "conv_cold_resume_auto_compact"
_OUTPUT_MARKER = "build-log-replayed-before-compaction"


def _stored_session_items() -> list[dict[str, Any]]:
    """Return a finished turn whose replayed shell outputs fill about 16k tokens."""
    items: list[dict[str, Any]] = [
        {
            "id": "msg_1",
            "response_id": "codex_turn_logs",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Print the build logs."}],
        },
    ]
    for index in range(4):
        call_id = f"call_build_log_{index}"
        items += [
            {
                "id": f"fc_{index}",
                "response_id": "codex_turn_logs",
                "type": "function_call",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": f"cat build-{index}.log"}),
                "call_id": call_id,
            },
            {
                "id": f"fco_{index}",
                "response_id": "codex_turn_logs",
                "type": "function_call_output",
                "call_id": call_id,
                "output": _OUTPUT_MARKER + "x" * 12_000,
            },
        ]
    items.append(
        {
            "id": "msg_2",
            "response_id": "codex_turn_logs",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "The build logs are printed."}],
        }
    )
    return items


@pytest.mark.posix_only
@pytest.mark.timeout(300)
async def test_native_cold_resume_compacts_history_beyond_the_context_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex summarizes the restored history before sending the first resumed turn."""
    reason = cli_unavailable_reason("codex")
    if reason is not None:
        pytest.skip(f"requires a runnable 'codex' CLI; {reason}")

    source_home = tmp_path / "source-codex-home"
    codex_home = tmp_path / "codex-home"
    bridge_dir = tmp_path / "bridge"
    workspace = tmp_path / "workspace"
    child_home = tmp_path / "home"
    for path in (source_home, codex_home, bridge_dir, workspace, child_home):
        path.mkdir()
    # Keep the real harness from importing the developer's Codex config,
    # login, hooks, or plugins into this isolated native process.
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    codex = shutil.which("codex")
    assert codex is not None

    await write_cold_resume_rollout(
        _stored_session_items(),
        session_id=_SESSION_ID,
        thread_id=_THREAD_ID,
        codex_home=codex_home,
        workspace=workspace,
        codex_path=codex,
    )

    turn = await run_cold_resume_turn(
        codex_path=codex,
        codex_home=codex_home,
        bridge_dir=bridge_dir,
        workspace=workspace,
        child_home=child_home,
        thread_id=_THREAD_ID,
        session_id=_SESSION_ID,
        prompt="Continue after the cold resume.",
        config_overrides=["model_context_window=10000"],
    )

    assert turn.terminal_event.get("method") == "turn/completed", turn.terminal_event
    turn_input = json.dumps(turn.model_input())
    assert len(turn.provider_requests) >= 2, (
        "Codex sent the restored history without compacting it first: "
        f"requests={len(turn.provider_requests)}; stderr={turn.stderr!r}"
    )
    assert _OUTPUT_MARKER in json.dumps(turn.provider_requests[0].get("input"))
    assert _OUTPUT_MARKER not in turn_input
    # The loopback reply to the compaction request becomes the summary Codex resends.
    assert CANARY_REPLY in turn_input

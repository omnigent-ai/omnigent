"""Real native Codex self-MCP compaction against an isolated Responses provider."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from dev.repro_env.runtime import write_model_config
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from tests._helpers.mock_llm import advertised_tool_names, captured_tool_result
from tests._helpers.native_session import create_native_session
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, send_user_text
from tests.e2e.conftest import configure_mock_llm, get_mock_requests, set_fallback_mock_llm

_REPO = Path(__file__).resolve().parents[2]
_MODEL = "gpt-4o"
_COMPACTION_PROMPT = "CONTEXT CHECKPOINT COMPACTION. Create a handoff summary"
_TURN_TIMEOUT_S = 120.0


def _items(client: httpx.Client, session_id: str) -> list[dict[str, Any]]:
    response = client.get(
        f"/v1/sessions/{session_id}/items", params={"limit": 500, "order": "asc"}
    )
    response.raise_for_status()
    return response.json()["data"]


@pytest.mark.posix_only
@pytest.mark.timeout(600)
@pytest.mark.skipif(
    any(shutil.which(command) is None for command in ("codex", "tmux")),
    reason="requires the real Codex CLI and tmux",
)
@pytest.mark.skipif(
    any(
        path.is_file() and path.stat().st_size > 0
        for path in (
            Path("/etc/codex/config.toml"),
            Path("/etc/codex/managed_config.toml"),
            Path("/etc/codex/requirements.toml"),
        )
    ),
    reason="requires isolated Codex system config to keep model requests local",
)
def test_native_codex_self_compaction_waits_for_turn_and_retains_context(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
) -> None:
    """Native MCP requests coalesce, await turn completion, and preserve a usable summary."""
    mock_url = isolated_mock_llm_server_url
    marker = "SELF_COMPACT"
    request_marker = f"{marker}_REQUEST"
    recall_marker = f"{request_marker}_RECALL"
    summary_marker = "NATIVE_CODEX_COMPACTED_SUMMARY"
    fact = "The vault code is amber-orchid-73."
    filler = " ".join(f"discardable{index}" for index in range(2_000))
    config = tmp_path / "config"
    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    write_model_config(config, mock_url, "claude-sonnet-4-20250514", _MODEL)
    configure_mock_llm(
        mock_url,
        [{"text": f"{summary_marker}. {fact}"}],
        match=_COMPACTION_PROMPT,
    )
    set_fallback_mock_llm(mock_url, key="_policy_llm_", text='{"action":"allow","reason":""}')
    set_fallback_mock_llm(
        mock_url,
        key="codex-auto-review",
        text=(
            '{"risk_level":"low","user_authorization":"high",'
            '"outcome":"allow","rationale":"Isolated test"}'
        ),
    )
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    with tempfile.TemporaryDirectory(prefix="codex-compact-", dir="/tmp") as native_state:
        env = {
            "OMNIGENT_CONFIG_HOME": str(config),
            "OMNIGENT_CODEX_NATIVE_STATE_DIR": native_state,
            "CODEX_HOME": str(source_home),
            "TERM": "xterm-256color",
        }
        with (
            server_runner(
                tmp_path / "stack", server_cwd=_REPO, server_env=env, base_env=base_env
            ) as stack,
            httpx.Client(
                base_url=stack.base_url,
                timeout=60,
                trust_env=False,
                headers={"x-omnigent-background-session-titles": "off"},
            ) as client,
        ):
            stack.start_runner(cwd=_REPO, env=env)
            created = create_native_session(
                client,
                stack.base_url,
                harness="codex",
                model=_MODEL,
                metadata={
                    "workspace": str(stack.workspace),
                    "terminal_launch_args": PERMISSION_LAUNCH_ARGS["codex-native"][
                        "approve-for-me"
                    ],
                },
            )
            session_id = created["session_id"]
            bind_session_runner(
                client.patch, stack.base_url, session_id, stack.runner_id, timeout=120
            )

            def settled(reply: str) -> bool:
                response = client.get(f"/v1/sessions/{session_id}")
                response.raise_for_status()
                snapshot = response.json()
                assert snapshot.get("last_task_error") is None, snapshot.get("last_task_error")
                assistant_text = " ".join(
                    str(block.get("text", ""))
                    for item in _items(client, session_id)
                    if item.get("type") == "message" and item.get("role") == "assistant"
                    for block in item.get("content") or []
                    if isinstance(block, dict)
                )
                return (
                    snapshot["status"] == "idle"
                    and not snapshot.get("pending_inputs")
                    and reply in assistant_text
                )

            def assert_compaction_is_waiting() -> None:
                deadline = time.monotonic() + 1.0
                while True:
                    assert not any(
                        _COMPACTION_PROMPT in json.dumps(request)
                        for request in get_mock_requests(mock_url)
                    ), "compaction interrupted an active turn"
                    assert not any(
                        item.get("type") == "compaction" for item in _items(client, session_id)
                    )
                    if time.monotonic() >= deadline:
                        return
                    time.sleep(0.1)

            # The native process can answer before its MCP relay finishes connecting.
            probe = "OMNIGENT_TOOLS_PROBE"
            send_user_text(client, session_id=session_id, text=probe)
            seen_requests = 0

            def tools_ready() -> bool:
                nonlocal seen_requests
                requests = [r for r in get_mock_requests(mock_url) if probe in json.dumps(r)]
                if not settled(""):
                    return False
                if "mcp__omnigent" in advertised_tool_names(requests):
                    return True
                if len(requests) > seen_requests:
                    seen_requests = len(requests)
                    send_user_text(client, session_id=session_id, text=probe)
                return False

            poll_until(tools_ready, timeout_s=_TURN_TIMEOUT_S)
            configure_mock_llm(
                mock_url,
                [{"text": f"SAVED_{marker}. {fact} {filler}"}],
                match=marker,
                required_tools=["mcp__omnigent"],
            )
            send_user_text(
                client, session_id=session_id, text=f"Remember this fact. {marker}: {fact}"
            )
            poll_until(lambda: settled(f"SAVED_{marker}"), timeout_s=_TURN_TIMEOUT_S)
            configure_mock_llm(
                mock_url,
                [
                    {
                        "tool_calls": [
                            {
                                "name": "sys_session_compact",
                                "namespace": "mcp__omnigent",
                                "arguments": "{}",
                                "call_id": call_id,
                            }
                        ]
                    }
                    for call_id in ("compact-first", "compact-duplicate")
                ]
                + [{"text": f"FINISHED_{marker}", "block": True, "gate": "final"}],
                match=request_marker,
                required_tools=["mcp__omnigent"],
            )
            try:
                send_user_text(client, session_id=session_id, text=request_marker)
                poll_until(
                    lambda: httpx.get(f"{mock_url}/gate/pending", trust_env=False).json()[
                        "pending"
                    ],
                    timeout_s=_TURN_TIMEOUT_S,
                )
                requests = get_mock_requests(mock_url)
                for call_id, duplicate in (("compact-first", False), ("compact-duplicate", True)):
                    output = captured_tool_result(requests, call_id)
                    content = json.loads(output.split("\nOutput:\n", 1)[-1])
                    result = (
                        json.loads(content[0]["text"]) if isinstance(content, list) else content
                    )
                    assert result["session_id"] == session_id
                    assert result["status"] == "queued"
                    assert result["already_queued"] is duplicate
                assert_compaction_is_waiting()

                released = httpx.post(
                    f"{mock_url}/gate/release", params={"gate": "final"}, trust_env=False
                )
                assert released.json()["released"]
                poll_until(
                    lambda: any(
                        item.get("type") == "compaction" for item in _items(client, session_id)
                    ),
                    timeout_s=_TURN_TIMEOUT_S,
                )
                poll_until(lambda: settled(f"FINISHED_{marker}"), timeout_s=_TURN_TIMEOUT_S)
                configure_mock_llm(
                    mock_url,
                    [{"text": f"RECALLED_{marker}"}],
                    match=recall_marker,
                    required_tools=["mcp__omnigent"],
                )
                send_user_text(client, session_id=session_id, text=recall_marker)
                poll_until(lambda: settled(f"RECALLED_{marker}"), timeout_s=_TURN_TIMEOUT_S)
                requests = get_mock_requests(mock_url)
                recalled = [
                    request for request in requests if recall_marker in json.dumps(request)
                ]
                assert recalled, "the follow-up never reached the real Codex process"
                assert summary_marker in json.dumps(recalled[-1])
                assert fact in json.dumps(recalled[-1])
                assert "discardable1999" not in json.dumps(recalled[-1])
                assert sum(_COMPACTION_PROMPT in json.dumps(request) for request in requests) == 1
                assert (
                    sum(item.get("type") == "compaction" for item in _items(client, session_id))
                    == 1
                )
            finally:
                httpx.post(
                    f"{mock_url}/gate/release", params={"gate": "final"}, trust_env=False
                ).raise_for_status()
                (tmp_path / "captured-requests.json").write_text(
                    json.dumps(get_mock_requests(mock_url), indent=2)
                )

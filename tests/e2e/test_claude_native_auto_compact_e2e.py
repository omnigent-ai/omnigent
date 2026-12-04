"""A claude-native session that fills its context must keep answering.

Journey: one claude-native session receives prompt after prompt, as it does
when an automation keeps continuing the same session, until its history
outgrows the model's context window. The user's own Claude settings say
``autoCompactEnabled: false``, and nobody is at the terminal to type
``/compact``.

Expected: Claude compacts automatically and every prompt is answered. Without
Omnigent's launch settings keeping auto-compaction on, Claude refuses each turn
with "Prompt is too long" (``context_length_exceeded``) once the context fills,
and every later prompt fails the same way.

A real server, runner and the unmodified Claude Code CLI run against a local
Messages API that scripts only model replies and enforces the context window;
Claude's token accounting, compaction and refusal run live.

Run with: uv run --no-sync pytest tests/e2e/test_claude_native_auto_compact_e2e.py -v
"""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests._helpers.mock_llm import advertised_tool_names, captured_tool_result
from tests._helpers.native_session import create_native_session
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import (
    bind_session_runner,
    bundle_files,
    post_session_bundle,
    send_user_text,
)
from tests.e2e.conftest import configure_mock_llm, get_mock_requests, set_fallback_mock_llm

_MODEL = "claude-sonnet-4-20250514"
_CONTEXT_WINDOW_TOKENS = 100_000
# Each reply adds ~11K tokens, so the history passes the window well before the
# last turn and Claude must compact (or refuse) along the way.
_TURNS = 12
_REPLY_WORDS = 5_500
_COMPACTION_PROMPT = "Your task is to create a detailed summary of the conversation so far"
# Covers Claude Code boot on the first turn and a compaction on a later one.
_TURN_TIMEOUT_S = 180.0
_BIND_TIMEOUT_S = 180.0

pytestmark = [
    pytest.mark.timeout(900),
    pytest.mark.skipif(
        shutil.which("claude") is None or shutil.which("tmux") is None,
        reason="requires the real Claude Code CLI and tmux",
    ),
]


def _filler(turn: int) -> str:
    return " ".join(f"w{turn}x{index % 997}" for index in range(_REPLY_WORDS))


def _items(client: httpx.Client, session_id: str) -> list[dict[str, Any]]:
    response = client.get(
        f"/v1/sessions/{session_id}/items", params={"limit": 500, "order": "asc"}
    )
    response.raise_for_status()
    return list(response.json()["data"])


def _assistant_text(item: dict[str, Any]) -> str:
    if item.get("type") != "message" or item.get("role") != "assistant":
        return ""
    return " ".join(
        str(block.get("text", ""))
        for block in item.get("content") or []
        if isinstance(block, dict)
    )


def _ask(client: httpx.Client, mock_url: str, session_id: str, turn: int, uid: str) -> None:
    """Send one prompt and wait for its reply, failing fast if Claude refuses the turn.

    :param client: Client bound to the server.
    :param mock_url: Mock Messages API base URL.
    :param session_id: Session that receives the prompt.
    :param turn: 1-based turn number.
    :param uid: Per-test token suffix.
    """
    token = f"turn-{turn:02d}-{uid}"
    marker = f"reply-{turn:02d}-{uid}"
    configure_mock_llm(mock_url, [{"text": f"{marker} {_filler(turn)}"}] * 3, match=token)
    send_user_text(client, session_id=session_id, text=f"Continue the filler. {token}")
    deadline = time.monotonic() + _TURN_TIMEOUT_S
    while time.monotonic() < deadline:
        session = client.get(f"/v1/sessions/{session_id}", params={"include_items": "false"})
        session.raise_for_status()
        error = session.json().get("last_task_error")
        assert error is None, (
            f"turn {turn} failed instead of Claude compacting its full context "
            f"(the user's autoCompactEnabled=false was not overridden): {error}"
        )
        if any(marker in _assistant_text(item) for item in _items(client, session_id)):
            return
        time.sleep(1.0)
    raise AssertionError(f"turn {turn} got no reply within {_TURN_TIMEOUT_S:g}s")


def test_full_context_auto_compacts_despite_user_setting(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
) -> None:
    """Every prompt is answered after the context fills, with auto-compact off for the user."""
    mock_url = isolated_mock_llm_server_url
    uid = uuid.uuid4().hex[:8]
    httpx.post(
        f"{mock_url}/mock/context_window", json={"max_input_tokens": _CONTEXT_WINDOW_TOKENS}
    ).raise_for_status()
    configure_mock_llm(
        mock_url,
        [{"text": "<summary>Earlier turns exchanged filler text.</summary>"}] * 10,
        match=_COMPACTION_PROMPT,
    )
    set_fallback_mock_llm(mock_url, key="_policy_llm_", text='{"action":"allow","reason":""}')

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    claude_config = tmp_path / "claude-config"
    claude_config.mkdir()
    # The user's own setting under test.
    (claude_config / "settings.json").write_text(json.dumps({"autoCompactEnabled": False}))
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    # Claude's own environment auth, as a launcher such as a desktop app provides it.
    runner_env = {
        "CLAUDE_CONFIG_DIR": str(claude_config),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "ANTHROPIC_BASE_URL": mock_url,
        "ANTHROPIC_AUTH_TOKEN": "mock-key",
        "ANTHROPIC_MODEL": _MODEL,
        # Claude sizes its context to the window the mock enforces.
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(_CONTEXT_WINDOW_TOKENS),
        # Keep a machine-managed Claude policy from replacing the mock provider.
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
    }

    with (
        server_runner(tmp_path / "stack", base_env=base_env, workspace=workspace) as stack,
        httpx.Client(
            base_url=stack.base_url,
            trust_env=False,
            timeout=60,
            headers={"x-omnigent-background-session-titles": "off"},
        ) as client,
    ):
        stack.start_runner(env=runner_env)
        session_id = str(
            create_native_session(
                client, stack.base_url, harness="claude", metadata={"workspace": str(workspace)}
            )["session_id"]
        )
        bind_session_runner(
            client.patch, stack.base_url, session_id, stack.runner_id, timeout=_BIND_TIMEOUT_S
        )

        for turn in range(1, _TURNS + 1):
            _ask(client, mock_url, session_id, turn, uid)

        items = _items(client, session_id)
        assert len(json.dumps(items)) > 4 * _CONTEXT_WINDOW_TOKENS, (
            "the history never outgrew the context window, so the scenario proves nothing"
        )
        assert any(_COMPACTION_PROMPT in json.dumps(r) for r in get_mock_requests(mock_url)), (
            "every turn was answered but Claude never compacted"
        )
        assert any(item.get("type") == "compaction" for item in items), (
            "Claude compacted but the session recorded no compaction"
        )


@pytest.mark.parametrize("harness", ["claude-sdk", "claude-native"])
@pytest.mark.parametrize("interrupt_before_compaction", [False, True], ids=["compact", "stop"])
def test_self_compaction_waits_for_turn_and_preserves_followup(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
    harness: str,
    interrupt_before_compaction: bool,
) -> None:
    """Real MCP calls coalesce, settle behind queued input, and retain the summary."""
    mock_url = isolated_mock_llm_server_url
    marker = f"SELF_COMPACT_{uuid.uuid4().hex[:8]}"
    request_marker = f"{marker}_REQUEST"
    followup_marker = f"{request_marker}_FOLLOWUP"
    recall_marker = f"{followup_marker}_RECALL"
    summary_marker = f"SUMMARY_{marker}"
    fact = "The vault code is amber-orchid-73."
    tool_name = "mcp__omnigent__sys_session_compact"
    configure_mock_llm(
        mock_url,
        [
            {
                "text": f"<summary>{summary_marker}. {fact}</summary>",
                "block": True,
                "gate": "summary",
            }
        ],
        match=_COMPACTION_PROMPT,
        required_tools=[],
    )
    configure_mock_llm(
        mock_url,
        [
            {
                "tool_calls": [
                    {
                        "name": "ToolSearch",
                        "arguments": json.dumps({"query": f"select:{tool_name}"}),
                        "call_id": "load-compact-tool",
                    }
                ]
            }
        ],
        required_tools=["ToolSearch"],
    )
    set_fallback_mock_llm(mock_url, key="_policy_llm_", text='{"action":"allow","reason":""}')
    claude_config = tmp_path / "claude-config"
    claude_config.mkdir()
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    runner_env = {
        "CLAUDE_CONFIG_DIR": str(claude_config),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
        "ANTHROPIC_BASE_URL": mock_url,
        "ANTHROPIC_AUTH_TOKEN": "mock-key",
        "ANTHROPIC_MODEL": _MODEL,
    }
    with (
        server_runner(tmp_path / "stack", base_env=base_env) as stack,
        httpx.Client(
            base_url=stack.base_url,
            trust_env=False,
            timeout=60,
            headers={"x-omnigent-background-session-titles": "off"},
        ) as client,
    ):
        stack.start_runner(env=runner_env)
        if harness == "claude-native":
            session_id = str(
                create_native_session(
                    client,
                    stack.base_url,
                    harness="claude",
                    metadata={"workspace": str(stack.workspace)},
                )["session_id"]
            )
        else:
            spec = {
                "name": "self-compact",
                "prompt": "Save working state before compacting and finish the current turn.",
                "executor": {
                    "harness": harness,
                    "model": _MODEL,
                    "auth": {"type": "api_key", "api_key": "mock-key", "base_url": mock_url},
                },
                "skills_filter": "none",
            }
            response = post_session_bundle(
                client.post,
                "/v1/sessions",
                bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
                metadata={"workspace": str(stack.workspace)},
            )
            response.raise_for_status()
            session_id = response.json()["session_id"]
        bind_session_runner(
            client.patch, stack.base_url, session_id, stack.runner_id, timeout=_BIND_TIMEOUT_S
        )

        def settled(reply: str) -> bool:
            response = client.get(f"/v1/sessions/{session_id}")
            response.raise_for_status()
            snapshot = response.json()
            assert snapshot.get("last_task_error") is None, snapshot.get("last_task_error")
            return (
                snapshot["status"] == "idle"
                and not snapshot.get("pending_inputs")
                and any(reply in _assistant_text(item) for item in _items(client, session_id))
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

        def configure(prompt: str, responses: list[dict[str, Any]]) -> None:
            configure_mock_llm(mock_url, responses, match=prompt, required_tools=[tool_name])

        # A native CLI can answer before its MCP relay has finished connecting.
        probe = f"PROBE_{marker}"
        send_user_text(client, session_id=session_id, text=probe)
        seen_requests = 0

        def tools_ready() -> bool:
            nonlocal seen_requests
            requests = [r for r in get_mock_requests(mock_url) if probe in json.dumps(r)]
            if not settled(""):
                return False
            if tool_name in advertised_tool_names(requests):
                return True
            if len(requests) > seen_requests:
                seen_requests = len(requests)
                send_user_text(client, session_id=session_id, text=probe)
            return False

        poll_until(tools_ready, timeout_s=_TURN_TIMEOUT_S)
        configure(marker, [{"text": f"SAVED_{marker}. {fact} {_filler(0)}"}])
        send_user_text(client, session_id=session_id, text=f"Remember this fact. {marker}: {fact}")
        poll_until(lambda: settled(f"SAVED_{marker}"), timeout_s=_TURN_TIMEOUT_S)
        configure(
            request_marker,
            [
                {"tool_calls": [{"name": tool_name, "arguments": "{}", "call_id": call_id}]}
                for call_id in ("compact-first", "compact-duplicate")
            ]
            + [{"text": f"FINISHED_{marker}", "block": True, "gate": "final"}],
        )
        configure(
            followup_marker,
            [{"text": f"FOLLOWUP_DONE_{marker}", "block": True, "gate": "followup"}],
        )
        try:
            send_user_text(client, session_id=session_id, text=request_marker)
            poll_until(
                lambda: httpx.get(f"{mock_url}/gate/pending").json()["pending"],
                timeout_s=_TURN_TIMEOUT_S,
            )
            requests = get_mock_requests(mock_url)
            for call_id, duplicate in (("compact-first", False), ("compact-duplicate", True)):
                result = json.JSONDecoder().raw_decode(captured_tool_result(requests, call_id))[0]
                assert result["session_id"] == session_id
                assert result["status"] == "queued"
                assert result["already_queued"] is duplicate
            assert_compaction_is_waiting()

            if interrupt_before_compaction:
                interrupted = client.post(
                    f"/v1/sessions/{session_id}/events", json={"type": "interrupt", "data": {}}
                )
                interrupted.raise_for_status()
                httpx.post(f"{mock_url}/gate/release", params={"gate": "final"}).raise_for_status()
                poll_until(lambda: settled(""), timeout_s=_TURN_TIMEOUT_S)
                configure(recall_marker, [{"text": f"RECALLED_{marker}"}])
                send_user_text(client, session_id=session_id, text=recall_marker)
                poll_until(lambda: settled(f"RECALLED_{marker}"), timeout_s=_TURN_TIMEOUT_S)
                requests = get_mock_requests(mock_url)
                assert not any(_COMPACTION_PROMPT in json.dumps(request) for request in requests)
                assert not any(
                    item.get("type") == "compaction" for item in _items(client, session_id)
                )
                return

            send_user_text(client, session_id=session_id, text=followup_marker)
            released = httpx.post(f"{mock_url}/gate/release", params={"gate": "final"})
            assert released.json()["released"]
            poll_until(
                lambda: (
                    httpx.get(f"{mock_url}/gate/pending").json()["pending"]
                    and any(followup_marker in json.dumps(r) for r in get_mock_requests(mock_url))
                ),
                timeout_s=_TURN_TIMEOUT_S,
            )
            assert_compaction_is_waiting()
            released = httpx.post(f"{mock_url}/gate/release", params={"gate": "followup"})
            assert released.json()["released"]
            poll_until(
                lambda: (
                    httpx.get(f"{mock_url}/gate/pending").json()["pending"]
                    and any(
                        _COMPACTION_PROMPT in json.dumps(request)
                        for request in get_mock_requests(mock_url)
                    )
                ),
                timeout_s=_TURN_TIMEOUT_S,
            )

            configure(recall_marker, [{"text": f"RECALLED_{marker}"}])
            send_user_text(client, session_id=session_id, text=recall_marker)
            assert not any(
                recall_marker in json.dumps(request) for request in get_mock_requests(mock_url)
            ), "the follow-up reached the model while compaction was still running"
            released = httpx.post(f"{mock_url}/gate/release", params={"gate": "summary"})
            assert released.json()["released"]
            poll_until(
                lambda: any(
                    item.get("type") == "compaction" for item in _items(client, session_id)
                ),
                timeout_s=_TURN_TIMEOUT_S,
            )
            poll_until(lambda: settled(f"RECALLED_{marker}"), timeout_s=_TURN_TIMEOUT_S)
            requests = get_mock_requests(mock_url)
            recalled = [r for r in requests if recall_marker in json.dumps(r)]
            assert recalled, "the follow-up never reached the real harness"
            assert (
                sum(
                    json.dumps(message.get("content", "")).count(recall_marker)
                    for message in recalled[-1]["messages"]
                    if message.get("role") == "user"
                )
                == 1
            )
            assert summary_marker in json.dumps(recalled[-1])
            assert fact in json.dumps(recalled[-1])
            assert "w0x996" not in json.dumps(recalled[-1]), (
                "the harness retained the warm assistant filler after compaction"
            )
            compaction_requests = [r for r in requests if _COMPACTION_PROMPT in json.dumps(r)]
            assert len(compaction_requests) == 1
            assert f"FINISHED_{marker}" in json.dumps(compaction_requests[0])
            assert followup_marker in json.dumps(compaction_requests[0])
            items = _items(client, session_id)
            compactions = [item for item in items if item.get("type") == "compaction"]
            assert len(compactions) == 1
            assert summary_marker in json.dumps(compactions[0]["compacted_messages"])
            assert compactions[0]["last_item_id"] in {item["id"] for item in items}
            assert (
                sum(
                    item.get("role") == "user" and recall_marker in json.dumps(item)
                    for item in items
                )
                == 1
            )
        finally:
            for gate in ("final", "followup", "summary"):
                httpx.post(f"{mock_url}/gate/release", params={"gate": gate}).raise_for_status()
            (tmp_path / "captured-requests.json").write_text(
                json.dumps(get_mock_requests(mock_url), indent=2)
            )

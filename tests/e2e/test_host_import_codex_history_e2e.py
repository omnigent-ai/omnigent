"""E2E: Host-backed Codex history stays complete during import and live mirroring.

Fork and revert lineage, the item cap, and transcripts above 2 MiB are covered by the
loader tests in tests/test_session_import.py.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from collections.abc import Generator
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.codex_native import forwarder as codex_native_forwarder
from omnigent.inner.databricks_executor import DatabricksAuthError
from tests._helpers.codex_rollout import (
    CodexRollout,
    CodexThreadRow,
    codex_message,
    write_codex_thread_store,
)
from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session
from tests.harnesses.codex_native.session._support import (
    _agent_message_event,
    _FakeCodexAppServerClient,
    _write_forwarder_bridge,
)

pytestmark = pytest.mark.timeout(300)

_HOST_ENV_STRIP = ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "QWEN_HOME", "PI_CODING_AGENT_DIR")
_MESSAGE_COUNT = 12
_COMPACTED_AFTER = (4, 8)


def _seed_codex_home(home: Path) -> str:
    """Write a ``~/.codex`` holding one archived thread with two compactions; return its id."""
    codex = home / ".codex"
    thread_id = str(uuid.uuid4())
    rollout = CodexRollout(thread_id, cwd="/repo", source="vscode", history_mode="paginated")
    for number in range(1, _MESSAGE_COUNT + 1):
        text = f"message {number}"
        if number % 2 == 1:
            rollout.append("turn_context", {"turn_id": f"turn_{(number + 1) // 2}"})
            rollout.append("response_item", codex_message("user", text))
        else:
            rollout.append("response_item", codex_message("assistant", text))
        if number in _COMPACTED_AFTER:
            summary = f"Summary of the first {number} messages."
            rollout.append(
                "compacted",
                {"message": summary, "replacement_history": [codex_message("user", summary)]},
            )
    # `codex archive` moves the rollout under archived_sessions/ and sets threads.archived.
    path = codex / "archived_sessions" / f"rollout-2026-10-02T11-00-00-{thread_id}.jsonl"
    rollout.write(path)
    write_codex_thread_store(
        codex, [CodexThreadRow(thread_id, "message 1", "message 1", path, archived=True)]
    )
    return thread_id


def test_import_keeps_a_compacted_archived_thread_whole(
    live_server: str, http_client: httpx.Client, tmp_path: Path
) -> None:
    """Every message and compaction baseline crosses host, tunnel and store; it stays archived."""
    thread_id = _seed_codex_home(tmp_path / "home")
    with isolated_host(tmp_path, live_server, env=dict.fromkeys(_HOST_ENV_STRIP)) as host:
        host.wait_online(http_client)
        response = http_client.post(
            "/v1/imports/local",
            json={"host_id": host.host_id, "source": "codex", "session_id": thread_id},
            timeout=120.0,
        )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["imported"] == 1, result
    session_id = result["sessions"][0]["session_id"]
    page = http_client.get(
        f"/v1/sessions/{session_id}/items", params={"limit": 100, "order": "asc"}, timeout=30
    )
    page.raise_for_status()
    items = page.json()["data"]
    texts = [
        block["text"]
        for item in items
        if item.get("type") == "message" and not item.get("is_meta")
        for block in item.get("content") or []
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    ]
    assert texts == [f"message {number}" for number in range(1, _MESSAGE_COUNT + 1)]
    # Each compaction keeps its baseline, which a cold resume rebuilds from.
    summaries = [f"Summary of the first {number} messages." for number in _COMPACTED_AFTER]
    compactions = [item for item in items if item.get("type") == "compaction"]
    assert [item["summary"] for item in compactions] == summaries
    assert [item["compacted_messages"] for item in compactions] == [
        [codex_message("user", summary)] for summary in summaries
    ]
    session = http_client.get(
        f"/v1/sessions/{session_id}",
        params={"include_items": "false", "include_liveness": "false"},
        timeout=30,
    )
    session.raise_for_status()
    assert session.json()["archived"] is True


@pytest.mark.timeout(120)
def test_codex_user_post_recovers_before_assistant_is_persisted(tmp_path: Path) -> None:
    """A credential lookup fault cannot let an assistant overtake its owned user item."""
    base_env = {
        name: os.environ[name]
        for name in ("PATH", "LANG", "TMPDIR", "OMNIGENT_HARNESS_TMP_PARENT")
        if name in os.environ
    }
    # Keep real Host registration while suppressing unrelated inventories and native prewarm.
    host_bootstrap = """
from omnigent.host import connect
connect.configured_harness_map = dict
connect.gateway_inference_map = dict
connect.HostProcess._ensure_model_options_prewarm = lambda self: None
from omnigent.host._daemon_entry import main
main()
"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with (
        isolated_local_server(tmp_path / "server", base_env=base_env) as base_url,
        httpx.Client(base_url=base_url, timeout=30, trust_env=False) as server_client,
        isolated_host(
            tmp_path / "host",
            base_url,
            base_env=base_env,
            command=[sys.executable, "-c", host_bootstrap, "--server", base_url],
            ready=lambda host: host.wait_online(server_client, require_readiness=False),
        ) as host,
    ):
        try:
            session_id = str(
                create_native_session(
                    server_client,
                    base_url,
                    harness="codex",
                    metadata={"workspace": str(workspace), "host_id": host.host_id},
                )["session_id"]
            )
            thread_id, turn_id = "thread_123", "turn_123"
            source_id = f"{thread_id}:{turn_id}:msg_user_live"
            user_text, assistant_text = "original local question", "local answer"
            bridge_dir = tmp_path / "bridge"
            bridge_dir.mkdir()
            _write_forwarder_bridge(
                bridge_dir,
                active_turn_id=turn_id,
                session_id=session_id,
                thread_id=thread_id,
            )

            class OneCredentialLookupFailure(httpx.Auth):
                requires_request_body = True

                def __init__(self) -> None:
                    self.failed = False
                    self.user_attempts: list[dict[str, Any]] = []

                def auth_flow(
                    self, request: httpx.Request
                ) -> Generator[httpx.Request, httpx.Response, None]:
                    if request.method == "POST" and request.url.path == (
                        f"/v1/sessions/{session_id}/events"
                    ):
                        payload = json.loads(request.content)
                        data = payload.get("data", {})
                        if (
                            payload.get("type") == "external_conversation_item"
                            and data.get("source_id") == source_id
                            and data.get("item_data", {}).get("role") == "user"
                        ):
                            self.user_attempts.append(payload)
                            if not self.failed:
                                self.failed = True
                                raise DatabricksAuthError(
                                    "simulated local credential lookup fault"
                                )
                    yield request

            fault = OneCredentialLookupFailure()
            native_client = _FakeCodexAppServerClient(
                response={
                    "result": {
                        "thread": {
                            "id": thread_id,
                            "turns": [
                                {
                                    "id": turn_id,
                                    "items": [
                                        {
                                            "type": "userMessage",
                                            "id": "item-1",
                                            "content": [{"type": "text", "text": user_text}],
                                        }
                                    ],
                                }
                            ],
                        }
                    }
                }
            )
            state = codex_native_forwarder._CodexForwarderState(
                parent_session_id=session_id,
                codex_client=native_client,  # type: ignore[arg-type]
            )
            user_event = {
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {
                        "type": "userMessage",
                        "id": "msg_user_live",
                        "content": [{"type": "text", "text": user_text}],
                    },
                },
            }

            async def drive() -> None:
                token = codex_native_forwarder._dead_letter_dir.set(bridge_dir)
                codex_native_forwarder._reset_forward_health()
                try:
                    async with (
                        httpx.AsyncClient(
                            base_url=base_url, auth=fault, timeout=30, trust_env=False
                        ) as client,
                        AsyncExitStack() as cleanup,
                    ):
                        cleanup.push_async_callback(native_client.close)
                        tracker = codex_native_forwarder._CodexElicitationTaskTracker()
                        cleanup.push_async_callback(tracker.close)
                        usage = codex_native_forwarder._SessionUsageCoalescer(client, session_id)
                        cleanup.push_async_callback(usage.close)

                        async def deliver(event: dict[str, Any]) -> None:
                            await codex_native_forwarder._handle_event(
                                client,
                                session_id=session_id,
                                bridge_dir=bridge_dir,
                                event=event,
                                usage_coalescer=usage,
                                elicitation_tracker=tracker,
                                expected_thread_id=thread_id,
                                codex_client=native_client,  # type: ignore[arg-type]
                                forwarder_state=state,
                            )

                        async with asyncio.timeout(20):
                            # Match the supervisor's continuation after an event failure.
                            with suppress(DatabricksAuthError):
                                await deliver(user_event)
                            await deliver(
                                _agent_message_event(
                                    turn_id,
                                    "msg_agent_live",
                                    assistant_text,
                                    thread_id=thread_id,
                                )
                            )
                finally:
                    codex_native_forwarder._dead_letter_dir.reset(token)
                    codex_native_forwarder._reset_forward_health()

            asyncio.run(drive())
            page = server_client.get(
                f"/v1/sessions/{session_id}/items", params={"limit": 100, "order": "asc"}
            )
            page.raise_for_status()
            items_page = page.json()
            assert items_page["has_more"] is False
            messages = [item for item in items_page["data"] if item.get("type") == "message"]
            assert [item["role"] for item in messages] == ["user", "assistant"]
            assert [[block["text"] for block in item["content"]] for item in messages] == [
                [user_text],
                [assistant_text],
            ]
            expected_id = uuid.uuid5(
                uuid.NAMESPACE_URL, f"omnigent-external-item:{session_id}:{source_id}"
            )
            assert uuid.UUID(messages[0]["id"]) == expected_id
            assert fault.failed and len(fault.user_attempts) == 2
            assert fault.user_attempts[0] == fault.user_attempts[1]
            assert not (bridge_dir / "dead_letter.jsonl").exists()
        finally:
            cache_dir = host.home / ".omnigent" / "cache"
            for name in ("codex-model-probe", "model-catalogs"):
                assert not (cache_dir / name).exists()

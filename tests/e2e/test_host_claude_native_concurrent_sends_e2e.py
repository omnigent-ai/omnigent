"""Concurrent web sends to a claude-native host session each settle by their own record.

Opt-in like ``test_host_claude_native_e2e.py`` (``OMNIGENT_E2E_CLAUDE_NATIVE=1``):
a real server, a real host daemon and a logged-in Claude Code. Two messages are
posted at the same moment, so the runner may hand them to Claude in either order
and their transcript records may come back in either order. Each must appear once,
be answered, and leave no "never recorded" error.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from tests.e2e.test_host_claude_native_e2e import (
    _claude_native_agent_id,
    _online_host_id,
    _poll_for_assistant_marker,
    _spawn_host_daemon,
    _workspace_trusted_in_claude_config,
)

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("OMNIGENT_E2E_CLAUDE_NATIVE") != "1",
        reason="needs a logged-in Claude Code; set OMNIGENT_E2E_CLAUDE_NATIVE=1",
    ),
    pytest.mark.skipif(shutil.which("claude") is None, reason="claude not on PATH"),
    pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH"),
]


def _send(
    base_url: str, session_id: str, text: str, extra: list[dict[str, str]] | None = None
) -> None:
    content = [{"type": "input_text", "text": text}, *(extra or [])]
    with httpx.Client(base_url=base_url, timeout=60.0) as client:
        client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "message", "data": {"role": "user", "content": content}},
        ).raise_for_status()


def _start_session(http_client: httpx.Client, live_server: str, workspace: Path) -> str:
    host_id = _online_host_id(http_client, timeout=30.0)
    create = http_client.post(
        "/v1/sessions",
        json={
            "agent_id": _claude_native_agent_id(http_client),
            "host_id": host_id,
            "workspace": str(workspace),
        },
        timeout=60.0,
    )
    create.raise_for_status()
    session_id = create.json()["id"]
    warm = f"WARM_{uuid.uuid4().hex[:6].upper()}"
    _send(live_server, session_id, f"Reply with exactly one word: {warm}")
    _poll_for_assistant_marker(http_client, session_id=session_id, marker=warm, timeout=180.0)
    return session_id


def _session_items(http_client: httpx.Client, session_id: str) -> list[dict[str, object]]:
    resp = http_client.get(
        f"/v1/sessions/{session_id}/items",
        params={"limit": 100, "order": "asc"},
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json().get("data", [])


def test_concurrent_web_sends_each_settle_without_a_missing_record_error(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "cn_concurrent_ws"
    workspace.mkdir()
    with _workspace_trusted_in_claude_config(workspace):
        daemon = _spawn_host_daemon(tmp_path=tmp_path, live_server=live_server)
        try:
            host_id = _online_host_id(http_client, timeout=30.0)
            create = http_client.post(
                "/v1/sessions",
                json={
                    "agent_id": _claude_native_agent_id(http_client),
                    "host_id": host_id,
                    "workspace": str(workspace),
                },
                timeout=60.0,
            )
            create.raise_for_status()
            session_id = create.json()["id"]
            warm = f"WARM_{uuid.uuid4().hex[:6].upper()}"
            _send(live_server, session_id, f"Reply with exactly one word: {warm}")
            _poll_for_assistant_marker(
                http_client, session_id=session_id, marker=warm, timeout=180.0
            )

            texts: list[str] = []
            for _round in range(3):
                markers = [f"PAIR_{uuid.uuid4().hex[:6].upper()}" for _ in range(2)]
                round_texts = [f"Reply with exactly one word: {m}" for m in markers]
                texts.extend(round_texts)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    list(pool.map(lambda t: _send(live_server, session_id, t), round_texts))
                for marker in markers:
                    _poll_for_assistant_marker(
                        http_client, session_id=session_id, marker=marker, timeout=240.0
                    )

            resp = http_client.get(
                f"/v1/sessions/{session_id}/items",
                params={"limit": 100, "order": "asc"},
                timeout=30.0,
            )
            resp.raise_for_status()
            items = resp.json().get("data", [])
            user_items = [json.dumps(i) for i in items if i.get("role") == "user"]
            for text in texts:
                assert sum(text in item for item in user_items) == 1, (text, user_items)
            assert "native_prompt_not_recorded" not in json.dumps(items)
        finally:
            daemon.send_signal(signal.SIGTERM)
            try:
                daemon.wait(timeout=5)
            except subprocess.TimeoutExpired:
                daemon.kill()


def test_web_send_handed_over_after_a_later_one_is_not_reported_missing(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
) -> None:
    """
    The server forwards a message only after loading its attachment, so a plain
    message sent right after a message with a large attached file reaches Claude
    first. The earlier message's record then arrives after the later one's.
    """
    workspace = tmp_path / "cn_reorder_ws"
    workspace.mkdir()
    with _workspace_trusted_in_claude_config(workspace):
        daemon = _spawn_host_daemon(tmp_path=tmp_path, live_server=live_server)
        try:
            session_id = _start_session(http_client, live_server, workspace)
            upload = http_client.post(
                f"/v1/sessions/{session_id}/resources/files",
                files={"file": ("notes.txt", b"x" * (9 * 1024 * 1024), "text/plain")},
                timeout=120.0,
            )
            upload.raise_for_status()
            file_block = {"type": "input_file", "file_id": upload.json()["id"]}
            slow, fast = (f"ORDER_{uuid.uuid4().hex[:6].upper()}" for _ in range(2))
            slow_text = f"Do not open the attached file. Reply with exactly one word: {slow}"
            fast_text = f"Reply with exactly one word: {fast}"
            with ThreadPoolExecutor(max_workers=2) as pool:
                sent_slow = pool.submit(_send, live_server, session_id, slow_text, [file_block])
                time.sleep(0.05)
                sent_fast = pool.submit(_send, live_server, session_id, fast_text)
                sent_slow.result()
                sent_fast.result()
            for marker in (fast, slow):
                _poll_for_assistant_marker(
                    http_client, session_id=session_id, marker=marker, timeout=240.0
                )
            items = _session_items(http_client, session_id)
            users = [json.dumps(i) for i in items if i.get("role") == "user"]
            assert sum(slow_text in u for u in users) == 1, users
            assert sum(fast_text in u for u in users) == 1, users
            assert "native_prompt_not_recorded" not in json.dumps(items)
        finally:
            daemon.send_signal(signal.SIGTERM)
            try:
                daemon.wait(timeout=5)
            except subprocess.TimeoutExpired:
                daemon.kill()

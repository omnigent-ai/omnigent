"""A Factory mandate edit reaches a running pi-native session on its next turn.

A real Omnigent server, a connected host and its runner, Pi and its tmux terminal run
a Factory project session against the e2e mock model. The mandate is edited through
the project settings API while Pi stays up. A later turn's model request must carry
the new mandate in the block the launch named, and the session's transcript must show
only what the person typed.
"""

from __future__ import annotations

import json
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.native.native_coding_agents import PI_NATIVE_AGENT_NAME
from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.session import send_user_text
from tests.e2e._harness_probes import skip_if_harness_cli_missing
from tests.e2e.conftest import configure_mock_llm, get_mock_requests

_SELECTION = "omnigent/gpt-4o-mini"
# An edit takes effect at the next turn after the runner hears it, which follows the
# settings response in the background; a few turns bound that without a fixed sleep.
_TURNS_AFTER_EDIT = 4
_TURN_TIMEOUT_S = 120
_BLOCK = re.compile(
    r'<omnigent-project-instructions nonce="[0-9a-f]{32}" input="[0-9a-f]{32}">'
    r"(.*?)</omnigent-project-instructions>",
    re.S,
)

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.timeout(600),
    pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux for the Pi terminal"),
]


def _wait(check: Any, description: str, timeout: float = _TURN_TIMEOUT_S) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {description}")


def _ok(response: httpx.Response) -> Any:
    assert response.is_success, (response.request.url, response.status_code, response.text)
    return response.json()


def _prompt(label: str) -> str:
    # The mock prefers the longest matching token, so equal lengths let a request
    # that replays earlier turns route by its newest prompt.
    return f"{label:-<12}-{uuid.uuid4().hex}"


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(
        part.get("text", "")
        for part in content or []
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    )


def _last_user_text(request: dict[str, Any]) -> str:
    messages = request.get("messages") or request.get("input") or []
    users = [m for m in messages if isinstance(m, dict) and m.get("role") == "user"]
    return _text(users[-1].get("content")) if users else ""


def _items(client: httpx.Client, session_id: str) -> list[dict[str, Any]]:
    return _ok(
        client.get(f"/v1/sessions/{session_id}/items", params={"limit": 200, "order": "asc"})
    )["data"]


def _texts(items: list[dict[str, Any]], role: str) -> list[str]:
    return [
        _text(item.get("content"))
        for item in items
        if item.get("type") == "message" and item.get("role") == role
    ]


def test_a_mandate_edit_reaches_a_running_pi_session(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    skip_if_harness_cli_missing("pi")
    mock_url = isolated_mock_llm_server_url
    host_config = {
        "providers": {
            "mock-gateway": {
                "kind": "gateway",
                "default": "pi",
                "openai": {
                    "base_url": f"{mock_url}/v1",
                    "api_key": "test-only",
                    "models": {"pi": "gpt-4o-mini"},
                },
            }
        }
    }
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    old_marker = f"old-mandate-{uuid.uuid4().hex}"
    new_marker = f"new-mandate-{uuid.uuid4().hex}"
    with (
        isolated_local_server(
            tmp_path / "server", env={"OMNIGENT_FEATURES": "factory"}, poll_interval=0.1
        ) as base_url,
        isolated_host(tmp_path / "host", base_url, config=host_config) as host,
        httpx.Client(base_url=base_url, trust_env=False, timeout=60) as client,
    ):
        host.wait_online(client, timeout=180)
        project_id = _ok(
            client.post(
                "/v1/projects",
                json={
                    "name": "Live mandate",
                    "factory_enabled": True,
                    "config": {"host_id": host.host_id, "workspace": str(workspace)},
                },
            )
        )["id"]
        _ok(client.put(f"/v1/projects/{project_id}/factory", json={"enabled": True}))
        settings_url = f"/v1/projects/{project_id}/factory/settings"
        _ok(client.patch(settings_url, json={"mandate": f"Follow {old_marker}."}))

        agents = _ok(client.get("/v1/agents"))["data"]
        agent_id = next(a["id"] for a in agents if a["name"] == PI_NATIVE_AGENT_NAME)
        session_id = str(
            _ok(
                client.post(
                    "/v1/sessions",
                    json={
                        "agent_id": agent_id,
                        "host_id": host.host_id,
                        "workspace": str(workspace),
                        "model_override": _SELECTION,
                        "project_id": project_id,
                    },
                )
            )["id"]
        )
        _wait(
            lambda: any(
                resource.get("id") == "terminal_pi_main"
                for resource in (
                    client.get(f"/v1/sessions/{session_id}/resources").json().get("data") or []
                )
            ),
            "Pi's terminal",
        )
        _wait(
            lambda: _ok(client.get(f"/v1/sessions/{session_id}")).get("external_session_id"),
            "Pi's session",
        )

        def idle() -> bool:
            return _ok(client.get(f"/v1/sessions/{session_id}")).get("status") == "idle"

        def turn(prompt: str) -> dict[str, Any]:
            reply = f"reply-{uuid.uuid4().hex}"
            configure_mock_llm(mock_url, [{"text": reply}], match=prompt)
            send_user_text(client, session_id=session_id, text=prompt)
            sent = _wait(
                lambda: next(
                    (
                        request
                        for request in reversed(get_mock_requests(mock_url))
                        if prompt in _last_user_text(request)
                    ),
                    None,
                ),
                f"Pi's request for {prompt}",
            )
            _wait(
                lambda: reply in _texts(_items(client, session_id), "assistant") and idle(),
                f"the reply to {prompt}",
            )
            return sent

        first = turn(_prompt("first"))
        # Positive control: the launch carried the project's mandate.
        assert old_marker in json.dumps(first)
        assert new_marker not in json.dumps(first)

        _ok(client.patch(settings_url, json={"mandate": f"Follow {new_marker}."}))
        prompts: list[str] = []
        carried: tuple[str, dict[str, Any]] | None = None
        for _ in range(_TURNS_AFTER_EDIT):
            prompt = _prompt("after-edit")
            prompts.append(prompt)
            sent = turn(prompt)
            if new_marker in json.dumps(sent):
                carried = (prompt, sent)
                break
        assert carried is not None, (
            f"No model request in {_TURNS_AFTER_EDIT} turns after the edit carried the new "
            f"mandate; last user message: {_last_user_text(sent)!r}"
        )
        prompt, sent = carried
        # The update rides the person's own message, in the block the launch named.
        last_input = _last_user_text(sent)
        block = _BLOCK.search(last_input)
        assert block is not None and new_marker in block.group(1), last_input
        assert old_marker not in block.group(1)
        assert last_input.rstrip().endswith(prompt)
        # The transcript shows each message as typed, without the block.
        user_texts = _texts(_items(client, session_id), "user")
        assert user_texts[-len(prompts) :] == prompts, user_texts
        assert not any("omnigent-project-instructions" in text for text in user_texts)

        # Delivered once: the next turn carries no block.
        after = turn(_prompt("settled"))
        assert "omnigent-project-instructions" not in _last_user_text(after)

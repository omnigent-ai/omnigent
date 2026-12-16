"""``attach`` never lets a server-supplied wrapper label make this machine a host."""

from typing import Any

import click
import pytest

from omnigent import chat
from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS

BASE_URL = "https://omnigent.example.com"
SESSION_ID = "conv_attach123"


class _Response:
    def __init__(self, body: dict[str, Any]) -> None:
        self.status_code = 200
        self._body = body

    def json(self) -> dict[str, Any]:
        return self._body


class _Stop(Exception):
    """Ends ``_chat_with_server`` right after the redirect decision."""


def _session(labels: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "id": SESSION_ID,
        "runner_id": "runner_0123456789abcdef",
        "runner_online": True,
        "agent_name": "polly",
        "harness": "codex",
        "labels": labels or {},
    }


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Serves one session snapshot and records what ``attach`` goes on to do."""
    state: dict[str, Any] = {"body": _session(), "chat_calls": [], "hooks": []}
    monkeypatch.setattr(chat, "_server_get", lambda *_a, **_k: _Response(state["body"]))
    monkeypatch.setattr(chat, "_remote_headers", lambda **_k: {})
    monkeypatch.setattr(chat, "_chat_with_server", lambda *a, **k: state["chat_calls"].append(k))

    def record_hook(key: str, name: str) -> None:
        state["hooks"].append((key, name))

    monkeypatch.setattr(chat, "resolve_hook_for_key", record_hook)
    return state


@pytest.mark.parametrize("agent", NATIVE_CODING_AGENTS, ids=lambda agent: agent.key)
def test_attach_refuses_a_native_wrapper_session_without_starting_it(server, agent) -> None:
    server["body"] = _session({chat._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: agent.wrapper_label})

    with pytest.raises(click.ClickException) as raised:
        chat.run_attach(base_url=BASE_URL, conversation_id=SESSION_ID)

    message = raised.value.message
    assert "would make this machine a host" in message
    assert f"{agent.key} --server {BASE_URL} --resume {SESSION_ID}" in message
    assert server["chat_calls"] == []
    assert server["hooks"] == []


def test_attach_without_a_wrapper_label_co_drives_as_before(server) -> None:
    chat.run_attach(base_url=BASE_URL, conversation_id=SESSION_ID)

    assert len(server["chat_calls"]) == 1
    assert server["chat_calls"][0]["attach_only"] is True
    assert server["chat_calls"][0]["resume_conversation_id"] == SESSION_ID


def test_attach_with_an_unknown_wrapper_label_co_drives_as_before(server) -> None:
    server["body"] = _session({chat._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: "not-a-wrapper"})

    chat.run_attach(base_url=BASE_URL, conversation_id=SESSION_ID)

    assert len(server["chat_calls"]) == 1


def test_attach_session_info_reads_the_wrapper_label(server) -> None:
    server["body"] = _session({chat._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: "codex-native-ui"})

    info = chat._attach_session_info(base_url=BASE_URL, conversation_id=SESSION_ID)

    assert info.wrapper_label == "codex-native-ui"


@pytest.fixture
def redirect_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def redirect(*, conversation_id: str, **_kwargs: Any) -> bool:
        calls.append(conversation_id)
        return True

    def stop(*_args: Any, **_kwargs: Any) -> None:
        raise _Stop

    monkeypatch.setattr(chat, "_redirect_native_resume_if_needed", redirect)
    monkeypatch.setattr(chat, "_discovery_get", stop)
    return calls


def test_attach_only_connect_never_reaches_the_native_redirect(redirect_calls) -> None:
    with pytest.raises(_Stop):
        chat._chat_with_server(BASE_URL, None, resume_conversation_id=SESSION_ID, attach_only=True)

    assert redirect_calls == []


def test_a_resume_that_is_not_attach_still_redirects_to_the_native_wrapper(redirect_calls) -> None:
    chat._chat_with_server(BASE_URL, None, resume_conversation_id=SESSION_ID)

    assert redirect_calls == [SESSION_ID]

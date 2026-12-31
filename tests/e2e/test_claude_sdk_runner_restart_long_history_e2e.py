"""A long claude-sdk session keeps answering after its runner restarts.

While the runner is up, the live Claude CLI compacts its own context, so a
session whose server-side history is larger than the model's context window
keeps working. A runner restart loses that CLI; the next turn must still fit
the window instead of failing with ``Prompt is too long``. When the restored
history exceeds the replay budget, its older context must be summarized and
persisted as a compaction item rather than silently dropped.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests._helpers.live_server import terminate_process
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    configure_mock_llm,
    get_mock_requests,
    poll_session_until_terminal,
    reset_mock_llm,
    send_user_message_to_session,
)

_MODEL = "claude-sonnet-4-20250514"
_CONTEXT_WINDOW_TOKENS = 100_000
_WARM_TURNS = 12
_REPLY_WORDS = 5_500
_COMPACTION_PROMPT = "Your task is to create a detailed summary of the conversation so far"
# Half of this window is a 10k-token replay budget, below Claude Code's own auto-compact point.
_SMALL_WINDOW_TOKENS = 20_000
_LONG_REPLY_WORDS = 1_600
_LONG_TURNS = 4
_FACT = "the project code name is BLUEHERON"
# Both carriers of the fact outrank the compaction prompt as mock match tokens.
_FACT_MESSAGE = f"Remember this for the rest of our conversation: {_FACT}."
_KNOWN_REPLY = f"From earlier in this conversation, I was told that {_FACT}."
_UNKNOWN_REPLY = "I don't know the project code name."
_OMITTED_MARKER = "[Earlier messages omitted to fit the model's context window"


def _filler(turn: int, words: int = _REPLY_WORDS) -> str:
    return " ".join(f"w{turn}x{index % 997}" for index in range(words))


def _ask(
    client: httpx.Client,
    mock_url: str,
    session_id: str,
    token: str,
    reply: str,
    *,
    content: str | None = None,
) -> dict[str, Any]:
    configure_mock_llm(mock_url, [{"text": reply}] * 3, match=token)
    response_id = send_user_message_to_session(
        client, session_id=session_id, content=content or f"Continue the filler. {token}"
    )
    return poll_session_until_terminal(
        client, session_id=session_id, response_id=response_id, timeout=240
    )


def _runner_online(client: httpx.Client, runner_id: str) -> bool:
    return bool(client.get(f"/v1/runners/{runner_id}/status").json().get("online"))


def _restart_runner(
    client: httpx.Client, stack: ServerRunner, runner_env: dict[str, str] | None = None
) -> None:
    terminate_process(stack.runner)
    poll_until(lambda: not _runner_online(client, stack.runner_id), timeout_s=60)
    stack.runner = None
    stack.start_runner(env=runner_env)


def _create_session(
    client: httpx.Client, stack: ServerRunner, spec: dict[str, Any], filename: str
) -> str:
    bundle = bundle_files({filename: yaml.safe_dump(spec).encode()})
    created = post_session_bundle(client.post, "/v1/sessions", bundle)
    created.raise_for_status()
    session_id = created.json()["session_id"]
    bind_session_runner(client.patch, "", session_id, stack.runner_id)
    return session_id


def _create_small_window_session(client: httpx.Client, stack: ServerRunner, mock_url: str) -> str:
    # Only a versioned config.yaml carries executor.context_window to the harness.
    spec = {
        "spec_version": 1,
        "name": f"small-window-claude-sdk-{uuid.uuid4().hex[:6]}",
        "instructions": "You are a terse assistant.",
        "executor": {
            "type": "omnigent",
            "model": _MODEL,
            "context_window": _SMALL_WINDOW_TOKENS,
            "config": {"harness": "claude-sdk"},
            "auth": {"type": "api_key", "api_key": "mock-key", "base_url": mock_url},
        },
    }
    return _create_session(client, stack, spec, "config.yaml")


def _compactions(client: httpx.Client, session_id: str) -> list[dict[str, Any]]:
    items = client.get(f"/v1/sessions/{session_id}").json()["items"]
    return [item for item in items if item.get("type") == "compaction"]


def _summary(compaction: dict[str, Any]) -> str:
    data = compaction.get("data") if isinstance(compaction.get("data"), dict) else compaction
    return str(data.get("summary") or "").strip()


def _assert_completed(result: dict[str, Any], what: str, stack: ServerRunner) -> None:
    assert result["status"] == "completed", f"{what} failed: {result['error']}\n{stack.log_tail()}"


def _script_fact_aware_replies(mock_url: str) -> None:
    """Summaries and answers carry the fact only when the request does."""
    configure_mock_llm(
        mock_url,
        [{"text": "<summary>Earlier turns exchanged filler text.</summary>"}] * 3,
        match=_COMPACTION_PROMPT,
    )
    for carrier in (_FACT_MESSAGE, _KNOWN_REPLY):
        configure_mock_llm(mock_url, [{"text": _KNOWN_REPLY}] * 6, match=carrier)


def _compact(client: httpx.Client, session_id: str) -> None:
    def accepted() -> bool:
        response = client.post(
            f"/v1/sessions/{session_id}/events", json={"type": "compact", "data": {}}
        )
        return response.status_code == 202

    # A just-restarted runner rejects /compact until it has loaded the session's harness.
    poll_until(accepted, timeout_s=60, interval_s=2)


def _state_the_fact(
    client: httpx.Client, stack: ServerRunner, mock_url: str, session_id: str, uid: str
) -> None:
    token = f"fact-00-{uid}"
    stated = _ask(
        client, mock_url, session_id, token, "Noted.", content=f"{_FACT_MESSAGE} {token}"
    )
    _assert_completed(stated, "the first turn", stack)


def _outgrow_the_replay_budget(
    client: httpx.Client, stack: ServerRunner, mock_url: str, session_id: str, uid: str
) -> None:
    for turn in range(1, _LONG_TURNS + 1):
        token = f"fill-{turn:02d}-{uid}"
        long_turn = _ask(client, mock_url, session_id, token, _filler(turn, _LONG_REPLY_WORDS))
        _assert_completed(long_turn, f"long turn {turn}", stack)


def _ask_for_the_fact(
    client: httpx.Client, stack: ServerRunner, mock_url: str, session_id: str, uid: str
) -> str:
    reset_mock_llm(mock_url)
    _script_fact_aware_replies(mock_url)
    token = f"asks-01-{uid}"
    answer = _ask(
        client,
        mock_url,
        session_id,
        token,
        _UNKNOWN_REPLY,
        content=f"What is the project code name? {token}",
    )
    _assert_completed(answer, "the question after the client rebuild", stack)
    asked = [r for r in get_mock_requests(mock_url) if token in json.dumps(r)]
    assert asked, "the mock never received the question"
    return json.dumps(asked[-1])


def _replay_log_lines(stack: ServerRunner) -> list[str]:
    logs = sorted((stack.runner_home / ".omnigent" / "logs" / "harness").glob("*.log"))
    lines = [line for log in logs for line in log.read_text(errors="replace").splitlines()]
    replayed = [line for line in lines if "prior messages within" in line]
    return [line.split("ClaudeSDKExecutor: ")[-1] for line in replayed]


def _api_client(stack: ServerRunner) -> httpx.Client:
    return httpx.Client(
        base_url=stack.base_url,
        trust_env=False,
        timeout=60,
        headers={"x-omnigent-background-session-titles": "off"},
    )


def test_long_claude_sdk_session_answers_after_runner_restart(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    httpx.post(
        f"{mock_url}/mock/context_window", json={"max_input_tokens": _CONTEXT_WINDOW_TOKENS}
    ).raise_for_status()
    configure_mock_llm(
        mock_url,
        [{"text": "<summary>Earlier turns exchanged filler text.</summary>"}] * 10,
        match=_COMPACTION_PROMPT,
    )
    runner_env = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(_CONTEXT_WINDOW_TOKENS)}
    spec = {
        "name": "long-claude-sdk-session",
        "prompt": "You are a terse assistant.",
        "executor": {
            "harness": "claude-sdk",
            "model": _MODEL,
            "context_window": _CONTEXT_WINDOW_TOKENS,
            "auth": {"type": "api_key", "api_key": "mock-key", "base_url": mock_url},
        },
    }
    uid = uuid.uuid4().hex[:6]
    with (
        server_runner(tmp_path / "stack") as stack,
        _api_client(stack) as client,
    ):
        stack.start_runner(env=runner_env)
        session_id = _create_session(client, stack, spec, "long-claude-sdk-session.yaml")

        for turn in range(1, _WARM_TURNS + 1):
            warm = _ask(client, mock_url, session_id, f"warm-{turn:02d}-{uid}", _filler(turn))
            assert warm["status"] == "completed", (
                f"warm turn {turn} failed before any restart: {warm['error']}\n{stack.log_tail()}"
            )
        assert any(_COMPACTION_PROMPT in json.dumps(r) for r in get_mock_requests(mock_url)), (
            "the warm Claude CLI never compacted, so the history did not outgrow the window"
        )
        history = client.get(f"/v1/sessions/{session_id}").json()["items"]
        assert len(json.dumps(history)) > 4 * _CONTEXT_WINDOW_TOKENS

        _restart_runner(client, stack, runner_env)

        # Equal-length tokens let the mock route each turn by its newest token.
        after = _ask(client, mock_url, session_id, f"restart-1-{uid}", "Still here.")
        assert after["status"] == "completed", (
            f"the first turn after the runner restart failed: {after['error']}"
        )
        assert "Still here." in json.dumps(after["output"])
        follow_up = _ask(client, mock_url, session_id, f"restart-2-{uid}", "Still here too.")
        assert follow_up["status"] == "completed", (
            f"the follow-up turn after the runner restart failed: {follow_up['error']}"
        )
        assert "Still here too." in json.dumps(follow_up["output"])


def _replay_diagnosis(stack: ServerRunner, sent: str) -> str:
    return (
        f"omitted-messages marker sent: {_OMITTED_MARKER in sent}; "
        f"replay log: {_replay_log_lines(stack)}"
    )


@pytest.mark.parametrize("trigger", ["runner-restart", "effort-change"])
def test_rebuilt_client_summarizes_history_beyond_the_replay_budget(
    tmp_path: Path, isolated_mock_llm_server_url: str, trigger: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    uid = uuid.uuid4().hex[:6]
    with server_runner(tmp_path / "stack") as stack, _api_client(stack) as client:
        stack.start_runner()
        session_id = _create_small_window_session(client, stack, mock_url)
        _state_the_fact(client, stack, mock_url, session_id, uid)
        _outgrow_the_replay_budget(client, stack, mock_url, session_id, uid)
        assert not _compactions(client, session_id), "the live client compacted on its own"

        if trigger == "runner-restart":
            _restart_runner(client, stack)
        else:
            client.patch(
                f"/v1/sessions/{session_id}", json={"reasoning_effort": "low"}
            ).raise_for_status()
        request = _ask_for_the_fact(client, stack, mock_url, session_id, uid)

        diagnosis = _replay_diagnosis(stack, request)
        assert _FACT in request, f"the first message's fact never reached the model ({diagnosis})"
        assert _compactions(client, session_id), (
            f"the summarized history was not persisted as a compaction ({diagnosis})"
        )


def test_rebuilt_client_keeps_the_compaction_summary_beyond_the_replay_budget(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    uid = uuid.uuid4().hex[:6]
    with server_runner(tmp_path / "stack") as stack, _api_client(stack) as client:
        stack.start_runner()
        session_id = _create_small_window_session(client, stack, mock_url)
        _state_the_fact(client, stack, mock_url, session_id, uid)
        _script_fact_aware_replies(mock_url)
        _compact(client, session_id)
        poll_until(lambda: _compactions(client, session_id), timeout_s=120)
        assert _FACT in json.dumps(_compactions(client, session_id)[-1])
        reset_mock_llm(mock_url)
        _outgrow_the_replay_budget(client, stack, mock_url, session_id, uid)

        _restart_runner(client, stack)
        request = _ask_for_the_fact(client, stack, mock_url, session_id, uid)

        assert _FACT in request, (
            "the compaction summary was dropped from the rebuilt replay "
            f"({_replay_diagnosis(stack, request)})"
        )


def test_compact_on_a_rebuilt_client_summarizes_the_full_history(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    uid = uuid.uuid4().hex[:6]
    with server_runner(tmp_path / "stack") as stack, _api_client(stack) as client:
        stack.start_runner()
        session_id = _create_small_window_session(client, stack, mock_url)
        _state_the_fact(client, stack, mock_url, session_id, uid)
        _outgrow_the_replay_budget(client, stack, mock_url, session_id, uid)
        _restart_runner(client, stack)

        reset_mock_llm(mock_url)
        _script_fact_aware_replies(mock_url)
        _compact(client, session_id)

        def settled() -> bool:
            status = client.get(f"/v1/sessions/{session_id}").json().get("status")
            return bool(_compactions(client, session_id)) or (
                bool(get_mock_requests(mock_url)) and status == "idle"
            )

        poll_until(settled, timeout_s=180)
        with contextlib.suppress(AssertionError):
            poll_until(lambda: _compactions(client, session_id), timeout_s=10)
        sent = json.dumps(get_mock_requests(mock_url))
        compactions = _compactions(client, session_id)
        assert compactions and _FACT in json.dumps(compactions[-1]), (
            f"/compact on a rebuilt client did not summarize the full history "
            f"(compactions: {len(compactions)}; Claude Code compaction prompt sent: "
            f"{_COMPACTION_PROMPT in sent}; {_replay_diagnosis(stack, sent)})"
        )

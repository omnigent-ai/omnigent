"""
REPL pending-approval catch-up e2e tests.

User journeys, on an agent whose policy asks for approval of every message:

1. Attach the terminal REPL to a live session. Its live event stream
   (``GET /v1/sessions/{id}/stream``) is cut and every reopen fails with
   ``502 Bad Gateway``, as during a deploy or an ingress recycle. The user
   sends a message, and the approval prompt is published while the stream
   is down; then reopens are let through. Once the stream reopens, the prompt
   must appear on screen, once, and answering it must complete the turn.
2. A message is sent from another client and parks on the approval prompt.
   The user then runs ``omnigent attach``: the prompt the session is already
   waiting on must appear, and answering it must complete the turn.

The stream has no replay and approval prompts aren't transcript items, so
without a read of the session snapshot's ``pending_elicitations`` the turn
waits on a prompt the terminal never shows.

The stream fault is injected by the HTTP-aware proxy from
``test_repl_stream_gap_catch_up_e2e``.

Usage::

    python -m pytest tests/e2e/test_repl_stream_gap_pending_approval_e2e.py -v --timeout=300
"""

from __future__ import annotations

import os
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.terminal_screen import TerminalScreen
from tests.e2e.conftest import configure_mock_llm, find_free_port, reset_mock_llm
from tests.e2e.test_repl_stream_gap_catch_up_e2e import (
    _REPO_ROOT,
    _build_repl_env,
    _clean_exit,
    _StreamFaultProxy,
    _watch,
)

pexpect = pytest.importorskip("pexpect")

_APPROVAL = "approval required"


@dataclass
class _AskSession:
    proxy: _StreamFaultProxy
    proxy_url: str
    server_url: str
    session_id: str
    mock_url: str
    model: str


@pytest.fixture
def ask_session(mock_llm_server_url: str, tmp_path: Path) -> Iterator[_AskSession]:
    """Boot server + runner with an always-ask agent, create a session, front it with the proxy."""
    from omnigent.chat import _start_local_server, _stop_local_server, _wait_for_server

    suffix = uuid.uuid4().hex[:6]
    agent_name = f"ask-gap-{suffix}"
    model = f"mock-ask-gap-{suffix}"
    agent_yaml = tmp_path / f"{agent_name}.yaml"
    agent_yaml.write_text(
        yaml.safe_dump(
            {
                "name": agent_name,
                "prompt": "You are a terse test assistant.",
                "executor": {
                    "harness": "openai-agents",
                    "model": model,
                    "profile": "",
                    "auth": {
                        "type": "api_key",
                        "api_key": "mock-key",
                        "base_url": f"{mock_llm_server_url}/v1",
                    },
                },
                "policies": {
                    "always_ask_on_input": {
                        "type": "function",
                        "on": ["request"],
                        "function": {
                            "path": "omnigent.policies.function.make_fixed_action_callable",
                            "arguments": {
                                "action": "ask",
                                "reason": "Confirm this message.",
                                "on_phases": ["request"],
                            },
                        },
                    }
                },
            }
        )
    )
    reset_mock_llm(mock_llm_server_url)

    saved_env = {
        k: os.environ.get(k)
        for k in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "PYTHONPATH", "NO_PROXY", "no_proxy")
    }
    os.environ["OPENAI_API_KEY"] = "mock-key"
    os.environ["OPENAI_BASE_URL"] = f"{mock_llm_server_url}/v1"
    existing_pp = os.environ.get("PYTHONPATH", "")
    os.environ["PYTHONPATH"] = (
        os.pathsep.join([str(_REPO_ROOT), existing_pp]) if existing_pp else str(_REPO_ROOT)
    )
    for proxy_key in ("NO_PROXY", "no_proxy"):
        parts = [p for p in os.environ.get(proxy_key, "").split(",") if p]
        for host in ("127.0.0.1", "localhost"):
            if host not in parts:
                parts.append(host)
        os.environ[proxy_key] = ",".join(parts)

    server_port = find_free_port()
    server = _start_local_server(agent_yaml, server_port, ephemeral=True)
    proxy: _StreamFaultProxy | None = None
    try:
        _wait_for_server(server_port, server)
        base_url = f"http://127.0.0.1:{server_port}"
        with httpx.Client(base_url=base_url, timeout=30.0) as client:
            resp = client.get("/v1/agents", params={"limit": 100})
            resp.raise_for_status()
            agents = resp.json().get("data", [])
            agent_id = next((str(a["id"]) for a in agents if a.get("name") == agent_name), None)
            assert agent_id, f"{agent_name} not registered: {[a.get('name') for a in agents]}"
            resp = client.post(
                "/v1/sessions",
                json={"agent_id": agent_id},
                headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
            )
            resp.raise_for_status()
            session_id = str(resp.json()["id"])
            resp = client.patch(f"/v1/sessions/{session_id}", json={"runner_id": server.runner_id})
            resp.raise_for_status()
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline:
                snap = client.get(f"/v1/sessions/{session_id}").json()
                if snap.get("runner_online") in (True, None):
                    break
                time.sleep(0.5)
            else:
                pytest.fail("runner never came online for the session")

        proxy_port = find_free_port()
        proxy = _StreamFaultProxy(server_port, proxy_port)
        proxy.start()
        yield _AskSession(
            proxy=proxy,
            proxy_url=f"http://127.0.0.1:{proxy_port}",
            server_url=base_url,
            session_id=session_id,
            mock_url=mock_llm_server_url,
            model=model,
        )
    finally:
        if proxy is not None:
            proxy.stop()
        _stop_local_server(server)
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _pending_count(sess: _AskSession) -> int:
    """Return how many approval prompts the server says the session is waiting on."""
    with httpx.Client(base_url=sess.server_url, timeout=30.0) as client:
        resp = client.get(f"/v1/sessions/{sess.session_id}")
        resp.raise_for_status()
    return len(resp.json().get("pending_elicitations") or [])


def _wait_for_pending(sess: _AskSession, timeout: float) -> None:
    """Wait until the server has parked the turn on an approval prompt."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _pending_count(sess) >= 1:
            return
        time.sleep(0.5)
    pytest.fail("the turn never parked on an approval prompt on the server")


def _spawn_attach(sess: _AskSession, tmp_path: Path) -> object:
    return pexpect.spawn(
        sys.executable,
        ["-m", "omnigent", "attach", sess.session_id, "--server", sess.proxy_url],
        env=_build_repl_env(tmp_path / "home"),
        cwd=str(_REPO_ROOT),
        encoding="utf-8",
        codec_errors="replace",
        timeout=120,
        dimensions=(40, 120),
    )


def _assert_prompt_shown_once_then_answer(
    sess: _AskSession, child: object, screen: TerminalScreen, reply: str, timeout: float
) -> None:
    """Expect the pending prompt on screen once; approve it and expect the reply."""
    try:
        screen.wait_for(
            lambda text: _APPROVAL in text, timeout=timeout, what="the approval prompt"
        )
    except TimeoutError:
        pending = _pending_count(sess)
        pytest.fail(
            f"the server is waiting on {pending} approval prompt(s), but the REPL never "
            f"showed one.\nScreen:\n{screen.text()}"
        )
    # Give a duplicate prompt time to show.
    text = _watch(screen, 3.0)
    shown = text.count(_APPROVAL)
    assert shown == 1, f"the approval prompt is on screen {shown} times, expected once.\n{text}"
    child.send("y\r")  # type: ignore[attr-defined]
    screen.wait_for(lambda text: reply in text, timeout=60.0, what="the reply after approving")
    assert _pending_count(sess) == 0, "the approval is still pending after answering it"


def test_repl_shows_approval_prompt_published_while_stream_was_down(
    ask_session: _AskSession,
    tmp_path: Path,
) -> None:
    """A prompt published while the stream reconnects is shown once after the reopen.

    Journey: attach → the live stream is cut and reopens get 502 → send a
    message, which parks on the always-ask policy while the stream is down →
    reopens are let through. Expected: once the stream reopens, the prompt is on screen once, and
    approving it completes the turn.
    """
    sess = ask_session
    token = uuid.uuid4().hex[:8]
    reply = f"ASK_GAP_REPLY_{token}"
    configure_mock_llm(sess.mock_url, [{"text": f"{reply} alpha"}], key=sess.model)
    child = _spawn_attach(sess, tmp_path)
    screen = TerminalScreen(child)
    try:
        screen.wait_for(lambda text: "❯" in text, timeout=90, what="the REPL prompt")
        sess.proxy.cut_streams_and_fail_reopens()
        child.send(f"please answer {token}\r")
        # The prompt is published while every stream reopen still fails.
        _wait_for_pending(sess, 30.0)
        deadline = time.monotonic() + 30.0
        while sess.proxy.rejected_opens < 1 and time.monotonic() < deadline:
            time.sleep(0.2)
        assert sess.proxy.cuts >= 1, "no live stream was cut; the fault was not injected"
        assert sess.proxy.rejected_opens >= 1, "no stream reopen was rejected with 502"
        sess.proxy.allow_reopens()
        # The REPL's reopen backoff (up to 5 s), and slack.
        _assert_prompt_shown_once_then_answer(sess, child, screen, reply, 20.0)
    finally:
        _clean_exit(child)


def test_repl_attach_shows_approval_prompt_the_session_is_waiting_on(
    ask_session: _AskSession,
    tmp_path: Path,
) -> None:
    """``omnigent attach`` to a session already parked on a prompt shows the prompt.

    Journey: another client sends a message, which parks on the always-ask
    policy → the user attaches the REPL. Expected: the prompt is on screen
    once, and approving it completes the turn.
    """
    sess = ask_session
    token = uuid.uuid4().hex[:8]
    reply = f"ASK_ATTACH_REPLY_{token}"
    configure_mock_llm(sess.mock_url, [{"text": f"{reply} alpha"}], key=sess.model)
    sent: list[int] = []

    def _send_from_other_client() -> None:
        # The POST returns once the policy verdict is in, i.e. after the approval.
        with httpx.Client(base_url=sess.server_url, timeout=180.0) as client:
            resp = client.post(
                f"/v1/sessions/{sess.session_id}/events",
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": f"please answer {token}"}],
                    },
                },
            )
            sent.append(resp.status_code)

    sender = threading.Thread(target=_send_from_other_client, daemon=True)
    sender.start()
    _wait_for_pending(sess, 60.0)
    child = _spawn_attach(sess, tmp_path)
    screen = TerminalScreen(child)
    try:
        screen.wait_for(lambda text: "❯" in text, timeout=90, what="the REPL prompt")
        _assert_prompt_shown_once_then_answer(sess, child, screen, reply, 20.0)
    finally:
        _clean_exit(child)
    sender.join(timeout=30.0)
    assert sent and sent[0] < 300, f"the other client's send failed: {sent}"

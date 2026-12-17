"""E2E: a child's result survives a parent wake refused for the owner's sandbox limit.

The child's result is delivered to the parent exactly once.

A parent's owner can be at their sandbox limit with the provider. The server then
answers the parent's wake, the runner's sub-agent notice, with HTTP 409
``sandbox_limit_reached``. That refusal is categorical, so the runner must not retry
it on a timer, and the child's result must not be lost while the parent cannot be
woken.

This test drives the real server and runner subprocesses with the mock LLM, the
same way ``test_subagent_wake_429_e2e`` does, and puts a TCP proxy between the
runner and the server:

1. The proxy answers the parent's wake POST with 409 ``sandbox_limit_reached``.
   The child finishes, and the wake is refused.
2. The proxy must see exactly one refused wake. A timed retry would send more.
3. The runner is restarted, which models a parent runner that (re)initializes after
   the owner frees a sandbox. The test then sends the parent a message.
4. The parent's new runner recovers the child's result from the server and reads it
   through ``sys_read_inbox``. The result appears in the transcript exactly once.

What it proves: the refused wake is not retried on a timer, and the result reaches
the parent once after the parent's runner re-initializes.

What it does not prove: a parent whose runner stays up. That path, where a parent
turn or a reconnect re-drives the wake from the same runner's inbox, is covered by
the runner unit tests in ``tests/runner/test_stranded_wake_retry_on_reconnect.py``.
The owner-limit refusal itself is produced by the proxy, not by a real sandbox
provider. The managed-sandbox launch path is not exercised.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_subagent_limit_refusal_delivery_e2e.py -v
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterator
from urllib.parse import urlparse

import httpx
import pytest

import tests.e2e.test_subagent_wake_429_e2e as wake429
from tests._helpers.polling import poll_until
from tests.e2e.conftest import (
    _live_runner_state,
    configure_mock_llm,
    create_runner_bound_session,
    poll_session_until_terminal,
    register_inline_agent,
    reset_mock_llm,
    send_user_message_to_session,
)
from tests.e2e.helpers import POLL_INTERVAL_S

# The runner that treats a 409 sandbox_limit_reached wake as permanent ships in 0.27.0.
pytestmark = [
    pytest.mark.timeout(420, method="signal"),
    pytest.mark.min_runner_version("0.27.0"),
]

_CHILD_RESULT = "OWNER_LIMIT_CHILD_RESULT"
_RECOVERED = "Read the recovered child result after the owner freed a sandbox."
# The mock LLM holds the child's reply on this gate until the refusal is in place.
_CHILD_GATE = "owner-limit-child-reply"
# How long past the first refusal to watch for a re-POST. The wake's own retries
# (``_WAKE_POST_MAX_ATTEMPTS`` = 3, backoff 0.5 s then 1 s) land within about 1.5 s,
# and the paced 2/5/10/30 s rounds run only after a reconnect, which this window
# doesn't include. So the window covers every re-POST the runner could send here.
_QUIET_AFTER_REFUSAL_S = 15.0


def _owner_limit_response() -> bytes:
    """The owner-limit refusal the server answers a wake with: 409 and no Retry-After."""
    body = json.dumps(
        {
            "error": {
                "code": "sandbox_limit_reached",
                "message": "Your sandbox limit is reached. Stop or delete another sandbox.",
            }
        }
    ).encode()
    return (
        b"HTTP/1.1 409 Conflict\r\n"
        + b"content-type: application/json\r\n"
        + f"content-length: {len(body)}\r\n".encode()
        + b"connection: close\r\n\r\n"
        + body
    )


def _tool_call(name: str, arguments: dict[str, str], call_id: str) -> dict[str, object]:
    """Build one mock Responses API tool-call entry.

    :param name: Tool name, e.g. ``"sys_read_inbox"``.
    :param arguments: JSON-serializable tool arguments.
    :param call_id: Stable mock call id.
    :returns: Mock LLM tool-call response entry.
    """
    return {"call_id": call_id, "name": name, "arguments": json.dumps(arguments)}


def _session_items(client: httpx.Client, session_id: str) -> list[dict[str, object]]:
    """Return all durable items for a session in chronological order.

    :param client: HTTP client connected to the live server.
    :param session_id: Session id to query.
    :returns: Durable session item dictionaries.
    """
    response = client.get(
        f"/v1/sessions/{session_id}/items",
        params={"limit": 1000, "order": "asc"},
    )
    response.raise_for_status()
    return response.json()["data"]


def _child_reply_pending(mock_llm_server_url: str) -> bool:
    """Whether the child's model request is waiting on its gate.

    Only the child's reply is gated, so any pending gate is the child's.

    :param mock_llm_server_url: Mock Responses API base URL.
    :returns: ``True`` once the child's request is blocked on the gate.
    """
    response = httpx.get(f"{mock_llm_server_url}/gate/pending", timeout=5.0)
    response.raise_for_status()
    return bool(response.json().get("pending"))


def _status(client: httpx.Client, session_id: str) -> object:
    """The session's status, e.g. ``"idle"``, read from its snapshot.

    :param client: HTTP client connected to the live server.
    :param session_id: Session id to query.
    :returns: The status value, or ``None`` when the snapshot has none.
    """
    return client.get(f"/v1/sessions/{session_id}").json().get("status")


def _wait_for_text(client: httpx.Client, session_id: str, text: str, timeout: float) -> None:
    """Wait until text is durably visible in a session transcript.

    :param client: HTTP client connected to the live server.
    :param session_id: Session id to query.
    :param text: Exact marker expected anywhere in the serialized items.
    :param timeout: Maximum seconds to wait.
    :raises AssertionError: If the marker does not appear before timeout.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if text in json.dumps(_session_items(client, session_id)):
            return
        time.sleep(POLL_INTERVAL_S)
    raise AssertionError(f"{text!r} did not appear in session {session_id}")


class _RunnerRoute:
    """Moves the live runner between a wake proxy and the server, restarting it each time.

    A restart is a fresh runner process with the same id, which is how a parent's runner
    re-initializes (its inbox is process-local and is rebuilt from the server).
    """

    def __init__(
        self,
        live_server: str,
        restart_live_runner: Callable[[], None],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._restart = restart_live_runner
        self._direct_url: str = _live_runner_state["env"]["RUNNER_SERVER_URL"]
        self._host, self._port = _host_and_port(live_server)
        self._proxies: list[wake429._WakeLimiter] = []
        # The proxy answers the owner-limit refusal, not the 429 the wake test uses.
        monkeypatch.setattr(wake429, "_rate_limited_response", _owner_limit_response)

    def through_proxy(self) -> wake429._WakeLimiter:
        """Start a proxy in front of the server and reconnect the runner through it."""
        proxy = wake429._WakeLimiter(self._host, self._port)
        self._proxies.append(proxy)
        _live_runner_state["env"]["RUNNER_SERVER_URL"] = proxy.url
        self._restart()
        return proxy

    def direct(self) -> None:
        """Reconnect the runner straight to the server, as a fresh process."""
        _live_runner_state["env"]["RUNNER_SERVER_URL"] = self._direct_url
        self._restart()

    def close(self) -> None:
        """Leave the runner connected to the server directly, then stop the proxies."""
        self.direct()
        for proxy in self._proxies:
            proxy.close()


def _host_and_port(url: str) -> tuple[str, int]:
    """Split a server base URL into the host and port the proxy forwards to.

    :param url: Server base URL, e.g. ``"http://localhost:18501"``.
    :returns: The host and port.
    """
    parsed = urlparse(url)
    assert parsed.hostname is not None and parsed.port is not None
    return parsed.hostname, parsed.port


@pytest.fixture
def runner_route(
    live_server: str,
    restart_live_runner: Callable[[], None],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[_RunnerRoute]:
    """Route the live runner through a wake proxy for one test, then restore it.

    :param live_server: Base URL of the real server subprocess.
    :param restart_live_runner: Callback that kills and replaces the runner.
    :param monkeypatch: Pytest fixture that scopes the 409 proxy response to this test.
    :returns: The route; its proxies are closed and the runner reconnected directly afterward.
    """
    route = _RunnerRoute(live_server, restart_live_runner, monkeypatch)
    try:
        yield route
    finally:
        route.close()


def test_child_result_survives_an_owner_limit_refused_wake_and_is_delivered_once(
    http_client: httpx.Client,
    live_runner_id: str,
    mock_llm_server_url: str,
    runner_route: _RunnerRoute,
) -> None:
    """The parent's wake is refused once, its runner re-initializes, and the result arrives once.

    :param http_client: Client connected to the real server subprocess.
    :param live_runner_id: Stable id shared by every runner generation.
    :param mock_llm_server_url: Mock Responses API base URL.
    :param runner_route: Moves the live runner between the wake proxy and the server.
    """
    suffix = uuid.uuid4().hex[:8]
    parent_model = f"limit-parent-{suffix}"
    child_model = f"limit-child-{suffix}"
    mock_base_url = f"{mock_llm_server_url}/v1"
    parent_name = register_inline_agent(
        http_client,
        name=f"limit-parent-{suffix}",
        harness="openai-agents",
        model=parent_model,
        profile="",
        prompt="Dispatch the researcher and use sys_read_inbox when asked.",
        mock_llm_base_url=mock_base_url,
        extra_config={
            "tools": {
                "researcher": {
                    "type": "agent",
                    "description": "Returns a fixed owner-limit marker.",
                    "executor": {
                        "harness": "openai-agents",
                        "model": child_model,
                        "auth": {
                            "type": "api_key",
                            "api_key": "mock-key",
                            "base_url": mock_base_url,
                        },
                    },
                    "prompt": f"Return {_CHILD_RESULT} verbatim.",
                }
            }
        },
    )

    reset_mock_llm(mock_llm_server_url)
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    _tool_call(
                        "sys_session_send",
                        {"agent": "researcher", "title": "limit", "args": "run"},
                        "dispatch-call",
                    )
                ]
            },
            {"text": "Child dispatched."},
            # No wake turn: the wake is refused, so the parent first reads its inbox
            # on the turn the user starts after its runner re-initializes.
            {"tool_calls": [_tool_call("sys_read_inbox", {}, "inbox-call")]},
            {"text": _RECOVERED},
        ],
        key=parent_model,
    )
    # The child's reply waits on a gate, so the refusal is in place before the child finishes.
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": _CHILD_RESULT, "block": True, "gate": _CHILD_GATE}],
        key=child_model,
    )

    proxy = runner_route.through_proxy()
    parent_id = create_runner_bound_session(
        http_client,
        agent_name=parent_name,
        runner_id=live_runner_id,
    )
    dispatch_id = send_user_message_to_session(
        http_client,
        session_id=parent_id,
        content="Dispatch the researcher.",
    )
    poll_session_until_terminal(
        http_client,
        session_id=parent_id,
        response_id=dispatch_id,
        timeout=180,
    )
    # Held only once the dispatch turn is over: the proxy refuses every runner POST to the
    # parent's events, and the turn's own bookkeeping needs those to succeed. The child is
    # still waiting on its gated reply, so its wake is the one that gets refused.
    proxy.hold(parent_id)
    poll_until(lambda: _child_reply_pending(mock_llm_server_url), timeout_s=120)
    httpx.post(
        f"{mock_llm_server_url}/gate/release", params={"gate": _CHILD_GATE}, timeout=5.0
    ).raise_for_status()

    # The child finishes and its wake is refused with the owner-limit 409.
    try:
        poll_until(lambda: bool(proxy.refused(parent_id)), timeout_s=120)
    except AssertionError:
        seen = [
            f"{'refused' if refused else 'sent'}{' wake' if wake else ''}"
            for _, sid, refused, wake in proxy.wake_posts
            if sid == parent_id
        ]
        items = _session_items(http_client, parent_id)
        returned = [
            item
            for item in items
            if item.get("type") == "resource_event" and "returned" in json.dumps(item.get("data"))
        ]
        raise AssertionError(
            f"no wake refused for the parent in 120s: runner POSTs to the parent's events "
            f"through the proxy: {seen}; child returned: {bool(returned)}; "
            f"parent status: {_status(http_client, parent_id)!r}"
        ) from None
    first_refusal = proxy.refused(parent_id)[0]
    # Any timed re-POST would land within the paced schedule (2, 5, 10, 30 s).
    poll_until(
        lambda: time.monotonic() >= first_refusal + _QUIET_AFTER_REFUSAL_S,
        timeout_s=_QUIET_AFTER_REFUSAL_S + 5,
    )
    refusals = proxy.refused(parent_id)
    assert len(refusals) == 1, (
        f"The owner-limit refusal was retried: {len(refusals)} wake POSTs refused "
        f"at {[round(at - first_refusal, 2) for at in refusals]} s."
    )
    # Nothing has read the result yet while the owner is at the limit.
    assert _RECOVERED not in json.dumps(_session_items(http_client, parent_id))

    # The owner frees a sandbox, and the parent's runner re-initializes as a fresh process.
    proxy.hold(None)
    runner_route.direct()
    send_user_message_to_session(
        http_client,
        session_id=parent_id,
        content="Read the inbox now.",
    )
    _wait_for_text(http_client, parent_id, _RECOVERED, timeout=240)

    items = _session_items(http_client, parent_id)
    calls = {
        item.get("call_id")
        for item in items
        if item.get("type") == "function_call" and item.get("name") == "sys_read_inbox"
    }
    inbox_outputs = [
        item.get("output")
        for item in items
        if item.get("type") == "function_call_output" and item.get("call_id") in calls
    ]
    delivered = json.dumps(inbox_outputs).count(_CHILD_RESULT)
    assert delivered == 1, (
        f"Expected the child result exactly once in the parent's inbox, got {delivered}: "
        f"{json.dumps(items, indent=2)}"
    )
    assert len(proxy.refused(parent_id)) == 1

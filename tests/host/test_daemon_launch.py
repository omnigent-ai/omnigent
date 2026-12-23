"""Tests for the CLI-side daemon-launch polling helpers.

Covers ``omnigent.host.daemon_launch``: the online-wait loops must poll
through *transient* transport errors (connection refused while the local
server is still binding, a dropped keepalive) instead of crashing on the
first one, and must surface the last transport error when the deadline
expires. A regression here reproduces the CI failure where a single
refused status poll killed ``omnigent run`` with a bare
``httpx.ConnectError`` even though the deadline had 50+ seconds left.
"""

from __future__ import annotations

from types import SimpleNamespace

import click
import httpx
import pytest

from omnigent._platform import IS_WINDOWS
from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.host import daemon_launch
from omnigent.host.daemon_launch import (
    launch_or_reuse_daemon_runner,
    open_daemon_client,
    runner_is_online,
    wait_for_host_online,
    wait_for_runner_online,
)


@pytest.mark.parametrize("online", [True, False])
async def test_attachment_probes_owner_and_preserves_offline_recovery(
    monkeypatch: pytest.MonkeyPatch, online: bool
) -> None:
    """Reuse checks reach the owner; offline recovery keeps the existing wire contract."""
    import json

    from omnigent.chat import _DatabricksTokenAuth
    from omnigent.session_host import get_session_host, set_session_host

    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "1")
    monkeypatch.setenv("OMNIGENT_RUNNER_SLICE_KEY", "caller")
    monkeypatch.setenv("OMNIGENT_REMOTE_AUTH_TOKEN", "test")
    seen = []
    launch_ids: set[str] = set()
    selected_host = "owner" if online else "caller"

    async def handle(_transport, request):
        seen.append((request.method, request.url.path))
        assert request.headers["Authorization"] == "Bearer test"
        if not request.url.path.endswith("/resources"):
            launch_ids.add(request.headers["X-Omnigent-Launch-Id"])
            assert request.headers["X-Omnigent-Caller-Host-Id"] == "caller"
            assert request.headers["X-Omnigent-Launch-Mode"] == "ensure_existing"
        if request.method == "GET" and request.url.path == "/v1/sessions/attached":
            assert request.headers[OMNIGENT_SLICE_KEY_HEADER] == "caller"
            return httpx.Response(
                200, json={"runner_id": "original", "host_id": "owner", "workspace": "/owner/work"}
            )
        if request.url.path == "/v1/runners/original/status":
            assert request.headers[OMNIGENT_SLICE_KEY_HEADER] == "owner"
            return httpx.Response(200, json={"online": online})
        assert request.headers[OMNIGENT_SLICE_KEY_HEADER] == selected_host
        if request.method == "PATCH":
            assert not online
            assert request.url.path == "/v1/sessions/attached"
            assert json.loads(request.content) == {"runner_id": ""}
            return httpx.Response(200, json={})
        if request.method == "POST":
            assert not online
            assert request.url.path == "/v1/hosts/caller/runners"
            assert json.loads(request.content) == {
                "session_id": "attached",
                "workspace": "/caller/work",
            }
            return httpx.Response(200, json={"runner_id": "replacement"})
        assert request.url.path == "/v1/sessions/attached/resources"
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    url = "http://127.0.0.1"
    set_session_host("attached", "owner")
    try:
        async with open_daemon_client(
            url, {}, "caller", auth=_DatabricksTokenAuth(server_url=url)
        ) as client:
            runner = await launch_or_reuse_daemon_runner(
                client, host_id="caller", session_id="attached", workspace="/caller/work"
            )
            assert runner == ("original" if online else "replacement")
            await client.get("/v1/sessions/attached/resources")
        assert len(launch_ids) == 1
        assert get_session_host("attached") == selected_host
        writes = [method for method, _ in seen if method in {"PATCH", "POST"}]
        assert writes == ([] if online else ["PATCH", "POST"])
    finally:
        set_session_host("attached", None)


@pytest.fixture(autouse=True)
def _no_ambient_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate the machine's own host identity and runner slice-key env.

    ``databricks_request_headers`` (reached via ``open_daemon_client`` with no
    explicit host) falls back to the CLI's own host_id, so on a machine that IS
    a host (a persisted ``~/.omnigent/config.yaml`` ``host:`` section) the
    "no slice key" assertions would pick up that ambient identity.
    """
    monkeypatch.setattr(
        "omnigent.host.identity.load_host_identity_if_present",
        lambda *a, **k: None,
    )
    monkeypatch.delenv("OMNIGENT_RUNNER_SLICE_KEY", raising=False)


class _FlakyThenOnline:
    """MockTransport handler that refuses N connections, then reports online.

    :param failures: Number of initial requests that raise
        ``httpx.ConnectError`` before the endpoint starts answering.
    :param body: JSON body returned once "online", e.g.
        ``{"online": True}`` for the runner status endpoint or
        ``{"status": "online"}`` for the host endpoint.
    """

    def __init__(self, failures: int, body: dict[str, object]) -> None:
        self.failures = failures
        self.body = body
        self.requests_seen = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """
        Handle one mock-transport request.

        :param request: The outgoing request the client built.
        :returns: A 200 response with the configured body once the
            failure budget is exhausted.
        :raises httpx.ConnectError: For the first ``failures`` requests.
        """
        self.requests_seen += 1
        if self.requests_seen <= self.failures:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json=self.body)


class _AlwaysRefuses:
    """MockTransport handler that refuses every connection."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """
        Refuse the connection.

        :param request: The outgoing request the client built.
        :raises httpx.ConnectError: Always.
        """
        raise httpx.ConnectError("connection refused", request=request)


class _HtmlThenOnline:
    """MockTransport handler that answers the SPA HTML fallback N times, then JSON-online.

    Reproduces a ``--server`` deployment whose host router is not mounted:
    ``GET /v1/hosts/{id}`` / ``GET /v1/runners/{id}/status`` fall through
    to the SPA HTML5-history fallback and answer ``200 text/html`` with
    ``index.html`` until (in this mock) the real status endpoint finally
    reports online. Before the non-JSON tolerance fix the first HTML body
    raised ``json.JSONDecodeError`` out of the wait, crashing the REPL
    before it became ready.

    :param html_polls: Number of initial 200-text/html responses to serve
        before answering with the JSON ``body``.
    :param body: JSON body returned once "online".
    """

    def __init__(self, html_polls: int, body: dict[str, object]) -> None:
        self.html_polls = html_polls
        self.body = body
        self.requests_seen = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """
        Handle one mock-transport request.

        :param request: The outgoing request the client built.
        :returns: A ``200 text/html`` SPA-fallback response until the
            HTML budget is exhausted, then a ``200`` JSON ``body``.
        """
        self.requests_seen += 1
        if self.requests_seen <= self.html_polls:
            return httpx.Response(
                200,
                text="<!doctype html><title>omnigent</title>",
                headers={"content-type": "text/html"},
            )
        return httpx.Response(200, json=self.body)


class _AlwaysHtml:
    """MockTransport handler that always answers the SPA HTML fallback (200 text/html)."""

    def __init__(self) -> None:
        self.requests_seen = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """
        Answer with the SPA HTML5-history fallback body.

        :param request: The outgoing request the client built.
        :returns: A ``200 text/html`` response carrying ``index.html``.
        """
        self.requests_seen += 1
        return httpx.Response(
            200,
            text="<!doctype html><title>omnigent</title>",
            headers={"content-type": "text/html"},
        )


@pytest.fixture
def fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    """Advance polling time explicitly so a stalled loop cannot exhaust the deadline."""
    now = 0.0

    async def sleep(delay: float) -> None:
        nonlocal now
        now += delay

    # Keep the real event loop's clock and sleep intact for HTTPX and other tasks.
    loop = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(
        daemon_launch,
        "asyncio",
        SimpleNamespace(get_event_loop=lambda: loop, sleep=sleep),
    )
    monkeypatch.setattr(daemon_launch, "DAEMON_POLL_INITIAL_INTERVAL_S", 0.01)
    monkeypatch.setattr(daemon_launch, "DAEMON_POLL_INTERVAL_S", 0.01)


async def test_wait_for_runner_online_polls_through_transient_connect_errors(
    fast_poll: None,
) -> None:
    """Two refused status polls must not fail the wait once the runner comes up.

    Reproduces the CI shape: the local server briefly refuses
    connections, then recovers within the deadline. Before the
    tolerance fix the first refused poll propagated
    ``httpx.ConnectError`` out of the wait, so this test failing with
    a raised ``ConnectError`` means the tolerance regressed.
    """
    handler = _FlakyThenOnline(failures=2, body={"online": True})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        await wait_for_runner_online(client, "runner_abc123", timeout_s=5.0)
    # 3 = 2 refused polls + the one that observed "online". Fewer means
    # the refusals never happened (test setup bug); a raise instead of
    # 3 means the tolerance regressed.
    assert handler.requests_seen == 3


async def test_wait_for_runner_online_fails_fast_on_exit_report(
    fast_poll: None,
) -> None:
    """A reported runner death ends the wait immediately with the cause.

    The host daemon watches its spawned runners; when one dies before
    connecting, the status endpoint answers ``online: false`` with an
    ``error`` carrying the daemon-composed cause (exit code + log
    tail). The wait must surface that error on the first poll that
    sees it — a dead process can never come online, so polling out the
    full deadline would only hide the cause behind a generic timeout.
    """
    daemon_error = (
        "runner process exited with code 1 (log on host: ~/x.log)\n"
        "--- runner log tail ---\nModuleNotFoundError: No module named 'claude_agent_sdk'"
    )
    handler = _FlakyThenOnline(
        failures=0,
        body={"runner_id": "runner_abc123", "online": False, "error": daemon_error},
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        with pytest.raises(click.ClickException) as excinfo:
            # Generous deadline on purpose: a fail-fast regression makes
            # this poll ~500 iterations (5s / 0.01s) and raise the
            # generic timeout message instead, failing the asserts below.
            await wait_for_runner_online(client, "runner_abc123", timeout_s=5.0)
    message = str(excinfo.value)
    assert "runner_abc123" in message
    # The daemon's full cause — including the log tail line that names
    # the actual failure — must reach the user verbatim.
    assert daemon_error in message
    # Exactly one poll: the first response already carried the death
    # report. More polls mean the error field was ignored at least once.
    assert handler.requests_seen == 1


@pytest.mark.parametrize(
    ("local_logs", "advice"),
    [(True, "Check the runner logs under "), (False, "Check the runner logs on that host.")],
)
async def test_wait_for_runner_online_deadline_names_where_the_logs_are(
    fast_poll: None, local_logs: bool, advice: str
) -> None:
    """A runner on another host isn't sent to look in this machine's log directory."""
    handler = _FlakyThenOnline(failures=0, body={"runner_id": "runner_abc123", "online": False})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        with pytest.raises(click.ClickException) as excinfo:
            await wait_for_runner_online(
                client, "runner_abc123", timeout_s=0.05, local_logs=local_logs
            )
    assert advice in str(excinfo.value)


async def test_wait_for_runner_online_keeps_polling_without_exit_report(
    fast_poll: None,
) -> None:
    """``online: false`` with no error keeps polling to the deadline.

    A runner that is merely still starting reports offline with no
    ``error`` field — the wait must NOT fail fast on that (it would
    break every normal launch), and the deadline failure keeps the
    generic guidance message.
    """
    handler = _FlakyThenOnline(failures=0, body={"runner_id": "runner_abc123", "online": False})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        with pytest.raises(click.ClickException) as excinfo:
            await wait_for_runner_online(client, "runner_abc123", timeout_s=0.05)
    # Multiple polls prove the offline-without-error answer did not
    # trigger the fail-fast path; 1 would mean a plain "starting"
    # runner is being treated as dead.
    assert handler.requests_seen > 1
    assert "did not connect within" in str(excinfo.value)


async def test_wait_for_runner_online_deadline_reports_last_connect_error(
    fast_poll: None,
) -> None:
    """A never-online runner fails at the deadline, naming the last error.

    The wait must end in ``click.ClickException`` (the CLI's friendly
    failure), not a raw ``httpx.ConnectError``, and the message must
    carry the last transport error so the user sees WHY the runner
    never came online.
    """
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_AlwaysRefuses()), base_url="http://test"
    ) as client:
        with pytest.raises(click.ClickException) as excinfo:
            await wait_for_runner_online(client, "runner_abc123", timeout_s=0.05)
    message = str(excinfo.value)
    assert "runner_abc123" in message
    # The diagnostic hook: without the last-error detail the user gets
    # "did not connect" with no clue the server was refusing TCP.
    assert "Last connection error" in message
    assert "connection refused" in message


async def test_wait_for_host_online_polls_through_transient_connect_errors(
    fast_poll: None,
) -> None:
    """Two refused host polls must not fail the wait once the daemon registers.

    Same tolerance contract as the runner wait, for the host status
    endpoint's ``{"status": "online"}`` shape.
    """
    handler = _FlakyThenOnline(failures=2, body={"status": "online"})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        await wait_for_host_online(client, "host_abc123", timeout_s=5.0)
    # 3 = 2 refused polls + the one that observed "online" (see the
    # runner-side twin test for the failure-direction reading).
    assert handler.requests_seen == 3


async def test_wait_for_host_online_deadline_reports_last_connect_error(
    fast_poll: None,
) -> None:
    """A never-reachable host fails at the deadline, naming the last error."""
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_AlwaysRefuses()), base_url="http://test"
    ) as client:
        with pytest.raises(click.ClickException) as excinfo:
            await wait_for_host_online(client, "host_abc123", timeout_s=0.05)
    message = str(excinfo.value)
    assert "host_abc123" in message
    assert "Last connection error" in message
    assert "connection refused" in message


async def test_wait_for_runner_online_tolerates_html_fallback_then_online(
    fast_poll: None,
) -> None:
    """A 200-text/html status body must not crash the runner wait.

    Reproduces the ``--server`` deployment where the status path falls
    through to the SPA HTML5-history fallback for the first polls, then
    the runner registers and the endpoint answers JSON ``online: true``.
    Before the non-JSON tolerance fix the first HTML body raised
    ``json.JSONDecodeError`` out of the wait; this test failing with a
    raised ``ValueError`` means that regressed.
    """
    handler = _HtmlThenOnline(html_polls=2, body={"online": True})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        await wait_for_runner_online(client, "runner_abc123", timeout_s=5.0)
    # 3 = 2 HTML-fallback polls + the one that observed JSON "online".
    assert handler.requests_seen == 3


async def test_wait_for_runner_online_html_fallback_fails_with_timeout_not_jsonerror(
    fast_poll: None,
) -> None:
    """A status path stuck on the HTML fallback fails with the friendly timeout.

    When the host router is never mounted the status path answers
    ``200 text/html`` forever. The wait must keep polling and end in
    ``click.ClickException`` (the actionable timeout) rather than
    propagating ``json.JSONDecodeError`` on the first poll.
    """
    handler = _AlwaysHtml()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        with pytest.raises(click.ClickException) as excinfo:
            await wait_for_runner_online(client, "runner_abc123", timeout_s=0.05)
    assert "runner_abc123" in str(excinfo.value)
    # >1 proves the HTML body was tolerated as "no status yet" and polling
    # continued; a raised JSONDecodeError would never reach the asserts.
    assert handler.requests_seen > 1


async def test_runner_is_online_false_on_html_fallback_body() -> None:
    """``runner_is_online`` reports False (not a crash) on a 200 HTML body.

    The single-shot reuse check must treat a non-JSON 200 as "not online"
    so ``launch_or_reuse_daemon_runner`` falls back to launching a fresh
    runner instead of dying on ``resp.json()``.
    """
    handler = _AlwaysHtml()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        assert await runner_is_online(client, "runner_abc123") is False


async def test_wait_for_host_online_tolerates_html_fallback_then_online(
    fast_poll: None,
) -> None:
    """Same non-JSON tolerance for the host status endpoint's online wait."""
    handler = _HtmlThenOnline(html_polls=2, body={"status": "online"})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        await wait_for_host_online(client, "host_abc123", timeout_s=5.0)
    # 3 = 2 HTML-fallback polls + the one that observed JSON "online".
    assert handler.requests_seen == 3


async def test_open_daemon_client_pins_slice_key_on_workspace_mount() -> None:
    """On the workspace mount the client is pinned to the host's replica.

    The host_id routing header is baked into the client's default headers, so
    every request it makes — the launch, runner-status polls, and the
    session/terminal ops (including a resume reattach check that runs before
    the launch) — reaches the replica holding the host's tunnels. Base headers
    are preserved.
    """
    async with open_daemon_client(
        "https://ws.example.com/api/2.0/omnigent",
        {"Authorization": "Bearer t"},
        "host_abc123",
    ) as client:
        assert client.headers.get(OMNIGENT_SLICE_KEY_HEADER) == "host_abc123"
        assert client.headers.get("Authorization") == "Bearer t"


async def test_open_daemon_client_no_slice_key_off_workspace() -> None:
    """An unsharded server has no sharding layer, so no key is baked."""
    async with open_daemon_client("http://test", {}, "host_abc123") as client:
        assert OMNIGENT_SLICE_KEY_HEADER not in client.headers


async def test_open_daemon_client_uses_machine_key_without_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hostless (local) session carries this machine's own routing key."""
    monkeypatch.setattr("omnigent.host.identity.load_host_identity_if_present", lambda: None)
    monkeypatch.setattr("omnigent.routing_key.client_routing_key", lambda: "client_key")
    async with open_daemon_client("https://ws.example.com/api/2.0/omnigent", {}, None) as client:
        assert client.headers[OMNIGENT_SLICE_KEY_HEADER] == "client_key"


async def test_open_daemon_client_keeps_an_unkeyed_resend_unkeyed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host pin doesn't restore the key on the auth's resend after wrong_replica."""
    from omnigent.chat import _DatabricksTokenAuth

    monkeypatch.setenv("OMNIGENT_REMOTE_AUTH_TOKEN", "test-token")
    mount = "https://ws.example.com/api/2.0/omnigent"
    keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get(OMNIGENT_SLICE_KEY_HEADER))
        if len(keys) == 1:
            return httpx.Response(400, json={"error": {"code": "wrong_replica"}})
        return httpx.Response(200, json={})

    auth = _DatabricksTokenAuth(server_url=mount)
    async with open_daemon_client(mount, {}, "host_1", auth=auth) as client:
        monkeypatch.setattr(client, "_transport", httpx.MockTransport(handler))
        assert (await client.get("/v1/hosts/host_1")).status_code == 200

    assert keys == ["host_1", None]


async def test_open_daemon_client_stays_unkeyed_after_an_unkeyed_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A runner launched on the unkeyed replica is polled there, not on the host's key."""
    from omnigent.chat import _DatabricksTokenAuth

    monkeypatch.setenv("OMNIGENT_REMOTE_AUTH_TOKEN", "test-token")
    mount = "https://ws.example.com/api/2.0/omnigent"
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
        seen.append((request.url.path.removeprefix("/api/2.0/omnigent"), key))
        if key is not None:
            # The host's tunnels are unkeyed, so the keyed replica knows nothing of it.
            if request.url.path.endswith("/runners"):
                return httpx.Response(400, json={"error": {"code": "wrong_replica"}})
            return httpx.Response(200, json={"online": False})
        if request.url.path.endswith("/runners"):
            return httpx.Response(200, json={"runner_id": "runner_1", "status": "launching"})
        return httpx.Response(200, json={"online": True})

    auth = _DatabricksTokenAuth(server_url=mount)
    async with open_daemon_client(mount, {}, "host_1", auth=auth) as client:
        monkeypatch.setattr(client, "_transport", httpx.MockTransport(handler))
        runner_id = await launch_or_reuse_daemon_runner(
            client, host_id="host_1", session_id="conv_1", workspace="/w", fresh=True
        )
        await wait_for_runner_online(client, runner_id, timeout_s=1.0)

    assert seen == [
        ("/v1/hosts/host_1/runners", "host_1"),
        ("/v1/hosts/host_1/runners", None),
        ("/v1/runners/runner_1/status", None),
    ]


def test_daemon_poll_intervals_open_tight_then_hold_at_the_cadence() -> None:
    """
    Readiness probes start tight and ease off to the steady cadence.

    These waits gate every native-harness launch and usually resolve in
    the first probe or two, so the opening interval must be well under
    the steady cadence — otherwise a resource that became ready
    immediately still costs a full interval of dead time. The sequence
    must also be monotonic and never exceed the cadence, so a long wait
    does not hammer the server.
    """
    intervals = daemon_launch.daemon_poll_intervals()
    first_ten = [next(intervals) for _ in range(10)]

    assert first_ten[0] == daemon_launch.DAEMON_POLL_INITIAL_INTERVAL_S
    assert first_ten[0] < daemon_launch.DAEMON_POLL_INTERVAL_S
    assert first_ten == sorted(first_ten)
    assert max(first_ten) == daemon_launch.DAEMON_POLL_INTERVAL_S
    # Reaching "ready" on the third probe must cost less than the old flat
    # cadence would have spent getting there.
    assert sum(first_ten[:2]) < 2 * daemon_launch.DAEMON_POLL_INTERVAL_S


def test_launch_audit_context_is_bounded_and_contains_no_arguments() -> None:
    """Only diagnostic hints survive; separate invocations have distinct ids."""
    from omnigent.host.launch_audit import launch_audit_headers, request_client_audit_attributes

    with click.Context(click.Command("claude")) as context:
        context.params = {"prompt": "private prompt", "token": "secret-token"}
        first = launch_audit_headers(host_id="host_b", fresh=False)
        second = launch_audit_headers(host_id="host_b", fresh=True)
    assert first["X-Omnigent-Launch-Id"] != second["X-Omnigent-Launch-Id"]
    assert first["X-Omnigent-Launch-Command"] == "claude"
    assert first["X-Omnigent-Launch-Mode"] == "ensure_existing"
    assert second["X-Omnigent-Launch-Mode"] == "fresh"
    attrs = request_client_audit_attributes(
        {
            **first,
            "Authorization": "Bearer secret-token",
            "Cookie": "private-cookie",
            "User-Agent": "python-httpx/test",
            OMNIGENT_SLICE_KEY_HEADER: "host:host_b",
        }
    )
    assert attrs["client_host_id"] == "host_b"
    assert attrs["request_slice_key"] == "host:host_b"
    assert attrs["client_user_agent"] == "python-httpx/test"
    assert "private" not in str(attrs) and "secret" not in str(attrs)
    assert (
        request_client_audit_attributes(
            {"User-Agent": "a" * 257, "X-Omnigent-Launch-Command": "claude\nforged", "Cookie": "x"}
        )
        == {}
    )

    with click.Context(click.Command("invalid\ncommand")):
        assert (
            launch_audit_headers(host_id="host_b", fresh=False)["X-Omnigent-Launch-Command"]
            == "unknown"
        )


@pytest.mark.skipif(IS_WINDOWS, reason="Session env forwarding is disabled on Windows")
async def test_launch_warns_when_an_older_peer_leaves_forwarded_values_unconsumed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OMNIGENT_SESSION_ENV_PASSTHROUGH", "ARCATERM_CAPABILITY")
    monkeypatch.setenv("ARCATERM_CAPABILITY", "capability-for-pane-1")

    def older_server(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"runner_id": "runner_from_older_server"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(older_server), base_url="http://test"
    ) as client:
        runner_id = await daemon_launch.launch_or_reuse_daemon_runner(
            client, host_id="host_x", session_id="conv_x", workspace="/tmp", fresh=True
        )

    assert runner_id == "runner_from_older_server"
    stderr = capsys.readouterr().err
    assert "did not receive the OMNIGENT_SESSION_ENV_PASSTHROUGH variables" in stderr
    assert "capability-for-pane-1" not in stderr


@pytest.mark.skipif(IS_WINDOWS, reason="Session env forwarding is disabled on Windows")
async def test_overlapping_launches_of_one_session_each_offer_only_their_own_values(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second terminal resuming the same session mid-launch cannot swap in its values."""
    import asyncio
    import json

    from omnigent.host.session_env import consume_session_env_handoff

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_SESSION_ENV_PASSTHROUGH", "ARCATERM_CAPABILITY")
    handoff_ids: list[str] = []
    both_in_flight = asyncio.Event()
    consumed: dict[str, dict[str, str]] = {}

    async def server(request: httpx.Request) -> httpx.Response:
        handoff_ids.append(json.loads(request.content)["session_env_handoff_id"])
        if len(handoff_ids) == 1:
            await asyncio.wait_for(both_in_flight.wait(), timeout=10)
            # The first request wins the session binding; its daemon reads
            # while the second terminal's file is also on disk.
            consumed["winner"] = consume_session_env_handoff("conv_shared", handoff_ids[0])
            return httpx.Response(200, json={"runner_id": "runner_a"})
        both_in_flight.set()
        return httpx.Response(400, json={"detail": "session already has a runner bound"})

    def launch(client: httpx.AsyncClient) -> asyncio.Task[str]:
        return asyncio.create_task(
            launch_or_reuse_daemon_runner(
                client, host_id="host_x", session_id="conv_shared", workspace="/w", fresh=True
            )
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://test"
    ) as client:
        monkeypatch.setenv("ARCATERM_CAPABILITY", "capability-for-pane-a")
        first = launch(client)
        while not handoff_ids:
            await asyncio.sleep(0)
        monkeypatch.setenv("ARCATERM_CAPABILITY", "capability-for-pane-b")
        second = launch(client)
        results = await asyncio.gather(first, second, return_exceptions=True)

    assert results[0] == "runner_a"
    assert isinstance(results[1], click.ClickException)
    assert len(set(handoff_ids)) == 2
    assert consumed["winner"] == {"ARCATERM_CAPABILITY": "capability-for-pane-a"}
    assert not (tmp_path / "session-env").exists() or not any((tmp_path / "session-env").iterdir())


@pytest.mark.skipif(IS_WINDOWS, reason="Session env forwarding is disabled on Windows")
async def test_launch_frame_the_server_gave_up_on_cannot_take_the_retrys_values(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timed-out launch's frame reaching the daemon late gets none of the retry's values."""
    import json

    from omnigent.host.session_env import consume_session_env_handoff

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_SESSION_ENV_PASSTHROUGH", "ARCATERM_CAPABILITY")
    handoff_ids: list[str] = []
    consumed: dict[str, dict[str, str]] = {}

    def server(request: httpx.Request) -> httpx.Response:
        handoff_ids.append(json.loads(request.content)["session_env_handoff_id"])
        if len(handoff_ids) == 1:
            return httpx.Response(504, json={"detail": "timed out waiting for host launch"})
        # The abandoned frame lands first, then the retry's own frame.
        consumed["timed_out"] = consume_session_env_handoff("conv_shared", handoff_ids[0])
        consumed["retry"] = consume_session_env_handoff("conv_shared", handoff_ids[1])
        return httpx.Response(200, json={"runner_id": "runner_retry"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://test"
    ) as client:
        monkeypatch.setenv("ARCATERM_CAPABILITY", "capability-for-pane-a")
        with pytest.raises(click.ClickException, match="504"):
            await launch_or_reuse_daemon_runner(
                client, host_id="host_x", session_id="conv_shared", workspace="/w", fresh=True
            )
        monkeypatch.setenv("ARCATERM_CAPABILITY", "capability-for-pane-b")
        await launch_or_reuse_daemon_runner(
            client, host_id="host_x", session_id="conv_shared", workspace="/w", fresh=True
        )

    assert consumed == {
        "timed_out": {},
        "retry": {"ARCATERM_CAPABILITY": "capability-for-pane-b"},
    }


def _scripted_network(
    monkeypatch: pytest.MonkeyPatch, responses: dict[str, list[httpx.Response]]
) -> list[str]:
    """Answer the daemon client's network requests from *responses*, keyed by path."""
    seen: list[str] = []

    async def handle(_transport: object, request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        queue = responses[request.url.path]
        response = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(
            response.status_code, headers=response.headers, content=response.content
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return seen


def _rate_limited(retry_after: str) -> httpx.Response:
    return httpx.Response(
        429, headers={"Retry-After": retry_after}, json={"error": {"code": "rate_limited"}}
    )


@pytest.fixture
def _rate_limit_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the daemon client's rate-limit waits instead of sleeping them."""
    from omnigent import sdk_rate_limit

    sleeps: list[float] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(sdk_rate_limit, "_sleep", _sleep)
    return sleeps


async def test_daemon_client_waits_out_a_rate_limited_launch(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    _rate_limit_sleeps: list[float],
) -> None:
    """A 429 on the launch is sent again after Retry-After, telling the user, until it lands."""
    seen = _scripted_network(
        monkeypatch,
        {
            "/v1/hosts/host_x/runners": [
                _rate_limited("2"),
                _rate_limited("2"),
                httpx.Response(200, json={"runner_id": "runner_x"}),
            ]
        },
    )

    async with open_daemon_client("http://127.0.0.1", {}, "host_x") as client:
        runner_id = await launch_or_reuse_daemon_runner(
            client, host_id="host_x", session_id="conv_x", workspace="/tmp", fresh=True
        )

    assert runner_id == "runner_x"
    assert seen == ["POST /v1/hosts/host_x/runners"] * 3
    assert len(_rate_limit_sleeps) == 2 and all(delay >= 2 for delay in _rate_limit_sleeps)
    assert capsys.readouterr().err.count("Rate limited by the server; retrying in") == 2


@pytest.mark.parametrize(
    ("response", "exit_code", "message"),
    [
        (_rate_limited("90"), 75, "Rate limited by the server; retry in 90 s."),
        (
            httpx.Response(
                403, json={"detail": "Execution is temporarily disabled by an administrator."}
            ),
            77,
            "Execution is temporarily disabled by an administrator.",
        ),
    ],
    ids=["limit-outlasts-budget", "banned"],
)
async def test_launch_reports_a_rejection_it_cannot_wait_out(
    monkeypatch: pytest.MonkeyPatch,
    _rate_limit_sleeps: list[float],
    response: httpx.Response,
    exit_code: int,
    message: str,
) -> None:
    """A limit past the wait's budget, or a ban, exits with its rejection, not a failed launch."""
    from omnigent.server_rejection import ServerRejectionError

    _scripted_network(monkeypatch, {"/v1/hosts/host_x/runners": [response]})

    async with open_daemon_client("http://127.0.0.1", {}, "host_x") as client:
        with pytest.raises(ServerRejectionError) as raised:
            await launch_or_reuse_daemon_runner(
                client, host_id="host_x", session_id="conv_x", workspace="/tmp", fresh=True
            )

    assert raised.value.rejection.exit_code == exit_code
    assert raised.value.message == message
    assert _rate_limit_sleeps == []


async def test_runner_status_poll_waits_out_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    fast_poll: None,
    _rate_limit_sleeps: list[float],
) -> None:
    """A rate-limited readiness poll waits at least the server's hint before polling again."""
    seen = _scripted_network(
        monkeypatch,
        {
            "/v1/runners/runner_x/status": [
                _rate_limited("2"),
                httpx.Response(200, json={"online": True}),
            ]
        },
    )

    async with open_daemon_client("http://127.0.0.1", {}, "host_x") as client:
        await wait_for_runner_online(client, "runner_x", timeout_s=5.0)

    assert seen == ["GET /v1/runners/runner_x/status"] * 2
    assert len(_rate_limit_sleeps) == 1 and _rate_limit_sleeps[0] >= 2

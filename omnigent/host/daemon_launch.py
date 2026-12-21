"""Client-side helpers for launching runners through the connect daemon.

These are the CLI-side counterpart to the host-runner protocol: the CLI
(``run`` / ``claude`` / ``codex``) asks the Omnigent server to launch
a runner on this machine's daemon via
``POST /v1/hosts/{host_id}/runners``; the server forwards a launch frame to
the daemon, which spawns the runner subprocess and binds it to the session.
The daemon owns the runner lifecycle — the CLI only connects.

Harness-agnostic on purpose: the same launch path serves headless
``run`` agents and the ``claude``/``codex`` terminal wrappers.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator

import click
import httpx

from omnigent.harnesses.claude_native.bridge import url_component
from omnigent.host.launch_audit import launch_audit_headers
from omnigent.host.session_env import (
    SESSION_ENV_PASSTHROUGH_ENV_VAR,
    requested_session_env,
    session_env_handoff,
    session_env_handoff_pending,
)
from omnigent.process_logging import display_log_path, process_log_dir

# Steady-state poll cadence while waiting for a daemon-spawned runner to
# connect its tunnel or for a resource to appear.
DAEMON_POLL_INTERVAL_S = 0.5

# Readiness usually lands on the first probe or two, so open tight and ease
# off to the steady cadence for the long tail.
DAEMON_POLL_INITIAL_INTERVAL_S = 0.1
DAEMON_POLL_BACKOFF_FACTOR = 1.5
_RUNNER_STATUS_WAIT_S = 5.0


def daemon_poll_intervals() -> Iterator[float]:
    """
    Yield successive sleeps between daemon readiness probes.

    Starts at :data:`DAEMON_POLL_INITIAL_INTERVAL_S` and grows
    geometrically to :data:`DAEMON_POLL_INTERVAL_S`, then holds there.
    Infinite: callers stop on their own deadline.

    :returns: Iterator of sleep durations in seconds, e.g.
        ``0.1, 0.15, 0.225, ... 0.5, 0.5``.
    """
    interval = DAEMON_POLL_INITIAL_INTERVAL_S
    while True:
        yield interval
        interval = min(interval * DAEMON_POLL_BACKOFF_FACTOR, DAEMON_POLL_INTERVAL_S)


def _json_body(resp: httpx.Response) -> dict[str, object]:
    """Decode a host/runner status response body, tolerating non-JSON.

    The host + runner status endpoints (``GET /v1/hosts/{id}``,
    ``GET /v1/runners/{id}/status``) are expected to answer JSON. But a
    server reached over ``--server`` that does not mount the host router
    (e.g. an API-only deployment, or a misconfigured server) lets these
    paths fall through to the SPA HTML5-history fallback, which answers
    ``200 text/html`` with ``index.html``. Calling ``resp.json()`` on that
    raised an opaque ``json.JSONDecodeError`` that crashed the REPL before
    it ever became ready. Treat any non-dict / non-JSON 200 body as "no
    status yet" so the caller keeps polling and ultimately fails with the
    actionable timeout message instead.

    :param resp: A ``200`` host/runner status response.
    :returns: The decoded JSON object, or an empty dict when the body is
        not a JSON object (e.g. the SPA HTML fallback).
    """
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


class _NetworkTransport(httpx.AsyncBaseTransport):
    """Send through a plain client, so environment proxies apply as without a wrapper."""

    def __init__(self, *, trust_env: bool) -> None:
        self._client = httpx.AsyncClient(trust_env=trust_env)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._client.send(request, stream=True)

    async def aclose(self) -> None:
        await self._client.aclose()


def open_daemon_client(
    base_url: str,
    headers: dict[str, str],
    host_id: str | None,
    *,
    auth: httpx.Auth | None = None,
    timeout: httpx.Timeout | float | None = None,
) -> httpx.AsyncClient:
    """Open an httpx client for the host-runner protocol, pinned to *host_id*.

    Every request a caller makes on this client — the launch, runner-status
    polls, and the session / terminal calls (including a resume-time reattach
    check) — is scoped to one host, whose control and runner tunnels register
    on a single server replica. Baking the host_id routing header into the
    client's headers at construction pins all of them to that replica, ahead
    of the first request regardless of the caller's call order. The builder
    (:func:`~omnigent.cli_auth.databricks_request_headers`) emits the header
    only on a host-sharded mount, so an unsharded server is unaffected.

    A rate-limited request is waited out and re-sent, as in the CLI's SDK client
    (:class:`~omnigent.sdk_rate_limit.RateLimitRetryTransport`): at least
    ``Retry-After``, a jittered backoff, a minute's budget, and a line telling the
    user.

    :param base_url: Omnigent server base URL, e.g. the workspace API mount.
    :param headers: Base HTTP headers (auth bearer, workspace routing); not
        mutated — a fresh dict carries the merged routing headers.
    :param host_id: The host to pin to, e.g. ``"host_abc123"``; ``None`` (a
        hostless / local session) uses this machine's own routing key.
    :param auth: Optional per-request ``httpx.Auth`` (e.g. token refresh).
    :param timeout: Optional httpx timeout for the client.
    :returns: An ``httpx.AsyncClient`` whose requests all name *host_id*.
    """
    from omnigent_client._http import is_loopback_url

    from omnigent.cli_auth import (
        OMNIGENT_SLICE_KEY_HEADER,
        UNKEYED_REQUEST_EXTENSION,
        databricks_request_headers,
    )
    from omnigent.sdk_rate_limit import RateLimitRetryTransport

    # httpx.Headers so a caller's lowercase header name replaces the builder's, not duplicates it.
    pinned = httpx.Headers(headers)
    pinned.update(databricks_request_headers(base_url, host_id=host_id))

    async def pin_request(request: httpx.Request) -> None:
        # Auth refresh may inject this machine's key; the selected host wins.
        key = client.headers.get(OMNIGENT_SLICE_KEY_HEADER)
        if key is not None and not request.extensions.get(UNKEYED_REQUEST_EXTENSION):
            request.headers[OMNIGENT_SLICE_KEY_HEADER] = key

    # A proxy cannot reach a loopback server, so local targets bypass it.
    trust_env = not is_loopback_url(base_url)
    client = httpx.AsyncClient(
        base_url=base_url,
        headers=pinned,
        auth=auth,
        timeout=timeout,
        trust_env=trust_env,
        transport=RateLimitRetryTransport(_NetworkTransport(trust_env=trust_env)),
        event_hooks={"request": [pin_request]},
    )
    return client


async def wait_for_host_online(
    client: httpx.AsyncClient,
    host_id: str,
    *,
    timeout_s: float,
) -> None:
    """
    Poll the host status endpoint until the daemon is registered.

    ``_ensure_host_daemon`` spawns the connect daemon as a subprocess that
    connects to the server asynchronously, so the runner-launch endpoint
    would 409 ("host offline") until that WebSocket is up. This waits for it.

    Transient transport errors (connection refused while a local server
    is still binding its socket, a dropped keepalive, etc.) are treated
    as "not online yet" and polled through; only the deadline fails the
    wait, with the last transport error included in the message.

    :param client: HTTP client pointed at the Omnigent server.
    :param host_id: This machine's host id, e.g. ``"host_abc123"``.
    :param timeout_s: Max seconds to wait, e.g. ``30.0``.
    :returns: None once the host reports ``status == "online"``.
    :raises click.ClickException: If the host is not online in time.
    :raises ServerRejectionError: If the server rate limits the polls past the
        client's wait, or bans the caller.
    """
    deadline = asyncio.get_event_loop().time() + timeout_s
    intervals = daemon_poll_intervals()
    last_error: httpx.TransportError | None = None
    while asyncio.get_event_loop().time() < deadline:
        try:
            resp = await client.get(f"/v1/hosts/{url_component(host_id)}")
        except httpx.TransportError as exc:
            last_error = exc
        else:
            if resp.status_code == 200 and _json_body(resp).get("status") == "online":
                return
            _raise_rejection(resp)
        await asyncio.sleep(next(intervals))
    message = (
        f"The connect daemon for host {host_id!r} did not come online within {timeout_s:.0f}s."
    )
    if last_error is not None:
        message += f" Last connection error: {last_error!r}."
    message += f" Check that this machine can reach {client.base_url}."
    raise click.ClickException(message)


async def runner_is_online(
    client: httpx.AsyncClient, runner_id: str, *, headers: dict[str, str] | None = None
) -> bool:
    """
    Return whether a runner currently has an open tunnel to the server.

    :param client: HTTP client pointed at the Omnigent server.
    :param runner_id: Runner id, e.g. ``"runner_abc123"``.
    :param headers: Optional diagnostic context for an attachment attempt.
    :returns: ``True`` when the status endpoint reports ``online``.
    """
    resp = await client.get(f"/v1/runners/{url_component(runner_id)}/status", headers=headers)
    return resp.status_code == 200 and bool(_json_body(resp).get("online"))


async def wait_for_runner_online(
    client: httpx.AsyncClient,
    runner_id: str,
    *,
    timeout_s: float,
) -> None:
    """
    Poll until a daemon-spawned runner has connected its tunnel.

    Fails fast when the status endpoint reports the runner process
    died (the host daemon watches its spawned runners and reports
    ``host.runner_exited`` with the exit code and log tail) — a dead
    process can never connect, so waiting out the full timeout would
    only hide the cause.

    Transient transport errors are treated as "not online yet" and
    polled through (same rationale as :func:`wait_for_host_online`);
    only the deadline fails the wait, with the last transport error
    included in the message.

    :param client: HTTP client pointed at the Omnigent server.
    :param runner_id: Runner id the host was asked to spawn, e.g.
        ``"runner_abc123"``.
    :param timeout_s: Max seconds to wait, e.g. ``60.0``.
    :returns: None once the runner is online.
    :raises click.ClickException: If the runner process died, or if it
        does not connect in time.
    :raises ServerRejectionError: If the server rate limits the polls past the
        client's wait, or bans the caller.
    """
    deadline = asyncio.get_event_loop().time() + timeout_s
    intervals = daemon_poll_intervals()
    last_error: httpx.TransportError | None = None
    while asyncio.get_event_loop().time() < deadline:
        try:
            resp = await client.get(
                f"/v1/runners/{url_component(runner_id)}/status",
                params={
                    "wait": max(
                        0.0,
                        min(_RUNNER_STATUS_WAIT_S, deadline - asyncio.get_event_loop().time()),
                    )
                },
            )
        except httpx.TransportError as exc:
            last_error = exc
        else:
            _raise_rejection(resp)
            if resp.status_code == 200:
                body = _json_body(resp)
                if body.get("online"):
                    return
                exit_error = body.get("error")
                if isinstance(exit_error, str) and exit_error:
                    # The runner process is dead — it can never come
                    # online. Surface the daemon-composed cause (exit
                    # code + log tail) instead of polling to a timeout.
                    raise click.ClickException(
                        f"Runner {runner_id!r} failed to start: {exit_error}"
                    )
        await asyncio.sleep(next(intervals))
    message = f"Runner {runner_id!r} did not connect within {timeout_s:.0f}s."
    if last_error is not None:
        message += f" Last connection error: {last_error!r}."
    message += f" Check the runner logs under {display_log_path(process_log_dir('runner'))}/."
    raise click.ClickException(message)


async def launch_or_reuse_daemon_runner(
    client: httpx.AsyncClient,
    *,
    host_id: str,
    session_id: str,
    workspace: str,
    fresh: bool = False,
) -> str:
    """
    Ensure the session is bound to a daemon-spawned runner; return its id.

    Reuses the session's currently-bound runner when it is still online
    (resume into a live session). Otherwise clears any stale binding and
    asks the server to launch a fresh runner on the host via
    ``POST /v1/hosts/{host_id}/runners`` (which atomically binds it). A fresh
    runner receives the variables named in
    :data:`~omnigent.host.session_env.SESSION_ENV_PASSTHROUGH_ENV_VAR`; a
    reused runner keeps the environment it was launched with.

    :param client: HTTP client pointed at the Omnigent server.
    :param host_id: This machine's host id, e.g. ``"host_abc123"``.
    :param session_id: Session to bind, e.g. ``"conv_abc123"``.
    :param workspace: Absolute host path for the runner cwd, e.g.
        ``"/Users/me/proj"``.
    :param fresh: When ``True``, skip the ``GET /v1/sessions/{id}``
        runner-binding check and go straight to launching a new runner.
        Safe to set when the session was just created in this same startup
        sequence — a brand-new session can't have a runner bound yet, so
        the read would always return empty and only add latency (~2-3s).
    :returns: The bound runner id, e.g. ``"runner_abc123"``.
    :raises click.ClickException: If the launch request fails.
    :raises ServerRejectionError: If the server rate limits the launch past the
        client's wait, or bans the caller.
    """
    from omnigent.cli_auth import databricks_request_headers
    from omnigent.session_host import set_session_host

    session_env = requested_session_env()
    headers = launch_audit_headers(host_id=host_id, fresh=fresh)
    owner_host = host_id
    if fresh:
        existing = None
    else:
        snap = await client.get(f"/v1/sessions/{url_component(session_id)}", headers=headers)
        snapshot = _json_body(snap) if snap.status_code == 200 else {}
        existing = snapshot.get("runner_id")
        saved_host = snapshot.get("host_id")
        if isinstance(saved_host, str) and saved_host:
            owner_host = saved_host
    if isinstance(existing, str) and existing:
        # Runner status is replica-local; probe the existing owner's replica.
        client.headers.update(databricks_request_headers(str(client.base_url), host_id=owner_host))
        if await runner_is_online(client, existing, headers=headers):
            set_session_host(session_id, owner_host)
            return existing
        # Offline recovery keeps the caller's requested destination and workspace.
        client.headers.update(databricks_request_headers(str(client.base_url), host_id=host_id))
        # Stale binding (offline runner): clear it so the launch
        # endpoint's atomic ``UPDATE ... WHERE runner_id IS NULL`` can
        # bind the freshly-spawned runner. "" is the clear sentinel.
        await client.patch(
            f"/v1/sessions/{url_component(session_id)}",
            json={"runner_id": ""},
            headers=headers,
        )
    runner_id, _ = await _launch_runner(
        client,
        host_id=host_id,
        session_id=session_id,
        workspace=workspace,
        headers=headers,
        session_env=session_env,
    )
    return runner_id


async def launch_fresh_daemon_runner(
    client: httpx.AsyncClient,
    *,
    host_id: str,
    session_id: str,
    workspace: str,
) -> tuple[str, bool]:
    """
    Launch a runner for a session created in this startup and wait until it is ready.

    :param client: HTTP client pointed at the Omnigent server.
    :param host_id: This machine's host id, e.g. ``"host_abc123"``.
    :param session_id: The just-created session, e.g. ``"conv_abc123"``.
    :param workspace: Absolute host path for the runner cwd, e.g.
        ``"/Users/me/proj"``.
    :returns: The runner id and whether the server reported the runner
        connected with the session initialized. ``False`` (including from
        servers that predate the wait) leaves the wait and bind to the caller.
    :raises click.ClickException: If the launch request fails.
    :raises ServerRejectionError: If the server rate limits the launch past the
        client's wait, or bans the caller.
    """
    return await _launch_runner(
        client,
        host_id=host_id,
        session_id=session_id,
        workspace=workspace,
        headers=launch_audit_headers(host_id=host_id, fresh=True),
        session_env=requested_session_env(),
        wait_ready=True,
    )


async def _launch_runner(
    client: httpx.AsyncClient,
    *,
    host_id: str,
    session_id: str,
    workspace: str,
    headers: dict[str, str],
    session_env: dict[str, str],
    wait_ready: bool = False,
) -> tuple[str, bool]:
    """
    Ask the server to launch a runner on *host_id* for *session_id*.

    :param client: HTTP client pointed at the Omnigent server.
    :param host_id: Target host, e.g. ``"host_abc123"``.
    :param session_id: Session to bind, e.g. ``"conv_abc123"``.
    :param workspace: Absolute host path for the runner cwd.
    :param headers: Launch audit headers.
    :param session_env: Environment to hand off to the runner.
    :param wait_ready: Ask the server to answer once the runner is ready.
    :returns: The runner id and whether the server reported it ready.
    :raises click.ClickException: If the launch request fails.
    :raises ServerRejectionError: If the server rate limits the launch past the
        client's wait, or bans the caller.
    """
    from omnigent.session_host import set_session_host

    # The host tunnel can be briefly absent from the server's in-memory
    # registry while it (re)connects — e.g. just after `omnigent host`
    # restarts, after a server restart/redeploy, or under a flapping tunnel.
    # During that window the launch 409s "host is offline" even though the
    # host is online per the cross-replica DB, and the whole session start
    # fails. Retry transient 409s across the reconnect window so
    # high-latency / reconnecting setups start reliably. Bounded, so a
    # genuinely-offline host still fails reasonably fast.
    _RETRY_DELAYS_S = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.0, 3.0)  # ~16.5s budget
    with session_env_handoff(session_id, session_env) as handoff_id:
        launch_body: dict[str, object] = {"session_id": session_id, "workspace": workspace}
        if wait_ready:
            launch_body["wait_ready"] = True
        if handoff_id is not None:
            launch_body["session_env_handoff_id"] = handoff_id
        for attempt in range(len(_RETRY_DELAYS_S) + 1):
            if attempt:
                await asyncio.sleep(_RETRY_DELAYS_S[attempt - 1])
            resp = await client.post(
                f"/v1/hosts/{url_component(host_id)}/runners",
                json=launch_body,
                headers=headers,
                timeout=60.0,
            )
            if resp.status_code < 400:
                if handoff_id is not None and session_env_handoff_pending(session_id, handoff_id):
                    click.echo(
                        f"Warning: the host daemon did not receive the "
                        f"{SESSION_ENV_PASSTHROUGH_ENV_VAR} variables, so the runner "
                        f"started without them. The server or daemon may be older than "
                        f"this CLI, or the daemon may use a different data directory.",
                        err=True,
                    )
                break
            _raise_rejection(resp)
            transient = resp.status_code == 409 and "offline" in error_text(resp).lower()
            if not (transient and attempt < len(_RETRY_DELAYS_S)):
                raise click.ClickException(
                    f"Failed to launch a runner on host {host_id!r} "
                    f"({resp.status_code}): {error_text(resp)}"
                )
    launched = resp.json()
    runner_id = launched.get("runner_id")
    if not isinstance(runner_id, str) or not runner_id:
        raise click.ClickException("Host launch response did not include a runner_id.")
    set_session_host(session_id, host_id)
    return runner_id, launched.get("ready") is True


def _raise_rejection(resp: httpx.Response) -> None:
    """Raise the server's rate limit or ban, which the client could not wait out.

    It is the server's answer, not a failed host, so it exits like any other rejected
    CLI request rather than with host-restart advice.

    :param resp: A response from the host-runner protocol.
    :raises ServerRejectionError: If *resp* is a 429 or an administrator ban.
    """
    from omnigent.server_rejection import ServerRejectionError, server_rejection

    if (rejection := server_rejection(resp)) is not None:
        raise ServerRejectionError(rejection)


def error_text(resp: httpx.Response) -> str:
    """
    Extract a concise server error message from an HTTP response.

    :param resp: HTTP response returned by AP.
    :returns: Human-readable error text.
    """
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:400]
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str):
            return message
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, str):
        return detail
    return json.dumps(body)[:400]

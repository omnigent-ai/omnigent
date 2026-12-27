"""Tests for ``_codex_native_launch_config`` in ``omnigent/runner/app.py``.

The runner fetches a session snapshot over HTTP and validates it before
launching a runner-owned Codex terminal. Each malformed field is meant to
fail loud with a RuntimeError rather than launch Codex with garbage; those
guards were previously unexercised by any direct test. These tests drive the
function with a stub async client returning controlled snapshots.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest

import omnigent.runner.native.orchestration as _orchestration
from omnigent import debug_logging
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.app import _codex_native_launch_config
from omnigent.runner.session_init_protocol import (
    RunnerSessionInitSnapshot,
    parse_runner_session_init_envelope,
)
from omnigent.util import http_retry

_UPSTREAM_CANCELLED_BODY = {"error": {"code": "upstream_cancelled"}}


@pytest.fixture(autouse=True)
def retry_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Make launch-config retry backoff instant and record the delays slept.

    Every test in this module drives the retry loop; sleeping the real backoff
    would make the suite slow. Patching the (deliberately extracted) sleep hook
    to a recorder keeps the tests fast and lets them assert the backoff schedule
    without coupling to wall-clock time. ``RUNNER_SERVER_URL`` is set here too so
    tests that reach the config-build step don't fail for a missing-env reason.
    """
    slept: list[float] = []
    now = [0.0]

    async def _fake_sleep(delay: float) -> None:
        slept.append(delay)
        now[0] += delay

    # raising=False so the retry-behavior tests fail on their behavioral
    # assertion (no recovery) rather than erroring in setup when run against a
    # tree that predates the retry hook.
    monkeypatch.setattr(_orchestration, "_launch_config_retry_sleep", _fake_sleep, raising=False)
    # The 429 wait sleeps in ``http_retry``; its clock advances only by those sleeps.
    monkeypatch.setattr(http_retry, "_sleep", _fake_sleep)
    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    monkeypatch.setattr(_orchestration, "_launch_config_clock", lambda: now[0], raising=False)
    monkeypatch.setattr(http_retry.random, "uniform", lambda low, high: low)
    monkeypatch.setattr(http_retry.random, "random", lambda: 0.0)
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8123")
    return slept


class _Resp:
    """Minimal stand-in for an httpx response carrying a fixed status + payload."""

    def __init__(
        self,
        status_code: int,
        payload: Any,
        *,
        json_raises: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = httpx.Headers(headers)
        self._payload = payload
        self._json_raises = json_raises

    def json(self) -> Any:
        if self._json_raises:
            raise ValueError("not json")
        return self._payload

    async def aclose(self) -> None:
        pass


class _Client:
    """Async client stub whose ``get`` returns a fixed response or raises."""

    def __init__(self, resp: _Resp | None = None, raise_exc: Exception | None = None) -> None:
        self._resp = resp
        self._raise_exc = raise_exc
        self.urls: list[str] = []
        self.params: list[dict[str, str] | None] = []

    async def get(
        self, url: str, timeout: float | None = None, params: dict[str, str] | None = None
    ) -> _Resp:
        self.urls.append(url)
        self.params.append(params)
        if self._raise_exc is not None:
            raise self._raise_exc
        assert self._resp is not None
        return self._resp


class _SequenceClient:
    """Async client stub that plays a fixed sequence of ``get`` outcomes.

    Each action is either an ``Exception`` to raise or a ``_Resp`` to return,
    consumed in order across calls. Records how many times ``get`` ran so a test
    can assert exactly how many fetch attempts the retry loop made.
    """

    def __init__(self, actions: list[Any]) -> None:
        self._actions = list(actions)
        self.calls = 0
        self.params: list[dict[str, str] | None] = []

    async def get(
        self, url: str, timeout: float | None = None, params: dict[str, str] | None = None
    ) -> _Resp:
        self.calls += 1
        self.params.append(params)
        action = self._actions[self.calls - 1]
        if isinstance(action, Exception):
            raise action
        return action


async def _run(client: _Client | None, session_id: str = "conv_1") -> Any:
    return await _codex_native_launch_config(session_id=session_id, server_client=client)


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude-native", "codex-native"])
@pytest.mark.parametrize("forbidden", [False, True])
async def test_role_relaunch_checks_the_persisted_mode(harness: str, forbidden: bool) -> None:
    from omnigent.factory.role_launch import role_permission_args
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    args = ["--plugin-dir", "/tmp/plugin"] if forbidden else None
    client = _Client(
        _Resp(
            200,
            {
                "labels": {PROJECT_IDENTITY_LABEL_KEY: "reviewer"},
                "terminal_launch_args": args,
                "workspace": "/tmp/repo",
            },
        )
    )
    loader = (
        _orchestration._load_legacy_claude_launch_metadata
        if harness == "claude-native"
        else _codex_native_launch_config
    )
    if forbidden:
        with pytest.raises(OmnigentError, match="launch args"):
            await loader(server_client=client, session_id="role-session")
    else:
        config = await loader(server_client=client, session_id="role-session")
        assert config.terminal_launch_args == role_permission_args(harness, None)


def _init_payload(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Build current wire metadata with explicit defaults for optional fields."""
    return {
        "session_init": {
            "protocol_version": 2,
            "server_version": "test",
            "session_id": "conv_1",
            "agent_id": "agent_1",
            "snapshot": {
                **RunnerSessionInitSnapshot(
                    created_at=10, updated_at=11, workspace="/tmp/repo"
                ).model_dump(mode="json"),
                **snapshot,
            },
        }
    }


@pytest.mark.asyncio
async def test_missing_client_raises() -> None:
    """No server client means there is no way to fetch config — fail loud."""
    with pytest.raises(RuntimeError, match="server_client is required"):
        await _run(None)


@pytest.mark.asyncio
async def test_http_error_raises() -> None:
    """A persistent transport error fetching the snapshot surfaces as an OmnigentError."""
    client = _Client(raise_exc=httpx.ConnectError("boom"))
    with pytest.raises(OmnigentError, match="Could not fetch Codex launch config"):
        await _run(client)


@pytest.mark.asyncio
async def test_non_200_raises() -> None:
    """A non-200 status is rejected and names the status in the error."""
    client = _Client(_Resp(404, None))
    with pytest.raises(RuntimeError, match="returned 404"):
        await _run(client)


@pytest.mark.asyncio
async def test_invalid_json_raises() -> None:
    """A body that does not parse as JSON is rejected."""
    client = _Client(_Resp(200, None, json_raises=True))
    with pytest.raises(OmnigentError, match="invalid JSON"):
        await _run(client)


@pytest.mark.asyncio
async def test_non_dict_snapshot_raises() -> None:
    """A JSON array (not an object) is not a valid session snapshot."""
    client = _Client(_Resp(200, ["not", "a", "dict"]))
    with pytest.raises(OmnigentError, match="not a JSON object"):
        await _run(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("terminal_launch_args", "not-a-list", "terminal_launch_args"),
        ("terminal_launch_args", [1, 2], "terminal_launch_args"),
        ("model_override", "", "model_override"),
        ("model_override", 5, "model_override"),
        ("external_session_id", "", "external_session_id"),
        ("workspace", "", "workspace"),
    ],
)
async def test_invalid_field_raises(field: str, value: Any, match: str) -> None:
    """Each malformed optional field is rejected with a field-specific error."""
    client = _Client(_Resp(200, {field: value}))
    with pytest.raises(RuntimeError, match=match):
        await _run(client)


@pytest.mark.asyncio
async def test_launch_config_reads_the_metadata_only_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The launch-config read skips transcript, liveness, and usage aggregation."""
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8123")
    client = _Client(_Resp(200, {"workspace": "/tmp/repo"}))

    await _run(client)

    assert client.urls == ["/v1/sessions/conv_1"]
    assert client.params == [
        {
            "include_items": "false",
            "include_liveness": "false",
            "include_usage": "false",
            "include_live_status": "false",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reader",
    [
        pytest.param(_orchestration._codex_native_launch_config, id="codex"),
        pytest.param(_orchestration._pi_native_launch_config, id="pi"),
        pytest.param(_orchestration._kiro_native_launch_config, id="kiro"),
        pytest.param(_orchestration._opencode_native_launch_config, id="opencode"),
        pytest.param(_orchestration._session_payload_for_host_spawn_check, id="host-spawn"),
        pytest.param(_orchestration._load_legacy_claude_launch_metadata, id="legacy-claude"),
        pytest.param(_orchestration._claude_native_session_wants_rebuild, id="claude-rebuild"),
    ],
)
async def test_native_metadata_reads_skip_usage_aggregation(
    reader: Callable[..., Awaitable[Any]],
) -> None:
    """Launch and resume metadata reads opt out of expensive response-only work."""
    requests: list[httpx.Request] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "workspace": "/tmp/repo",
                "total_cost_usd": None,
                "usage_by_model": None,
                "usage_included": False,
            },
        )

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(_handle)
    ) as client:
        await reader(session_id="conv_1", server_client=client)

    assert len(requests) == 1
    assert requests[0].url.path == "/v1/sessions/conv_1"
    assert dict(requests[0].url.params) == {
        "include_items": "false",
        "include_liveness": "false",
        "include_usage": "false",
        "include_live_status": "false",
    }
    assert requests[0].extensions["timeout"]["read"] == 20.0


@pytest.mark.asyncio
@pytest.mark.parametrize("use_envelope", [False, True], ids=["legacy", "envelope"])
async def test_happy_path_parses_full_config(
    monkeypatch: pytest.MonkeyPatch, use_envelope: bool
) -> None:
    """A well-formed snapshot (with fork labels) parses into a launch config."""
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8123")
    snapshot = {
        "workspace": "/tmp/repo",
        "terminal_launch_args": ["--config", "approval_policy=on-request"],
        "model_override": "gpt-5.4-mini",
        "reasoning_effort": "high",
        "external_session_id": "thread_abc",
        "harness_override": "auto",
        "cost_control_mode_override": "on",
        "labels": {
            "omnigent.fork.source_id": "conv_source",
            "omnigent.fork.source_external_session_id": "thread_src",
            "omnigent.fork.carry_history": "1",
            "omnigent.codex_native.bypass_sandbox": "1",
            "omnigent.codex_native.collaboration_mode": "plan",
        },
    }
    client = _Client(_Resp(200, snapshot))
    envelope = parse_runner_session_init_envelope(_init_payload(snapshot))
    cfg = await _codex_native_launch_config(
        session_id="conv_1",
        server_client=client,
        session_init=envelope if use_envelope else None,
    )
    assert client.urls == ([] if use_envelope else ["/v1/sessions/conv_1"])
    assert cfg.policy_server_url == "http://127.0.0.1:8123"
    assert cfg.terminal_launch_args == ["--config", "approval_policy=on-request"]
    assert cfg.model_override == "gpt-5.4-mini"
    assert cfg.reasoning_effort == "high"
    assert cfg.external_session_id == "thread_abc"
    assert cfg.fork_source_id == "conv_source", "Fork source id should be read from labels."
    assert cfg.fork_source_external_id == "thread_src"
    assert cfg.fork_carry_history is True, "carry_history label '1' should parse to True."
    assert cfg.bypass_sandbox is True, "bypass_sandbox label '1' should parse to True."
    assert cfg.plan_mode is True, "collaboration_mode label 'plan' should parse to True."
    assert cfg.auto_harness is True
    assert cfg.routing_enabled is True
    assert cfg.turn_routing is True
    assert cfg.workspace.name == "repo", (
        f"Workspace path should resolve from snapshot, got {cfg.workspace}."
    )
    from omnigent.factory.role_launch import role_permission_args
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    snapshot["labels"][PROJECT_IDENTITY_LABEL_KEY] = "reviewer"
    snapshot["terminal_launch_args"] = role_permission_args("codex-native", None)
    envelope = parse_runner_session_init_envelope(_init_payload(snapshot))
    with pytest.raises(OmnigentError, match="label that skips approval"):
        await _codex_native_launch_config(
            session_id="conv_1",
            server_client=_Client(_Resp(200, snapshot)),
            session_init=envelope if use_envelope else None,
        )


@pytest.mark.asyncio
async def test_complete_envelope_avoids_timed_out_metadata_read(
    retry_sleeps: list[float],
) -> None:
    """A slow metadata endpoint cannot block a launch whose init supplies config."""
    client = _Client(raise_exc=httpx.ReadTimeout("metadata endpoint stalled"))
    envelope = parse_runner_session_init_envelope(_init_payload({}))
    assert envelope is not None

    cfg = await _codex_native_launch_config(
        session_id="conv_1", server_client=client, session_init=envelope
    )

    assert cfg.workspace.name == "repo"
    assert cfg.model_override is None
    assert cfg.external_session_id is None
    assert cfg.terminal_launch_args is None
    assert cfg.bypass_sandbox is False
    assert cfg.plan_mode is False
    assert client.urls == []
    assert retry_sleeps == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing",
    [
        "envelope",
        "protocol",
        "workspace",
        "terminal_launch_args",
        "model_override",
        "external_session_id",
        "reasoning_effort",
        "labels",
        "harness_override",
        "cost_control_mode_override",
    ],
)
async def test_older_server_metadata_falls_back_with_retries(
    missing: str, retry_sleeps: list[float]
) -> None:
    """Missing, unsupported, or partial init metadata retains the legacy GET."""
    payload = _init_payload({"external_session_id": "thread_stale"})
    if missing == "envelope":
        payload.pop("session_init")
    elif missing == "protocol":
        payload["session_init"]["protocol_version"] = 1
    else:
        payload["session_init"]["snapshot"].pop(missing)
    client = _SequenceClient(
        [
            httpx.ReadTimeout("first read stalled"),
            _Resp(200, {"workspace": "/tmp/current", "external_session_id": "thread_current"}),
        ]
    )

    cfg = await _codex_native_launch_config(
        session_id="conv_1",
        server_client=client,
        session_init=parse_runner_session_init_envelope(payload),
    )

    assert cfg.workspace.name == "current"
    assert cfg.external_session_id == "thread_current"
    assert client.calls == 2
    assert retry_sleeps == [0.5]


@pytest.mark.asyncio
async def test_envelope_preserves_launch_config_validation() -> None:
    """A provided model still passes through the same launch validation."""
    client = _Client(raise_exc=AssertionError("unexpected metadata fetch"))
    envelope = parse_runner_session_init_envelope(_init_payload({"model_override": ""}))

    with pytest.raises(RuntimeError, match="Invalid model_override"):
        await _codex_native_launch_config(
            session_id="conv_1", server_client=client, session_init=envelope
        )

    assert client.urls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "labels",
    [
        None,  # no labels at all
        {},  # labels present but no bypass key
        {"omnigent.codex_native.bypass_sandbox": "0"},  # explicit off
        {"omnigent.codex_native.bypass_sandbox": "true"},  # only "1" arms it
        {"omnigent.codex_native.bypass_sandbox": ""},  # empty string
    ],
)
async def test_bypass_sandbox_defaults_off_unless_label_is_one(
    monkeypatch: pytest.MonkeyPatch, labels: Any
) -> None:
    """
    Fail-safe: ``bypass_sandbox`` is False unless the label is exactly ``"1"``.

    The dangerous full-bypass stance must never be entered by accident, so an
    absent label, an unrelated value, or any near-miss (``"0"``, ``"true"``,
    ``""``) leaves Codex in its normal approval/sandbox stance. Only the
    canonical ``"1"`` (set by the guarded web toggle) arms it.
    """
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8123")
    snapshot: dict[str, Any] = {"workspace": "/tmp/repo"}
    if labels is not None:
        snapshot["labels"] = labels
    cfg = await _run(_Client(_Resp(200, snapshot)))
    assert cfg.bypass_sandbox is False


@pytest.mark.asyncio
async def test_transient_timeout_recovers_on_retry(retry_sleeps: list[float]) -> None:
    """A first-attempt read timeout is retried, and a follow-up 200 succeeds.

    This is the reported failure: a single runner->server read timeout under
    load used to abort the terminal launch. The idempotent read should instead
    be retried and recover.
    """
    snapshot = {"workspace": "/tmp/repo", "terminal_launch_args": ["--config", "x=y"]}
    client = _SequenceClient([httpx.ReadTimeout("slow"), _Resp(200, snapshot)])
    cfg = await _codex_native_launch_config(session_id="conv_1", server_client=client)
    assert cfg.terminal_launch_args == ["--config", "x=y"]
    assert client.calls == 2, "Should retry once after the transient read timeout."
    assert (
        client.params
        == [
            {
                "include_items": "false",
                "include_liveness": "false",
                "include_usage": "false",
                "include_live_status": "false",
            }
        ]
        * 2
    )
    assert retry_sleeps == [pytest.approx(0.5)], "One backoff sleep before the retry."


@pytest.mark.asyncio
async def test_persistent_transient_failure_raises_after_attempt_cap(
    retry_sleeps: list[float],
) -> None:
    """A read timeout on every attempt exhausts the bounded retries and fails loud."""
    client = _SequenceClient([httpx.ReadTimeout("slow")] * 3)
    with pytest.raises(OmnigentError, match="Could not fetch Codex launch config"):
        await _codex_native_launch_config(session_id="conv_1", server_client=client)
    assert client.calls == 3, "Should attempt exactly the configured cap, then fail."
    assert retry_sleeps == [pytest.approx(0.5), pytest.approx(1.0)], (
        "Two exponentially-growing backoff sleeps between the three attempts."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,payload",
    [
        (429, None),
        pytest.param(499, _UPSTREAM_CANCELLED_BODY, id="upstream-cancelled"),
        (500, None),
        (502, None),
        (503, None),
        (504, None),
    ],
)
async def test_retryable_status_recovers_on_retry(
    retry_sleeps: list[float], status: int, payload: Any
) -> None:
    """A transient snapshot rejection recovers before any terminal is launched."""
    snapshot = {"workspace": "/tmp/repo"}
    client = _SequenceClient([_Resp(status, payload), _Resp(200, snapshot)])
    cfg = await _codex_native_launch_config(session_id="conv_1", server_client=client)
    assert cfg.workspace.name == "repo"
    assert client.calls == 2
    assert retry_sleeps == [0.5]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 404, 499])
async def test_non_retryable_status_fails_without_retry(
    retry_sleeps: list[float], status: int
) -> None:
    """Permanent request rejections fail without consuming retries."""
    client = _SequenceClient([_Resp(status, None)])
    with pytest.raises(RuntimeError, match=f"returned {status}"):
        await _codex_native_launch_config(session_id="conv_1", server_client=client)
    assert client.calls == 1
    assert retry_sleeps == [], "No backoff on a non-retryable status."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        _Resp(499, None, json_raises=True),
        _Resp(499, []),
        _Resp(499, {}),
        _Resp(499, {"error": "upstream_cancelled"}),
        _Resp(499, {"error": {"code": "request_cancelled"}}),
    ],
)
async def test_uncoded_or_unrelated_499_fails_without_retry(
    retry_sleeps: list[float], response: _Resp
) -> None:
    client = _SequenceClient([response])

    with pytest.raises(RuntimeError, match="returned 499"):
        await _codex_native_launch_config(session_id="conv_1", server_client=client)

    assert client.calls == 1
    assert retry_sleeps == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["read", "backoff"])
async def test_launch_config_caller_cancellation_does_not_retry(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    entered = asyncio.Event()
    client = _SequenceClient(
        [_Resp(499, _UPSTREAM_CANCELLED_BODY), _Resp(200, {"workspace": "/tmp/repo"})]
    )
    original_get = client.get

    async def blocked_get(*args: Any, **kwargs: Any) -> _Resp:
        response = await original_get(*args, **kwargs)
        entered.set()
        await asyncio.Event().wait()
        return response

    async def blocked_sleep(_delay: float) -> None:
        entered.set()
        await asyncio.Event().wait()

    if stage == "read":
        monkeypatch.setattr(client, "get", blocked_get)
    else:
        monkeypatch.setattr(_orchestration, "_launch_config_retry_sleep", blocked_sleep)
    operation = asyncio.create_task(
        _codex_native_launch_config(session_id="conv_1", server_client=client)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation
    finally:
        operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)

    assert client.calls == 1


@pytest.mark.asyncio
async def test_non_transient_transport_error_fails_without_retry(
    retry_sleeps: list[float],
) -> None:
    """A non-transient httpx error surfaces immediately, without burning retries."""
    client = _SequenceClient([httpx.HTTPError("nope")])
    with pytest.raises(RuntimeError, match="Could not fetch Codex launch config"):
        await _codex_native_launch_config(session_id="conv_1", server_client=client)
    assert client.calls == 1, "A non-transient error should not be retried."
    assert retry_sleeps == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "actions",
    [
        pytest.param([httpx.ReadTimeout("slow")] * 3, id="persistent-read-timeout"),
        pytest.param([_Resp(503, None)] * 3, id="persistent-503"),
        pytest.param([_Resp(500, None)] * 3, id="persistent-500"),
        pytest.param(
            [_Resp(499, _UPSTREAM_CANCELLED_BODY)] * 3, id="persistent-upstream-cancelled"
        ),
    ],
)
async def test_server_side_launch_config_failure_is_server_blocking(
    actions: list[Any],
    retry_sleeps: list[float],
) -> None:
    """A server that never serves the launch config is a blocking platform fault.

    Startup-reliability KPIs count a ``terminal_start_failed`` row as a platform
    failure only when it carries a server/host/runner category and blocking
    impact; the debug-log sink reads both off the raised exception.
    """
    client = _SequenceClient(actions)
    with pytest.raises(OmnigentError) as info:
        await _codex_native_launch_config(session_id="conv_1", server_client=client)
    record = logging.LogRecord(
        "omnigent.runner",
        logging.ERROR,
        __file__,
        0,
        "failed",
        None,
        (type(info.value), info.value, info.value.__traceback__),
    )
    attrs = debug_logging._attributes(record, "runner")
    assert attrs["error_category"] == "server"
    assert attrs["error_impact"] == "blocking"
    assert attrs["error_phase"] == "harness_setup"
    assert client.calls == 3
    assert retry_sleeps == [0.5, 1.0]


@pytest.mark.asyncio
async def test_client_side_launch_config_failure_stays_unattributed() -> None:
    """A 404 (e.g. a session deleted mid-launch) is not claimed as a server fault."""
    client = _SequenceClient([_Resp(404, None)])
    with pytest.raises(RuntimeError) as info:
        await _codex_native_launch_config(session_id="conv_1", server_client=client)
    assert not isinstance(info.value, OmnigentError)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 499, 500])
@pytest.mark.parametrize(
    "reader",
    [
        pytest.param(_orchestration._codex_native_launch_config, id="codex"),
        pytest.param(_orchestration._pi_native_launch_config, id="pi"),
        pytest.param(_orchestration._kiro_native_launch_config, id="kiro"),
        pytest.param(_orchestration._opencode_native_launch_config, id="opencode"),
    ],
)
async def test_rate_limit_honors_retry_after(
    retry_sleeps: list[float], reader: Callable[..., Awaitable[Any]], status: int
) -> None:
    client = _SequenceClient(
        [
            _Resp(
                status,
                _UPSTREAM_CANCELLED_BODY if status == 499 else None,
                headers={"Retry-After": "3"},
            ),
            _Resp(200, {"workspace": "/tmp/repo"}),
        ]
    )

    cfg = await reader(session_id="conv_1", server_client=client)

    assert cfg.workspace.name == "repo"
    assert client.calls == 2
    assert retry_sleeps == [3.0]


@pytest.mark.asyncio
async def test_retry_after_is_not_reused_after_transport_failure(
    retry_sleeps: list[float],
) -> None:
    client = _SequenceClient(
        [
            _Resp(429, None, headers={"Retry-After": "3"}),
            httpx.ReadTimeout("slow"),
            _Resp(200, {"workspace": "/tmp/repo"}),
        ]
    )

    cfg = await _codex_native_launch_config(session_id="conv_1", server_client=client)

    assert cfg.workspace.name == "repo"
    assert client.calls == 3
    # The 429's 3 s, then the timeout's own backoff.
    assert retry_sleeps == [3.0, 0.5]


@pytest.mark.asyncio
async def test_short_rate_limit_is_waited_out(retry_sleeps: list[float]) -> None:
    """Three 429s in a row no longer fail the launch; the read waits them out."""
    limited = _Resp(429, None, headers={"Retry-After": "1"})
    client = _SequenceClient([limited, limited, limited, _Resp(200, {"workspace": "/tmp/repo"})])

    cfg = await _codex_native_launch_config(session_id="conv_1", server_client=client)

    assert cfg.workspace.name == "repo"
    assert client.calls == 4
    assert retry_sleeps == [1.0, 1.0, 2.0]


@pytest.mark.asyncio
async def test_rate_limit_wait_is_shared_across_5xx_retries(retry_sleeps: list[float]) -> None:
    """A 5xx between bursts of 429s doesn't restart the read's 5 s rate-limit wait."""
    limited = _Resp(429, None, headers={"Retry-After": "1"})
    failed = _Resp(500, None)
    client = _SequenceClient(
        [limited, limited, limited, failed] * 2
        + [limited, limited, limited, _Resp(200, {"workspace": "/tmp/repo"})]
    )

    with pytest.raises(OmnigentError, match="rate limited by the server") as info:
        await _codex_native_launch_config(session_id="conv_1", server_client=client)

    assert info.value.code == ErrorCode.RATE_LIMITED
    # Three 429 waits and the 500's backoff, then a 429 past what's left of the 5 s.
    assert retry_sleeps == [1.0, 1.0, 2.0, 0.5]
    assert client.calls == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "reads", "delays", "hint"),
    [
        pytest.param({}, 5, [0.5, 1.0, 2.0, 1.5], None, id="no-hint-spends-the-wait"),
        pytest.param({"Retry-After": "3"}, 2, [3.0], 3.0, id="hint-past-what-is-left"),
        pytest.param({"Retry-After": "3600"}, 1, [], 3600.0, id="hint-past-the-wait"),
    ],
)
async def test_rate_limit_past_the_wait_is_named(
    retry_sleeps: list[float],
    headers: dict[str, str],
    reads: int,
    delays: list[float],
    hint: float | None,
) -> None:
    client = _Client(_Resp(429, None, headers=headers))

    with pytest.raises(OmnigentError, match="rate limited by the server") as info:
        await _codex_native_launch_config(session_id="conv_1", server_client=client)

    assert info.value.code == ErrorCode.RATE_LIMITED
    # The last 429's own wait rides on the error, for the server's Retry-After.
    assert getattr(info.value, "retry_after_s", None) == hint
    assert len(client.urls) == reads
    assert retry_sleeps == delays
    assert sum(delays) <= _orchestration._LAUNCH_CONFIG_RATE_LIMIT_BUDGET_S


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("persisted", "expected"),
    [("xhigh", "xhigh"), ("minimal", None), (None, None)],
)
async def test_kiro_launch_config_keeps_only_kiro_efforts(
    persisted: str | None, expected: str | None
) -> None:
    """A saved effort reaches kiro's launch only when kiro-cli accepts the level."""

    def _handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"workspace": "/tmp/repo", "reasoning_effort": persisted})

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(_handle)
    ) as client:
        cfg = await _orchestration._kiro_native_launch_config(
            session_id="conv_1", server_client=client
        )

    assert cfg.reasoning_effort == expected

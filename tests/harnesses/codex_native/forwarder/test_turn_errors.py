"""Turn errors for Codex forwarding.

Failed turns surface their reason; authentication errors include a re-auth hint.
Resume uses the same verdict. Empty turns warn and stay idle, as do clean turns.
A turn whose start was missed reports running from its first item.
A hook run that halts the prompt fails the turn with the hook's own reason.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.harnesses.codex_egress import detect_certificate_failure
from omnigent.harnesses.codex_native import forwarder as fwd
from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError
from omnigent.harnesses.codex_native.bridge import (
    CodexNativeBridgeState,
    read_bridge_state,
    read_certificate_failure,
    record_certificate_failure,
    update_active_turn_id,
    write_bridge_state,
)
from omnigent.inner.databricks_executor import DatabricksAuthError
from omnigent.runner.turn_routing import (
    MARKER_FILE,
    ROUTED_PROMPT_BLOCK_PREFIX,
    clear_pending_replay,
    routed_prompt_block_reason,
    write_pending_replay,
    write_turn_routing_marker,
)
from tests.harnesses.codex_native.forwarder._support import (
    _deliver_to_parent,
    _RecordingClient,
    _seed_active_turn,
    _status_post,
    _turn_completed,
    _turn_started,
)


def test_classify_codex_error_auth_vs_generic() -> None:
    """The shared classifier flags auth errors and leaves the rest generic.

    This is the single classifier reused by both the live and resume paths;
    if it regresses, an expired-login failure would surface without the
    re-auth hint (or a disk-full error would wrongly demand re-auth). It
    prefers ``codexErrorInfo`` (variant / httpStatusCode) and falls back to
    the message text.
    """
    auth = fwd._CODEX_ERROR_KIND_AUTH
    generic = fwd._CODEX_ERROR_KIND_GENERIC
    # Structured codexErrorInfo: string variant, tagged object, http status.
    assert fwd._classify_codex_error({"codexErrorInfo": "Unauthorized"}, "nope") == auth
    assert fwd._classify_codex_error({"codexErrorInfo": {"type": "Unauthorized"}}, "nope") == auth
    assert fwd._classify_codex_error({"codexErrorInfo": {"httpStatusCode": 401}}, "nope") == auth
    # The real app-server enum serializes lowercase snake_case; it must match
    # via the structured path (message "nope" has no auth substring to fall
    # back on), case-insensitively.
    assert fwd._classify_codex_error({"codexErrorInfo": "unauthorized"}, "nope") == auth
    assert fwd._classify_codex_error({"codexErrorInfo": {"type": "unauthorized"}}, "nope") == auth
    # Message-text fallback when codexErrorInfo is absent.
    assert fwd._classify_codex_error({}, "Please run codex login") == auth
    assert fwd._classify_codex_error({}, "ChatGPT session expired") == auth
    assert fwd._classify_codex_error({"codexErrorInfo": "Other"}, "disk full") == generic


def test_classify_codex_error_budget_exhausted_not_auth() -> None:
    """AI-gateway budget exhaustion (HTTP 403) must not classify as auth.

    The gateway returns PERMISSION_DENIED with HTTP 403 when a spending budget
    is exhausted.  The 403 and the word "403" in the message would otherwise
    trigger the auth classifier, sending users a misleading re-auth hint.
    """
    generic = fwd._CODEX_ERROR_KIND_GENERIC
    auth = fwd._CODEX_ERROR_KIND_AUTH

    # Realistic message shape from the AI gateway (budget name and id are
    # synthetic; see prod samples for the real shape).
    budget_msg = (
        'unexpected status 403 Forbidden: {"error_code":"PERMISSION_DENIED","message":'
        '"Budget \\"test-budget\\" (00000000-0000-0000-0000-000000000001) has reached its'
        " limit of $100. To continue, contact an admin to increase the budget or use a"
        ' different budget."}'
    )
    # Budget exhaustion is generic even when codexErrorInfo carries a 403 status.
    assert (
        fwd._classify_codex_error({"codexErrorInfo": {"httpStatusCode": 403}}, budget_msg)
        == generic
    )
    # Budget exhaustion is generic even when codexErrorInfo is absent.
    assert fwd._classify_codex_error({}, budget_msg) == generic

    # A disabled per-user rate limit (rate limit is set to 0) is also generic.
    rate_zero_msg = (
        'unexpected status 403 Forbidden: {"error_code":"PERMISSION_DENIED","message":'
        '"rate limit is set to 0 for user test@example.com"}'
    )
    assert fwd._classify_codex_error({}, rate_zero_msg) == generic

    # A genuine 401 auth failure must still classify as auth.
    assert (
        fwd._classify_codex_error({"codexErrorInfo": "unauthorized"}, "401 Unauthorized") == auth
    )
    # A genuine 403 permission error unrelated to budget must still classify as auth.
    assert (
        fwd._classify_codex_error({"codexErrorInfo": {"httpStatusCode": 403}}, "access denied")
        == auth
    )


def test_classify_codex_error_ip_access_list_refusal_not_auth() -> None:
    """A workspace IP access list refusal (HTTP 403) is not a sign-in failure.

    Signing in again cannot clear a network policy, so the re-auth status and
    hint would point the user at the wrong fix.
    """
    generic = fwd._CODEX_ERROR_KIND_GENERIC
    # Synthetic address, workspace and request id; the wording is the gateway's.
    acl_message = (
        "unexpected status 403 Forbidden: Source IP address: 203.0.113.7 is blocked by "
        "Databricks IP ACL for workspace: 1234567890123456 "
        "[ReqId: 00000000-0000-4000-8000-000000000000]"
    )
    structured_403 = {"codexErrorInfo": {"httpStatusCode": 403}}
    assert fwd._classify_codex_error(structured_403, acl_message) == generic
    assert fwd._classify_codex_error({}, acl_message) == generic


@pytest.mark.parametrize(
    "request_id",
    [
        "0000a401-0000-4000-8000-000000000000",
        "00000000-4030-4000-8000-000000000000",
        "00000000-0000-4000-8000-0000000c4013",
    ],
)
def test_classify_codex_error_rate_limit_request_id_not_auth(request_id: str) -> None:
    """A 429 whose request id happens to contain "401"/"403" is not auth.

    The message fallback must match the status only as a standalone token,
    and an explicit rate limit never asks the user to sign in again.
    """
    message = f"exceeded retry limit, last status: 429 Too Many Requests, request id: {request_id}"
    assert fwd._classify_codex_error({}, message) == fwd._CODEX_ERROR_KIND_GENERIC


@pytest.mark.parametrize(
    "message",
    [
        "unexpected status 401 Unauthorized: token expired",
        "unexpected status 403 Forbidden: missing scope",
        "stream error: status 401, request id: 00000000-0000-4000-8000-000000000000",
    ],
)
def test_classify_codex_error_standalone_auth_status_is_auth(message: str) -> None:
    """A real 401/403 status in the message still classifies as auth."""
    assert fwd._classify_codex_error({}, message) == fwd._CODEX_ERROR_KIND_AUTH


def test_terminal_error_from_turn_reads_and_classifies_turn_error() -> None:
    """``_terminal_error_from_turn`` returns the classified ``turn.error``.

    The helper is the single source of truth for "did this turn fail"; both
    edge builders depend on it, so it must read ``turn.error`` and classify it.
    """
    params = {
        "turn": {
            "id": "turn_123",
            "status": "failed",
            "error": {
                "message": "401 Unauthorized: login expired",
                "codexErrorInfo": "Unauthorized",
            },
        }
    }

    error = fwd._terminal_error_from_turn(params)

    assert error is not None
    assert error.message == "401 Unauthorized: login expired"
    assert error.kind == fwd._CODEX_ERROR_KIND_AUTH
    assert error.is_auth is True


def test_terminal_error_from_turn_falls_back_to_error_item() -> None:
    """With no ``turn.error``, an ``error`` ThreadItem in ``turn.items`` is used.

    Both shapes exist in the app-server type system; the fallback keeps the fix
    correct on the version/path that emits the error as an item rather than as a
    ``turn.error`` object.
    """
    params = {
        "turn": {
            "id": "turn_123",
            "status": "completed",
            "items": [
                {"type": "agentMessage", "id": "a", "text": "working"},
                {"type": "error", "message": "please run codex login"},
            ],
        }
    }

    error = fwd._terminal_error_from_turn(params)

    assert error is not None
    assert error.message == "please run codex login"
    assert error.is_auth is True


def test_terminal_error_from_turn_prefers_turn_error_over_item() -> None:
    """``turn.error`` wins when both it and an ``error`` item are present."""
    params = {
        "turn": {
            "id": "turn_123",
            "status": "failed",
            "error": {"message": "from turn.error"},
            "items": [{"type": "error", "message": "from item"}],
        }
    }

    error = fwd._terminal_error_from_turn(params)

    assert error is not None
    assert error.message == "from turn.error"


def test_terminal_error_from_notification_reads_usage_limit() -> None:
    """The standalone Codex ``error`` notification carries the visible reason."""
    error = fwd._terminal_error_from_notification(
        {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "willRetry": False,
            "error": {
                "message": "You've hit your usage limit.",
                "codexErrorInfo": "usageLimitExceeded",
            },
        }
    )

    assert error is not None
    assert error.message == "You've hit your usage limit."
    assert error.kind == fwd._CODEX_ERROR_KIND_GENERIC


@pytest.mark.asyncio
async def test_handle_event_surfaces_non_retrying_error_notification(tmp_path: Path) -> None:
    """A terminal standalone ``error`` notification reaches the session UI."""
    client = _RecordingClient()

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={
            "method": "error",
            "params": {
                "threadId": "thread_123",
                "turnId": "turn_123",
                "willRetry": False,
                "error": {
                    "message": "You've hit your usage limit.",
                    "codexErrorInfo": "usageLimitExceeded",
                },
            },
        },
        usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
    )

    assert client.posts == [
        (
            "/v1/sessions/conv_x/events",
            {
                "type": "external_session_status",
                "data": {
                    "status": "failed",
                    "response_id": "codex_turn_123",
                    "report_id": "codex_turn_123",
                    "output": "You've hit your usage limit.",
                },
            },
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["legacy-message-only", "reconnect-without-http-status"])
async def test_handle_event_ignores_retrying_error_notification(
    tmp_path: Path, shape: str
) -> None:
    """Retryable Codex errors remain internal while Codex retries the turn.

    Without launcher certificate evidence, neither the legacy retry shape nor
    Codex's reconnect notification posts a status edge or interrupts the turn.
    """
    client = _RecordingClient()
    codex_client = _InterruptRecordingCodexClient()
    _seed_active_turn(tmp_path, "turn_123")
    params = (
        {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "willRetry": True,
            "error": {"message": "connection dropped"},
        }
        if shape == "legacy-message-only"
        else _connection_retry_params()
    )

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={"method": "error", "params": params},
        usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
        codex_client=codex_client,  # type: ignore[arg-type]
    )

    assert client.posts == []
    assert codex_client.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [None, "unstructured diagnostic"])
async def test_error_without_usable_detail_leaves_the_turn_to_turn_completed(
    tmp_path: Path, detail: object
) -> None:
    """An ``error`` with no usable detail yields to ``turn/completed``'s real error."""
    _seed_active_turn(tmp_path, "turn_123")
    client = _RecordingClient()
    usage_coalescer = fwd._SessionUsageCoalescer(client, "conv_x")  # type: ignore[arg-type]
    elicitation_tracker = fwd._CodexElicitationTaskTracker()
    forwarder_state = fwd._CodexForwarderState()

    for event in (
        {
            "method": "error",
            "params": {
                "threadId": "thread_123",
                "turnId": "turn_123",
                "willRetry": False,
                "error": detail,
            },
        },
        {
            "method": "turn/completed",
            "params": {
                "threadId": "thread_123",
                "turn": {
                    "id": "turn_123",
                    "status": "failed",
                    "error": {"message": "unexpected status 503 Service Unavailable"},
                },
            },
        },
    ):
        await fwd._handle_event(
            client,  # type: ignore[arg-type]
            session_id="conv_x",
            bridge_dir=tmp_path,
            event=event,  # type: ignore[arg-type]
            usage_coalescer=usage_coalescer,
            elicitation_tracker=elicitation_tracker,
            expected_thread_id="thread_123",
            forwarder_state=forwarder_state,
        )

    assert len(client.posts) == 1
    data = client.posts[0][1]["data"]
    assert {key: data.get(key) for key in ("status", "response_id", "output")} == {
        "status": "failed",
        "response_id": "codex_turn_123",
        "output": "unexpected status 503 Service Unavailable",
    }
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id is None


def _write_rollout(tmp_path: Path, content: bytes) -> None:
    """Write the bridge thread's Codex rollout under the private ``CODEX_HOME``."""
    rollout_dir = tmp_path / "codex-home" / "sessions" / "2026" / "10" / "15"
    rollout_dir.mkdir(parents=True, exist_ok=True)
    (rollout_dir / "rollout-2026-10-15T16-28-06-thread_123.jsonl").write_bytes(content)


def _turn_context_line(model: str | None) -> bytes:
    turn: dict[str, object] = {"turn_id": "turn_0", "cwd": "/repo"}
    if model is not None:
        turn["model"] = model
    return (json.dumps({"type": "turn_context", "payload": turn}) + "\n").encode()


async def _fail_turn(tmp_path: Path, compaction_status: str = "in_progress") -> dict[str, object]:
    """Fail the active turn with a terminal error and return the posted status data."""
    client = _RecordingClient()
    forwarder_state = fwd._CodexForwarderState(
        model="system.ai.gpt-6-1-sol", compaction_status_posted=compaction_status
    )
    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={
            "method": "error",
            "params": {
                "threadId": "thread_123",
                "turnId": "turn_123",
                "willRetry": False,
                "error": {"message": "unexpected status 403 Forbidden: budget limit reached"},
            },
        },
        usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
        forwarder_state=forwarder_state,
    )
    return client.posts[0][1]["data"]


_COMPACTION_MODELS = {
    "compaction_model": "system.ai.gpt-6-astra",
    "selected_model": "system.ai.gpt-6-1-sol",
}
_NO_COMPACTION_MODELS = {"compaction_model": None, "selected_model": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rollout_model", "compaction_status", "catalog_entries", "reported"),
    [
        ("system.ai.gpt-6-astra", "in_progress", None, True),
        (
            "system.ai.gpt-6-astra",
            "in_progress",
            ({"comp_hash": "3000"}, {"comp_hash": "2911"}),
            True,
        ),
        # Matching catalog entries mean Codex compacted on the selected model itself.
        (
            "system.ai.gpt-6-astra",
            "in_progress",
            ({"comp_hash": "3000"}, {"comp_hash": "3000"}),
            False,
        ),
        # With matching hashes, Codex compacts on the model with the larger usable window.
        (
            "system.ai.gpt-6-astra",
            "in_progress",
            (
                {"comp_hash": "3000", "effective_context_window_percent": 95},
                {"comp_hash": "3000", "effective_context_window_percent": 90},
            ),
            True,
        ),
        (
            "system.ai.gpt-6-astra",
            "in_progress",
            (
                {
                    "comp_hash": "3000",
                    "context_window": 300000,
                    "effective_context_window_percent": 80,
                },
                {"comp_hash": "3000", "effective_context_window_percent": 95},
            ),
            False,
        ),
        # A hash declared by only one model can't trigger it, so the windows decide.
        (
            "system.ai.gpt-6-astra",
            "in_progress",
            ({"comp_hash": "3000"}, {}),
            False,
        ),
        # Without both windows, the catalog can't rule the compaction out.
        (
            "system.ai.gpt-6-astra",
            "in_progress",
            ({"comp_hash": "3000", "context_window": None}, {"comp_hash": "3000"}),
            True,
        ),
        # Gateway and Codex spellings of the selected model compare equal.
        ("gpt-6.1-sol", "in_progress", None, False),
        ("system.ai.gpt-6-astra", "completed", None, False),
        (None, "in_progress", None, False),
    ],
    ids=[
        "previous-model",
        "catalog-hash-changed",
        "catalog-rules-it-out",
        "previous-usable-window-larger",
        "selected-usable-window-larger",
        "one-hash-missing",
        "catalog-window-unknown",
        "selected-model",
        "outside-compaction",
        "no-recorded-model",
    ],
)
async def test_error_during_compaction_reports_the_previous_model_it_ran_on(
    tmp_path: Path,
    rollout_model: str | None,
    compaction_status: str,
    catalog_entries: tuple[dict[str, object], dict[str, object]] | None,
    reported: bool,
) -> None:
    """A compaction failure names the rollout's previous model when Codex compacts on it."""
    _seed_active_turn(tmp_path, "turn_123")
    if catalog_entries is not None:
        catalog = tmp_path / "catalog.json"
        catalog.write_text(
            json.dumps(
                {
                    "models": [
                        {"slug": slug, "context_window": 272000, **entry}
                        for slug, entry in zip(
                            ("system.ai.gpt-6-astra", "system.ai.gpt-6-1-sol"),
                            catalog_entries,
                            strict=True,
                        )
                    ]
                }
            ),
            encoding="utf-8",
        )
        (tmp_path / "codex-home").mkdir()
        (tmp_path / "codex-home" / "config.toml").write_text(
            f'model_catalog_json = "{catalog}"\n', encoding="utf-8"
        )
    _write_rollout(tmp_path, _turn_context_line(rollout_model))

    data = await _fail_turn(tmp_path, compaction_status)

    assert data["status"] == "failed"
    assert {key: data.get(key) for key in _COMPACTION_MODELS} == (
        _COMPACTION_MODELS if reported else _NO_COMPACTION_MODELS
    )


@pytest.mark.asyncio
async def test_a_corrupt_rollout_line_does_not_hide_the_previous_model(tmp_path: Path) -> None:
    _seed_active_turn(tmp_path, "turn_123")
    _write_rollout(tmp_path, b"\xff\xfe torn line\n" + _turn_context_line("system.ai.gpt-6-astra"))

    data = await _fail_turn(tmp_path)

    assert {key: data.get(key) for key in _COMPACTION_MODELS} == _COMPACTION_MODELS


@pytest.mark.asyncio
async def test_a_failed_diagnosis_still_posts_the_turn_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The turn is already marked surfaced, so a lost edge would leave no error card."""
    _seed_active_turn(tmp_path, "turn_123")

    def _unreadable(_bridge_dir: Path, _selected_model: str) -> str | None:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(fwd, "_failed_compaction_model", _unreadable)

    data = await _fail_turn(tmp_path)

    assert data["status"] == "failed"
    assert "budget limit reached" in str(data["output"])
    assert {key: data.get(key) for key in _COMPACTION_MODELS} == _NO_COMPACTION_MODELS


@pytest.mark.asyncio
@pytest.mark.parametrize("turn_id", ["old_turn", None])
async def test_stale_or_ambiguous_error_cannot_fail_a_newer_turn(
    tmp_path: Path, turn_id: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger=fwd.__name__)
    _seed_active_turn(tmp_path, "new_turn")
    client = _RecordingClient()
    forwarder_state = fwd._CodexForwarderState()

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={
            "method": "error",
            "params": {
                "threadId": "thread_123",
                "turnId": turn_id,
                "willRetry": False,
                "error": {"message": "old turn failed"},
            },
        },
        usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
        forwarder_state=forwarder_state,
    )

    assert client.posts == []
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id == "new_turn"
    assert forwarder_state.surfaced_terminal_error_turns == set()
    ignored = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_terminal_error_ignored"
    ]
    assert len(ignored) == 1
    assert ignored[0].session_id == "conv_x"
    assert ignored[0].attributes == {"reason": "stale_or_ambiguous_turn"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge_exists", [False, True])
async def test_stateful_idless_error_cannot_fail_an_idle_bridge(
    tmp_path: Path, bridge_exists: bool
) -> None:
    if bridge_exists:
        _seed_active_turn(tmp_path, "previous_turn")
        assert fwd.clear_active_turn_id_if_matches(tmp_path, "previous_turn")
    client = _RecordingClient()
    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={
            "method": "error",
            "params": {
                "threadId": "thread_123",
                "willRetry": False,
                "error": {"message": "unattributed error"},
            },
        },
        usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
        forwarder_state=fwd._CodexForwarderState(),
    )
    assert client.posts == []


@pytest.mark.asyncio
async def test_child_thread_error_needs_no_bridge_to_fail_its_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child thread has no bridge: a detailed error fails its turn once."""
    monkeypatch.chdir(tmp_path)
    client = _RecordingClient()
    forwarder_state = fwd._CodexForwarderState()
    for _ in range(2):
        assert await fwd._maybe_handle_turn_event(
            client,  # type: ignore[arg-type]
            session_id="conv_child",
            bridge_dir=None,
            method="error",
            params={
                "threadId": "thread_child",
                "turnId": "turn_child",
                "willRetry": False,
                "error": {"message": "child turn failed"},
            },
            usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_child"),  # type: ignore[arg-type]
            delta_coalescer=None,
            elicitation_tracker=fwd._CodexElicitationTaskTracker(),
            codex_client=None,
            forwarder_state=forwarder_state,
        )

    statuses = [body["data"]["status"] for _, body in client.posts]
    assert statuses == ["failed"]
    assert forwarder_state.surfaced_terminal_error_turns == {"turn_child"}
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_correlated_error_recovers_a_missed_turn_start(tmp_path: Path) -> None:
    _seed_active_turn(tmp_path, "previous_turn")
    assert fwd.clear_active_turn_id_if_matches(tmp_path, "previous_turn")
    client = _RecordingClient()
    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={
            "method": "error",
            "params": {
                "threadId": "thread_123",
                "turnId": "missed_start_turn",
                "willRetry": False,
                "error": {"message": "turn failed before its start was observed"},
            },
        },
        usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
        forwarder_state=fwd._CodexForwarderState(),
    )
    assert len(client.posts) == 1
    assert client.posts[0][1]["data"]["status"] == "failed"
    assert client.posts[0][1]["data"]["response_id"] == "codex_missed_start_turn"


def _turn_event(
    method: str, turn_id: str, item_type: str | None = None, *, thread_id: str = "thread_123"
) -> dict:
    if item_type is None:
        return {"method": method, "params": {"threadId": thread_id, "turn": {"id": turn_id}}}
    item = {"type": item_type, "id": f"{turn_id}_{item_type}"}
    if item_type == "userMessage":
        item["content"] = [{"type": "text", "text": "Review the change."}]
    else:
        item["text"] = "Reviewed."
    return {
        "method": method,
        "params": {"threadId": thread_id, "turnId": turn_id, "item": item},
    }


@pytest.mark.parametrize(
    ("active_turn_id", "events", "expected_running_turns"),
    [
        pytest.param(
            "turn_123",
            [
                _turn_event("item/started", "turn_123", "userMessage"),
                _turn_event("item/completed", "turn_123", "userMessage"),
                _turn_event("item/completed", "turn_123", "agentMessage"),
            ],
            ["turn_123"],
            id="missed-start",
        ),
        pytest.param(
            "turn_123",
            [
                _turn_event("turn/started", "turn_123"),
                _turn_event("item/completed", "turn_123", "userMessage"),
            ],
            ["turn_123"],
            id="observed-start",
        ),
        pytest.param(
            None,
            [_turn_event("item/completed", "turn_old", "userMessage")],
            [],
            id="no-active-turn",
        ),
        pytest.param(
            None,
            [
                _turn_event("item/started", "turn_123", "userMessage"),
                {"active_turn_id": "turn_123"},
                _turn_event("item/completed", "turn_123", "userMessage"),
                _turn_event("item/completed", "turn_123", "agentMessage"),
            ],
            ["turn_123"],
            id="turn-id-written-after-first-item",
        ),
        pytest.param(
            None,
            [
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": "thread_123",
                        "turnId": "turn_123",
                        "itemId": "turn_123_agentMessage",
                        "delta": "Rev",
                    },
                },
                _turn_event("item/completed", "turn_123", "agentMessage"),
            ],
            ["turn_123"],
            id="start-recovered-from-delta",
        ),
        pytest.param(
            "turn_124",
            [_turn_event("item/completed", "turn_123", "agentMessage")],
            [],
            id="other-turn",
        ),
        pytest.param(
            "turn_123",
            [_turn_event("item/completed", "turn_123", "userMessage", thread_id="thread_side")],
            [],
            id="other-thread",
        ),
    ],
)
@pytest.mark.asyncio
async def test_first_item_reports_running_for_a_turn_whose_start_was_missed(
    tmp_path: Path,
    active_turn_id: str | None,
    events: list[dict],
    expected_running_turns: list[str],
) -> None:
    """A fresh thread subscribes after its first turn started; its first item reports running."""
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_x",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=active_turn_id,
        ),
    )
    client = _RecordingClient()
    forwarder_state = fwd._CodexForwarderState()
    delta_coalescer = fwd._OutputTextDeltaCoalescer(
        client,  # type: ignore[arg-type]
        "conv_x",
        flush_interval_seconds=60.0,
        flush_char_threshold=100_000,
    )
    for event in events:
        if "active_turn_id" in event:
            active_turn_id = event["active_turn_id"]
            update_active_turn_id(tmp_path, active_turn_id)
            continue
        await fwd._post_missed_turn_start(
            client,  # type: ignore[arg-type]
            session_id="conv_x",
            bridge_dir=tmp_path,
            thread_id="thread_123",
            event=event,
            forwarder_state=forwarder_state,
        )
        await fwd._handle_event(
            client,  # type: ignore[arg-type]
            session_id="conv_x",
            bridge_dir=tmp_path,
            event=event,
            usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
            elicitation_tracker=fwd._CodexElicitationTaskTracker(),
            delta_coalescer=delta_coalescer,
            expected_thread_id="thread_123",
            forwarder_state=forwarder_state,
        )
    await delta_coalescer.close()

    statuses = [body for _, body in client.posts if body["type"] == "external_session_status"]
    assert [body["data"]["status"] for body in statuses] == ["running"] * len(
        expected_running_turns
    )
    assert [body["data"]["response_id"] for body in statuses] == [
        f"codex_{turn_id}" for turn_id in expected_running_turns
    ]
    if expected_running_turns:
        assert client.posts[0][1]["type"] == "external_session_status"
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == (
        expected_running_turns[-1] if expected_running_turns else active_turn_id
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("error_first", [True, False])
async def test_handle_event_deduplicates_error_then_terminal_boundary(
    tmp_path: Path, error_first: bool
) -> None:
    """A standalone error owns the terminal status for its turn. After the turn's completion
    it is posted once more, under the completion's report id, so the runner corrects it."""
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_x",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id="turn_123",
        ),
    )
    client = _RecordingClient()
    usage_coalescer = fwd._SessionUsageCoalescer(client, "conv_x")  # type: ignore[arg-type]
    elicitation_tracker = fwd._CodexElicitationTaskTracker()
    forwarder_state = fwd._CodexForwarderState()
    error_event = {
        "method": "error",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "willRetry": False,
            "error": {"message": "You've hit your usage limit."},
        },
    }

    completed_event = {
        "method": "turn/completed",
        "params": {
            "threadId": "thread_123",
            "turn": {
                "id": "turn_123",
                "status": "completed",
                "items": [{"type": "agentMessage", "text": ""}],
            },
        },
    }
    events = [error_event, error_event, completed_event]
    for event in events if error_first else events[::-1]:
        await fwd._handle_event(
            client,  # type: ignore[arg-type]
            session_id="conv_x",
            bridge_dir=tmp_path,
            event=event,
            usage_coalescer=usage_coalescer,
            elicitation_tracker=elicitation_tracker,
            expected_thread_id="thread_123",
            forwarder_state=forwarder_state,
        )

    turn = {"response_id": "codex_turn_123", "report_id": "codex_turn_123"}
    failed = {"status": "failed", **turn, "output": "You've hit your usage limit."}
    assert client.posts == [
        ("/v1/sessions/conv_x/events", {"type": "external_session_status", "data": data})
        for data in ([failed] if error_first else [{"status": "idle", **turn}, failed])
    ]
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "turn_status,reply_type,message_phase",
    [
        ("completed", None, None),
        ("completed", "agentMessage", None),
        ("failed", None, None),
        ("interrupted", None, None),
        pytest.param("completed", "agentMessage", "commentary", id="commentary"),
        pytest.param("completed", "plan", None, id="plan"),
    ],
)
async def test_handle_event_marks_tool_turn_without_reply(
    tmp_path: Path, turn_status: str, reply_type: str | None, message_phase: str | None
) -> None:
    """A successful tool-only turn gets one durable reply before its idle edge."""
    _seed_active_turn(tmp_path, "turn_123")
    client = _RecordingClient()
    state = fwd._CodexForwarderState()
    items = [
        {"type": "commandExecution", "id": "shell_1", "command": "pwd"},
        {
            "type": "mcpToolCall",
            "id": "mcp_1",
            "server": "tools",
            "tool": "search",
            "arguments": {"query": "example"},
            "status": "completed",
            "result": {"content": [{"type": "text", "text": "found"}]},
        },
    ]
    if reply_type is not None:
        items.append({"type": reply_type, "id": "reply_1", "text": "Done."})
        if message_phase is not None:
            items[-1]["phase"] = message_phase
    for item in items:
        await _deliver_to_parent(
            client,
            tmp_path,
            state,
            {
                "method": "item/completed",
                "params": {"threadId": "thread_123", "turnId": "turn_123", "item": item},
            },
        )
    event = _turn_completed("turn_123", turn_status)
    event["params"]["turn"]["items"] = items
    for _ in range(2):
        await _deliver_to_parent(client, tmp_path, state, event)

    messages = [
        body["data"]
        for _, body in client.posts
        if body["type"] == "external_conversation_item" and body["data"]["item_type"] == "message"
    ]
    if message_phase == "commentary":
        assert messages.pop(0)["item_data"]["phase"] == "commentary"
    if reply_type is not None and message_phase != "commentary":
        assert [message["item_data"]["content"] for message in messages] == [
            [{"type": "output_text", "text": "Done."}]
        ]
    elif turn_status == "completed":
        assert messages == [
            {
                "item_type": "message",
                "item_data": {
                    "role": "assistant",
                    "agent": "codex-native-ui",
                    "content": [
                        {
                            "type": "output_text",
                            "text": (
                                "Codex ended this turn without a reply after its last tool call."
                            ),
                        }
                    ],
                },
                "response_id": "codex_turn_123",
                "source_id": "thread_123:turn_123:missing-reply",
            }
        ]
        assert client.posts[-3][1]["data"] == messages[0]
        assert client.posts[-2][1]["data"]["status"] == "idle"
    else:
        assert messages == []


@pytest.mark.asyncio
async def test_recovered_tool_turn_without_reply_gets_one_notice(tmp_path: Path) -> None:
    """A recovered tool-only turn gets one notice before idle, even if a late terminal follows."""
    _seed_active_turn(tmp_path, "turn_123")
    client = _RecordingClient()
    state = fwd._CodexForwarderState()
    tracker = fwd._CodexElicitationTaskTracker()
    turn = {
        "id": "turn_123",
        "status": "completed",
        "items": [{"type": "commandExecution", "id": "shell_1", "command": "pwd"}],
    }
    try:
        await fwd._replay_resume_response(
            client,  # type: ignore[arg-type]
            session_id="conv_x",
            bridge_dir=tmp_path,
            response={"result": {"thread": {"id": "thread_123", "turns": [turn]}}},
            usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
            elicitation_tracker=tracker,
            forwarder_state=state,
            replay_from_turn_id="turn_123",
        )
    finally:
        await tracker.close()
    late_terminal = _turn_completed("turn_123", "completed")
    late_terminal["params"]["turn"]["items"] = turn["items"]
    await _deliver_to_parent(client, tmp_path, state, late_terminal)

    notices = [
        index
        for index, (_, body) in enumerate(client.posts)
        if body["data"].get("source_id") == "thread_123:turn_123:missing-reply"
    ]
    idle = [
        index
        for index, (_, body) in enumerate(client.posts)
        if body["type"] == "external_session_status" and body["data"]["status"] == "idle"
    ]
    assert len(notices) == 1
    assert idle and notices[0] < idle[0]
    notice = client.posts[notices[0]][1]["data"]["item_data"]["content"][0]["text"]
    assert notice == "Codex ended this turn without a reply after its last tool call."


def test_terminal_error_from_turn_none_for_clean_turn() -> None:
    """A turn with no ``error`` object or item yields ``None`` (no false positives)."""
    params = {
        "turn": {
            "id": "turn_123",
            "status": "completed",
            "items": [{"type": "agentMessage", "id": "a", "text": "done"}],
        }
    }

    assert fwd._terminal_error_from_turn(params) is None


def test_terminal_turn_status_edge_error_item_forces_failed(tmp_path: Path) -> None:
    """A ``turn/completed`` carrying an ``error`` item (no ``turn.error``) fails.

    The item-fallback path must flip the live edge to ``failed`` just like the
    ``turn.error`` path does.
    """
    _seed_active_turn(tmp_path, "turn_123")
    params = {
        "turn": {
            "id": "turn_123",
            "status": "completed",
            "items": [{"type": "error", "message": "model stream broke"}],
        }
    }

    edge = fwd._terminal_turn_status_edge(tmp_path, "turn/completed", params)

    assert edge is not None
    assert edge.status == "failed"
    assert edge.error is not None
    assert edge.error.message == "model stream broke"
    assert edge.source == "turn/completed:turn-error"


def test_terminal_turn_status_edge_turn_error_forces_failed(tmp_path: Path) -> None:
    """A ``turn/completed`` carrying ``turn.error`` is forced to ``failed``.

    This is the core of #1108: Codex reported a *completed* boundary, but the
    turn actually failed. The edge must be ``failed`` (not the silent ``idle``
    the method alone implies) and carry the classified error.
    """
    _seed_active_turn(tmp_path, "turn_123")
    params = {
        "turn": {
            "id": "turn_123",
            "status": "failed",
            "error": {"message": "model stream broke"},
        }
    }

    edge = fwd._terminal_turn_status_edge(tmp_path, "turn/completed", params)

    assert edge is not None
    assert edge.status == "failed"
    assert edge.turn_id == "turn_123"
    assert edge.error is not None
    assert edge.error.message == "model stream broke"
    assert edge.error.kind == fwd._CODEX_ERROR_KIND_GENERIC
    assert edge.source == "turn/completed:turn-error"


def test_terminal_turn_status_edge_auth_turn_error_classified(tmp_path: Path) -> None:
    """An auth-classified ``turn.error`` rides the failed edge as ``auth``."""
    _seed_active_turn(tmp_path, "turn_123")
    params = {
        "turn": {
            "id": "turn_123",
            "status": "failed",
            "error": {
                "message": "Forbidden",
                "codexErrorInfo": {"type": "Unauthorized", "httpStatusCode": 403},
            },
        }
    }

    edge = fwd._terminal_turn_status_edge(tmp_path, "turn/completed", params)

    assert edge is not None
    assert edge.status == "failed"
    assert edge.error is not None
    assert edge.error.is_auth is True


def test_terminal_turn_status_edge_failed_status_without_error(tmp_path: Path) -> None:
    """A ``turn.status == "failed"`` with no ``error`` object still fails.

    Defends against an app-server version that records the failed status but
    omits the populated ``turn.error`` — the edge must not fall back to ``idle``.
    """
    _seed_active_turn(tmp_path, "turn_123")
    params = {"turn": {"id": "turn_123", "status": "failed"}}

    edge = fwd._terminal_turn_status_edge(tmp_path, "turn/completed", params)

    assert edge is not None
    assert edge.status == "failed"
    assert edge.error is None
    assert edge.source == "turn/completed:turn-failed"


def test_terminal_turn_status_edge_clean_turn_still_idle(tmp_path: Path) -> None:
    """A genuinely clean ``turn/completed`` still maps to ``idle`` (regression).

    The turn-error check must not break the happy path: no error → the edge
    stays ``idle`` with no attached error.
    """
    _seed_active_turn(tmp_path, "turn_123")
    params = {
        "turn": {
            "id": "turn_123",
            "status": "completed",
            "items": [{"type": "agentMessage", "id": "a", "text": "all good"}],
        }
    }

    edge = fwd._terminal_turn_status_edge(tmp_path, "turn/completed", params)

    assert edge is not None
    assert edge.status == "idle"
    assert edge.error is None
    assert edge.source == "turn/completed"


def test_terminal_turn_status_edge_empty_turn_idle_and_warns(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A zero-item ``turn/completed`` maps to ``idle`` and emits a WARN.

    An empty turn is not an error, but it is unusual enough to log: it maps to
    ``idle`` (so the session closes) while a WARN records the anomaly.
    """
    _seed_active_turn(tmp_path, "turn_123")
    params = {"turn": {"id": "turn_123", "status": "completed", "items": []}}

    with caplog.at_level("WARNING", logger="omnigent.harnesses.codex_native.forwarder"):
        edge = fwd._terminal_turn_status_edge(tmp_path, "turn/completed", params)

    assert edge is not None
    assert edge.status == "idle"
    assert edge.error is None
    assert any(
        "empty turn" in record.getMessage() and record.levelname == "WARNING"
        for record in caplog.records
    ), "expected a WARN log for the empty (zero-item) turn"


def test_omnigent_status_from_resume_turn_error_parity() -> None:
    """Resume parity: a completed resume turn carrying ``turn.error`` → ``failed``.

    Without this, a reconnect that backfills from ``thread/resume`` would close
    the session as ``idle`` even though the turn had errored — the resume-path
    half of the silent-success bug.
    """
    turn_with_error = {
        "id": "turn_123",
        "status": "completed",
        "error": {"message": "rate limited"},
    }
    turn_clean = {
        "id": "turn_123",
        "status": "completed",
        "items": [{"type": "agentMessage", "id": "a", "text": "hi"}],
    }

    assert fwd._omnigent_status_from_resume_turn(turn_with_error) == "failed"
    # Parity check: the clean turn still resolves to idle.
    assert fwd._omnigent_status_from_resume_turn(turn_clean) == "idle"


def test_resume_terminal_status_edge_attaches_error(tmp_path: Path) -> None:
    """The resume edge carries the classified error like the live edge does."""
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_x",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_123",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id="turn_123",
        ),
    )
    turns = [
        {
            "id": "turn_123",
            "status": "failed",
            "error": {"message": "please sign in again"},
        }
    ]

    edge = fwd._resume_turn_status_edge_for_latest_turn(tmp_path, "thread_123", turns)

    assert edge is not None
    assert edge.status == "failed"
    assert edge.error is not None
    assert edge.error.is_auth is True
    assert edge.source == "thread/resume:turn-error"
    # The active turn id is cleared once the terminal edge is derived.
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "expected_output"),
    [
        ("model stream broke", "model stream broke"),
        (
            "Incomplete response returned, reason: max_output_tokens",
            "Incomplete response returned, reason: max_output_tokens\n\n"
            "The model reached its response length limit. Ask it to continue or split "
            "the request into smaller parts.",
        ),
        (
            "Incomplete response returned, reason: content_filter",
            "Incomplete response returned, reason: content_filter",
        ),
        (
            "Invalid max_output_tokens configuration",
            "Invalid max_output_tokens configuration",
        ),
        (
            "Failed to shutdown thread persistence",
            "Failed to shutdown thread persistence",
        ),
    ],
)
async def test_post_turn_status_edge_surfaces_generic_error_output(
    message: str, expected_output: str
) -> None:
    """A failed edge with a generic error surfaces the message as output.

    The reason must reach the server (as ``output``) rather than being dropped;
    a generic error carries no re-auth flag.
    """
    client = _RecordingClient()
    edge = fwd._CodexTurnStatusEdge(
        status="failed",
        turn_id="turn_123",
        source="turn/completed:turn-error",
        error=fwd._CodexTerminalError(
            message=message,
            kind=fwd._CODEX_ERROR_KIND_GENERIC,
        ),
    )

    await fwd._post_turn_status_edge(client, "conv_x", edge)

    assert len(client.posts) == 1
    _url, body = client.posts[0]
    assert body["type"] == "external_session_status"
    data = body["data"]
    assert data["status"] == "failed"
    assert data["output"] == expected_output
    assert edge.error is not None
    assert edge.error.message == message
    # Generic errors do not demand re-auth.
    assert "reauth_required" not in data


@pytest.mark.asyncio
async def test_post_turn_status_edge_auth_error_includes_reauth_hint() -> None:
    """A failed edge with an auth error flags re-auth and appends the hint."""
    client = _RecordingClient()
    edge = fwd._CodexTurnStatusEdge(
        status="failed",
        turn_id="turn_123",
        source="turn/completed:turn-error",
        error=fwd._CodexTerminalError(
            message="401 Unauthorized",
            kind=fwd._CODEX_ERROR_KIND_AUTH,
        ),
    )

    await fwd._post_turn_status_edge(client, "conv_x", edge)

    assert len(client.posts) == 1
    _url, body = client.posts[0]
    data = body["data"]
    assert data["status"] == "failed"
    assert data["reauth_required"] is True
    assert "401 Unauthorized" in data["output"]
    assert fwd._CODEX_REAUTH_HINT in data["output"]


@pytest.mark.asyncio
async def test_provider_token_command_failure_posts_without_codex_login_hint(
    tmp_path: Path,
) -> None:
    """A failed model provider token command is not a Codex login problem."""
    _seed_active_turn(tmp_path, "turn_123")
    message = (
        "provider auth command `isaac` exited with status exit status: 1: [INFO] Access token "
        "expiring. Attempting silent refresh.\n[ERROR] Silent token refresh failed: Failed to "
        "refresh token: HTTP Error 400: Bad Request.\nError: Could not get an AI DevTools "
        "access token. Run `isaac` to log in and try again."
    )
    params = {
        "turn": {
            "id": "turn_123",
            "status": "failed",
            "error": {"message": message, "codexErrorInfo": "other"},
        }
    }
    edge = fwd._terminal_turn_status_edge(tmp_path, "turn/completed", params)
    assert edge is not None
    client = _RecordingClient()

    await fwd._post_turn_status_edge(client, "conv_x", edge)

    data = client.posts[0][1]["data"]
    assert data["status"] == "failed"
    assert data["output"] == message
    assert "reauth_required" not in data


@pytest.mark.asyncio
async def test_post_turn_status_edge_clean_idle_has_no_output(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A normal idle edge (no error) posts status only — the success path."""
    client = _RecordingClient()
    edge = fwd._CodexTurnStatusEdge(status="idle", turn_id="turn_123", source="turn/completed")

    await fwd._post_turn_status_edge(client, "conv_x", edge)

    assert len(client.posts) == 1
    _url, body = client.posts[0]
    data = body["data"]
    assert data["status"] == "idle"
    assert "output" not in data
    assert "reauth_required" not in data
    assert not any(
        getattr(record, "event_name", None) == "codex_turn_status_publication_failed"
        for record in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("flush", ["compaction", "diff"])
@pytest.mark.parametrize("turn_status", ["completed", "failed"])
async def test_terminal_status_survives_flush_auth_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flush: str, turn_status: str
) -> None:
    """Durable output recovers credentials before the known terminal status post."""
    _seed_active_turn(tmp_path, "turn_123")
    state = fwd._CodexForwarderState()
    if flush == "compaction":
        state.compaction_status_posted = "in_progress"
    else:
        state.note_turn_diff("turn_123", "diff --git a/example.py b/example.py")
    failure = DatabricksAuthError("credentials temporarily unavailable")
    event = _turn_completed("turn_123", turn_status)
    if turn_status == "failed":
        event["params"]["turn"]["error"] = {"message": "native turn failed"}
    posts: list[dict[str, Any]] = []
    attempted_types: list[str] = []
    attempted_bodies: list[dict[str, Any]] = []
    monkeypatch.setattr(fwd, "_sleep", AsyncMock())

    class OutputAuthFailure(httpx.Auth):
        def auth_flow(self, request: httpx.Request) -> Any:
            body = json.loads(request.content)
            attempted_types.append(body["type"])
            attempted_bodies.append(body)
            if body["type"] != "external_session_status" and (
                flush == "compaction" or len(attempted_types) == 1
            ):
                raise failure
            yield request

    def accept(request: httpx.Request) -> httpx.Response:
        posts.append(json.loads(request.content))
        return httpx.Response(200, json={"queued": False})

    async with httpx.AsyncClient(
        base_url="http://server.example.test",
        auth=OutputAuthFailure(),
        transport=httpx.MockTransport(accept),
    ) as client:
        if flush == "compaction":
            with pytest.raises(DatabricksAuthError) as caught:
                await _deliver_to_parent(client, tmp_path, state, event)
            assert caught.value is failure
        else:
            await _deliver_to_parent(client, tmp_path, state, event)

    expected = "idle" if turn_status == "completed" else "failed"
    expected_data = {
        "status": expected,
        "response_id": "codex_turn_123",
        "report_id": "codex_turn_123",
    }
    if turn_status == "failed":
        expected_data["output"] = "native turn failed"
    assert posts[-1] == {"type": "external_session_status", "data": expected_data}
    if flush == "compaction":
        assert len(posts) == 1
        assert attempted_types == ["external_compaction_status", "external_session_status"]
    else:
        assert attempted_bodies[0] == attempted_bodies[1]
        assert attempted_types == ["external_conversation_item"] * 3 + ["external_session_status"]
        assert [post["data"]["item_type"] for post in posts[:-1]] == [
            "function_call",
            "function_call_output",
        ]
        assert posts[1]["data"]["item_data"]["output"] == "diff --git a/example.py b/example.py"
    bridge = read_bridge_state(tmp_path)
    assert bridge is not None and bridge.active_turn_id is None
    assert state.turn_failure_surfaced is (turn_status == "failed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_phase",
    [
        "before_status",
        "status_post",
        "after_status",
        "stale",
        "cancelled",
        "cancelled_flush",
        "both_posts",
        "newer_turn",
        "newer_turn_completed",
    ],
)
async def test_terminal_status_publication_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_phase: str,
) -> None:
    """A failed terminal publication names its edge without changing fault propagation."""
    client = _RecordingClient()
    active_turn = "newer_turn" if failure_phase == "stale" else "turn_123"
    _seed_active_turn(tmp_path, active_turn)
    cause = ValueError("private-cause-detail")
    failure = (
        asyncio.CancelledError("private-cancellation-detail")
        if failure_phase in {"cancelled", "cancelled_flush"}
        else DatabricksAuthError("private-auth-detail")
    )

    async def fail(*args: Any, **kwargs: Any) -> None:
        if failure_phase in {"newer_turn", "newer_turn_completed"}:
            update_active_turn_id(tmp_path, "newer_turn")
            if failure_phase == "newer_turn_completed":
                update_active_turn_id(tmp_path, None)
        raise failure from cause

    if failure_phase in {
        "before_status",
        "stale",
        "cancelled_flush",
        "both_posts",
        "newer_turn",
        "newer_turn_completed",
    }:
        monkeypatch.setattr(fwd, "_flush_turn_diff", fail)
    elif failure_phase in {"status_post", "cancelled"}:
        monkeypatch.setattr(client, "post", fail)
    else:
        monkeypatch.setattr(
            fwd._CodexElicitationTaskTracker, "resolve_by_terminal_turn_event", fail
        )

    if failure_phase == "both_posts":

        async def fail_status(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("private-status-detail")

        monkeypatch.setattr(client, "post", fail_status)

    with pytest.raises(type(failure)) as caught:
        await _deliver_to_parent(
            client,
            tmp_path,
            fwd._CodexForwarderState(),
            _turn_completed("turn_123", "completed"),
        )

    assert caught.value is failure
    assert caught.value.__cause__ is cause
    bridge = read_bridge_state(tmp_path)
    assert bridge is not None
    assert bridge.active_turn_id == (
        "newer_turn" if failure_phase in {"stale", "newer_turn"} else None
    )
    assert client.posts == (
        [_status_post({"status": "idle", "response_id": "codex_turn_123"})]
        if failure_phase in {"before_status", "after_status"}
        else []
    )
    records = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_turn_status_publication_failed"
    ]
    if failure_phase == "both_posts":
        assert [r.attributes["delivery_phase"] for r in records] == [
            "before_status",
            "status_post",
        ]
        assert [r.attributes["exception_type"] for r in records] == [
            "DatabricksAuthError",
            "RuntimeError",
        ]
        return
    if failure_phase not in {"before_status", "status_post", "newer_turn", "newer_turn_completed"}:
        assert records == []
        return
    (record,) = records
    assert record.levelno == logging.WARNING
    assert record.session_id == "conv_x"
    assert record.turn_id == "turn_123"
    assert record.attributes == {
        "intended_status": "idle",
        "protocol_source": "turn/completed",
        "delivery_phase": (
            "before_status"
            if failure_phase in {"newer_turn", "newer_turn_completed"}
            else failure_phase
        ),
        "exception_type": "DatabricksAuthError",
        "exception_cause_type": "ValueError",
    }
    assert record.exc_info is None
    assert "private-" not in caplog.text
    assert "private-" not in json.dumps(record.attributes)


_CERTIFICATE_LINE = (
    "Failed to fetch safe flags from proxy: [SSL: SSLV3_ALERT_CERTIFICATE_EXPIRED] "
    "ssl/tls alert certificate expired (_ssl.c:2580)"
)


@pytest.mark.parametrize(
    ("message", "turn_id", "reason"),
    [
        ("Failed to shutdown thread persistence", None, "thread_persistence_shutdown"),
        ("private-error-detail", "child-turn", "unclassified"),
        ("x" * 5000 + "Failed to shutdown thread persistence", "child-turn", "unclassified"),
    ],
)
async def test_status_audit_correlates_child_errors_without_copying_error_text(
    caplog: pytest.LogCaptureFixture,
    message: str,
    turn_id: str | None,
    reason: str,
) -> None:
    caplog.set_level(logging.INFO, logger=fwd._logger.name)
    client = _RecordingClient()
    await fwd._post_turn_status_edge(
        client,
        "child-session",
        fwd._CodexTurnStatusEdge(
            status="failed",
            turn_id=turn_id,
            source="error",
            error=fwd._CodexTerminalError(message=message, kind=fwd._CODEX_ERROR_KIND_GENERIC),
        ),
    )
    [record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_turn_status"
    ]
    assert record.session_id == "child-session"
    assert record.attributes["has_turn_id"] is (turn_id is not None)
    assert record.attributes["has_error"] is True
    assert record.attributes["native_error_kind"] == "generic"
    assert record.attributes["native_error_reason"] == reason
    assert record.attributes["protocol_source"] == "error"
    assert "private-error-detail" not in json.dumps(record.attributes)
    assert message not in record.getMessage()
    assert client.posts[0][1]["data"]["output"] == message


def _connection_retry_params(*, http_status: int | None = None) -> dict:
    """The ``error``/``willRetry`` notification codex-cli 0.154 emits per reconnect."""
    return {
        "threadId": "thread_123",
        "turnId": "turn_123",
        "willRetry": True,
        "error": {
            "message": "Reconnecting... waiting for network",
            "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": http_status}},
            "additionalDetails": "Connection failed: error sending request",
        },
    }


class _InterruptRecordingCodexClient:
    """Codex app-server client stub that records the RPCs the forwarder issues."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []

    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        return {"result": {}}


def _record_launcher_certificate_failure(bridge_dir: Path) -> None:
    failure = detect_certificate_failure(_CERTIFICATE_LINE)
    assert failure is not None
    record_certificate_failure(bridge_dir, failure)


@pytest.mark.asyncio
async def test_handle_event_fails_retrying_turn_on_launcher_certificate_failure(
    tmp_path: Path,
) -> None:
    """A reconnect loop behind a launcher-reported certificate failure fails the turn.

    The failure names the certificate. Codex never ends such a turn on its
    own, so the forwarder interrupts it, publishes the failure with the next
    step, and owns the turn's terminal status so the interrupt's own boundary
    does not flip it back to idle.
    """
    client = _RecordingClient()
    codex_client = _InterruptRecordingCodexClient()
    _seed_active_turn(tmp_path, "turn_123")
    _record_launcher_certificate_failure(tmp_path)
    forwarder_state = fwd._CodexForwarderState(
        parent_session_id="conv_x",
        codex_client=codex_client,  # type: ignore[arg-type]
        model="gpt-5",
    )
    usage_coalescer = fwd._SessionUsageCoalescer(client, "conv_x")  # type: ignore[arg-type]

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={"method": "error", "params": _connection_retry_params()},
        usage_coalescer=usage_coalescer,
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
        codex_client=codex_client,  # type: ignore[arg-type]
        forwarder_state=forwarder_state,
    )

    assert codex_client.requests == [
        ("turn/interrupt", {"threadId": "thread_123", "turnId": "turn_123"})
    ]
    assert len(client.posts) == 1
    url, body = client.posts[0]
    assert url == "/v1/sessions/conv_x/events"
    assert body["type"] == "external_session_status"
    assert body["data"]["status"] == "failed"
    assert body["data"]["response_id"] == "codex_turn_123"
    assert "reauth_required" not in body["data"]
    output = body["data"]["output"]
    assert output.startswith(
        "Codex could not connect to its model endpoint for gpt-5: the TLS certificate has expired"
    )
    assert "SSLV3_ALERT_CERTIFICATE_EXPIRED" in output
    assert "run dbcert" in output
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id is None

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={
            "method": "turn/completed",
            "params": {
                "threadId": "thread_123",
                "turn": {"id": "turn_123", "status": "interrupted", "items": []},
            },
        },
        usage_coalescer=usage_coalescer,
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
        codex_client=codex_client,  # type: ignore[arg-type]
        forwarder_state=forwarder_state,
    )

    # The interrupt's own boundary signals the interruption but never posts a
    # second status edge that would flip the failure back to idle.
    status_posts = [
        body["data"]["status"]
        for _url, body in client.posts
        if body["type"] == "external_session_status"
    ]
    assert status_posts == ["failed"]


@pytest.mark.asyncio
async def test_handle_event_retry_after_mcp_certificate_line_is_left_to_codex(
    tmp_path: Path,
) -> None:
    """An MCP server's expired certificate on stderr does not kill a reconnecting turn."""
    client = _RecordingClient()
    codex_client = _InterruptRecordingCodexClient()
    _seed_active_turn(tmp_path, "turn_123")
    mcp_line = (
        "2026-10-16T12:00:00.000000Z  WARN codex_mcp::rmcp_client: failed to connect MCP "
        "server `docs`: error sending request: invalid peer certificate: Expired"
    )
    failure = detect_certificate_failure(mcp_line)
    if failure is not None:
        record_certificate_failure(tmp_path, failure)

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={"method": "error", "params": _connection_retry_params()},
        usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
        codex_client=codex_client,  # type: ignore[arg-type]
        forwarder_state=fwd._CodexForwarderState(
            parent_session_id="conv_x",
            codex_client=codex_client,  # type: ignore[arg-type]
            model="gpt-5",
        ),
    )

    assert codex_client.requests == []
    assert all(body["data"].get("status") != "failed" for _url, body in client.posts)
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id == "turn_123"


@pytest.mark.asyncio
async def test_handle_event_retry_with_http_status_is_not_blamed_on_certificate(
    tmp_path: Path,
) -> None:
    """A retry that got an HTTP response reached the endpoint over TLS, so Codex keeps retrying."""
    client = _RecordingClient()
    codex_client = _InterruptRecordingCodexClient()
    _seed_active_turn(tmp_path, "turn_123")
    _record_launcher_certificate_failure(tmp_path)

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={"method": "error", "params": _connection_retry_params(http_status=503)},
        usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
        codex_client=codex_client,  # type: ignore[arg-type]
    )

    assert client.posts == []
    assert codex_client.requests == []


@pytest.mark.asyncio
async def test_handle_event_without_turn_state_leaves_retry_to_codex(tmp_path: Path) -> None:
    """Without per-turn state (child sessions) the forwarder neither interrupts nor posts."""
    client = _RecordingClient()
    codex_client = _InterruptRecordingCodexClient()
    _seed_active_turn(tmp_path, "turn_123")
    _record_launcher_certificate_failure(tmp_path)

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={"method": "error", "params": _connection_retry_params()},
        usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
        codex_client=codex_client,  # type: ignore[arg-type]
    )

    assert client.posts == []
    assert codex_client.requests == []
    state = read_bridge_state(tmp_path)
    assert state is not None and state.active_turn_id == "turn_123"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {
            "threadId": "thread_123",
            "turn": {"id": "turn_123", "status": "completed", "items": [{"type": "agentMessage"}]},
        },
        {"threadId": "thread_123", "turnId": "turn_123"},
    ],
    ids=["status-completed", "legacy-turn-id-only"],
)
async def test_completed_turn_clears_launcher_certificate_record(
    tmp_path: Path, params: dict
) -> None:
    """A turn that reaches the model proves the egress works; the launch-time line is forgotten."""
    client = _RecordingClient()
    _seed_active_turn(tmp_path, "turn_123")
    _record_launcher_certificate_failure(tmp_path)

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={"method": "turn/completed", "params": params},
        usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
    )

    assert read_certificate_failure(tmp_path) is None
    assert [post[1]["data"]["status"] for post in client.posts] == ["idle"]


@pytest.mark.asyncio
async def test_interrupted_turn_keeps_launcher_certificate_record(tmp_path: Path) -> None:
    """Stopping a turn that never reached the model is not proof the certificate works."""
    client = _RecordingClient()
    _seed_active_turn(tmp_path, "turn_123")
    _record_launcher_certificate_failure(tmp_path)

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={
            "method": "turn/completed",
            "params": {
                "threadId": "thread_123",
                "turn": {"id": "turn_123", "status": "interrupted", "items": []},
            },
        },
        usage_coalescer=fwd._SessionUsageCoalescer(client, "conv_x"),  # type: ignore[arg-type]
        elicitation_tracker=fwd._CodexElicitationTaskTracker(),
        expected_thread_id="thread_123",
    )

    assert read_certificate_failure(tmp_path) is not None


_SYSTEM_ERROR_OUTPUT = (
    "Codex reported a system error on this thread. Open the terminal for details."
)


def _system_error_event(thread_id: str = "thread_123") -> dict[str, Any]:
    """
    Build a Codex ``thread/status/changed`` envelope reporting a system error.

    :param thread_id: Thread whose status changed, e.g. ``"thread_123"``.
    :returns: Notification envelope dict.
    """
    return {
        "method": "thread/status/changed",
        "params": {"threadId": thread_id, "status": {"type": "systemError"}},
    }


@pytest.mark.asyncio
async def test_system_error_fails_a_thread_no_turn_is_running(tmp_path: Path) -> None:
    """A system error on an idle thread fails the session, since no turn reports it."""
    client = _RecordingClient()
    state = fwd._CodexForwarderState()

    await _deliver_to_parent(client, tmp_path, state, _system_error_event())

    assert client.posts == [
        _status_post({"status": "failed", "output": _SYSTEM_ERROR_OUTPUT}),
    ]


@pytest.mark.asyncio
async def test_system_error_during_a_turn_waits_for_the_turn_outcome(tmp_path: Path) -> None:
    """
    A system error mid-turn can leave the turn running, so the turn's end decides.

    Codex reports some non-fatal errors this way; posting failed here would
    misreport a turn that goes on to complete.
    """
    _seed_active_turn(tmp_path, "turn_1")
    client = _RecordingClient()
    state = fwd._CodexForwarderState()

    await _deliver_to_parent(client, tmp_path, state, _system_error_event())
    assert client.posts == []

    await _deliver_to_parent(client, tmp_path, state, _turn_completed("turn_1", "completed"))

    assert client.posts == [_status_post({"status": "idle", "response_id": "codex_turn_1"})]


@pytest.mark.asyncio
async def test_system_error_after_a_reported_error_is_not_repeated(tmp_path: Path) -> None:
    """A standalone error that already failed the turn is not failed again by the thread state."""
    _seed_active_turn(tmp_path, "turn_1")
    client = _RecordingClient()
    state = fwd._CodexForwarderState()

    await _deliver_to_parent(
        client,
        tmp_path,
        state,
        {
            "method": "error",
            "params": {
                "threadId": "thread_123",
                "turnId": "turn_1",
                "willRetry": False,
                "error": {
                    "message": "You've hit your usage limit.",
                    "codexErrorInfo": "usageLimitExceeded",
                },
            },
        },
    )
    await _deliver_to_parent(client, tmp_path, state, _system_error_event())

    assert client.posts == [
        _status_post(
            {
                "status": "failed",
                "response_id": "codex_turn_1",
                "output": "You've hit your usage limit.",
            }
        ),
    ]


@pytest.mark.asyncio
async def test_system_error_after_a_failed_turn_boundary_is_not_repeated(tmp_path: Path) -> None:
    """A turn that already ended as failed is not failed again by the thread state."""
    _seed_active_turn(tmp_path, "turn_1")
    client = _RecordingClient()
    state = fwd._CodexForwarderState()

    await _deliver_to_parent(client, tmp_path, state, _turn_completed("turn_1", "failed"))
    await _deliver_to_parent(client, tmp_path, state, _system_error_event())

    assert client.posts == [_status_post({"status": "failed", "response_id": "codex_turn_1"})]


@pytest.mark.asyncio
async def test_system_error_after_a_new_turn_is_reported_again(tmp_path: Path) -> None:
    """A turn that starts clears the earlier turn's failure, so a later system error reports."""
    _seed_active_turn(tmp_path, "turn_1")
    client = _RecordingClient()
    state = fwd._CodexForwarderState()

    await _deliver_to_parent(client, tmp_path, state, _turn_completed("turn_1", "failed"))
    await _deliver_to_parent(client, tmp_path, state, _turn_started("turn_2"))
    await _deliver_to_parent(client, tmp_path, state, _turn_completed("turn_2", "completed"))
    await _deliver_to_parent(client, tmp_path, state, _system_error_event())

    assert client.posts == [
        _status_post({"status": "failed", "response_id": "codex_turn_1"}),
        _status_post({"status": "running", "response_id": "codex_turn_2"}),
        _status_post({"status": "idle", "response_id": "codex_turn_2"}),
        _status_post({"status": "failed", "output": _SYSTEM_ERROR_OUTPUT}),
    ]


@pytest.mark.asyncio
async def test_repeated_system_error_is_reported_once(tmp_path: Path) -> None:
    """Repeated system-error reports for an idle thread post one failure."""
    client = _RecordingClient()
    state = fwd._CodexForwarderState()

    await _deliver_to_parent(client, tmp_path, state, _system_error_event())
    await _deliver_to_parent(client, tmp_path, state, _system_error_event())

    assert client.posts == [
        _status_post({"status": "failed", "output": _SYSTEM_ERROR_OUTPUT}),
    ]


@pytest.mark.asyncio
async def test_system_error_on_a_child_thread_is_not_the_sessions_status(tmp_path: Path) -> None:
    """A child thread's system error is not the parent session's failure."""
    client = _RecordingClient()
    state = fwd._CodexForwarderState()
    state.note_child_thread("thread_child", "conv_child")

    await _deliver_to_parent(client, tmp_path, state, _system_error_event("thread_child"))

    assert client.posts == []


_SAFETY_BLOCK_MESSAGE = (
    "This request was blocked by our safety systems. Reason: Potentially unintended activity."
)
_HISTORY_METHODS = {"thread/turns/list", "thread/revert", "thread/rollback"}


class _HistoryCodexClient:
    """App-server stub for the history RPCs a safety-blocked turn triggers.

    :param newest_turn_id: Turn ``thread/turns/list`` reports as newest.
    :param rejections: Error payloads keyed by method, e.g. ``{"thread/revert": {...}}``.
    :param hangs: Method that never gets an answer, e.g. ``"thread/revert"``.
    """

    def __init__(
        self,
        newest_turn_id: str = "turn_123",
        rejections: dict[str, dict] | None = None,
        hangs: str | None = None,
    ) -> None:
        self.requests: list[tuple[str, dict]] = []
        self.newest_turn_id = newest_turn_id
        self.rejections = rejections or {}
        self.hangs = hangs

    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == self.hangs:
            await asyncio.Event().wait()
        if method in self.rejections:
            raise CodexAppServerResponseError(self.rejections[method])
        if method == "thread/turns/list":
            return {"result": {"data": [{"id": self.newest_turn_id}]}}
        return {"result": {}}

    def history_methods(self) -> list[str]:
        return [method for method, _params in self.requests if method in _HISTORY_METHODS]


def _safety_error_event() -> dict[str, Any]:
    return {
        "method": "error",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "willRetry": False,
            "error": {"message": _SAFETY_BLOCK_MESSAGE},
        },
    }


def _safety_failed_turn(message: str | None = _SAFETY_BLOCK_MESSAGE) -> dict[str, Any]:
    turn: dict[str, Any] = {"id": "turn_123", "status": "failed", "items": []}
    if message is not None:
        turn["error"] = {"message": message}
    return {"method": "turn/completed", "params": {"threadId": "thread_123", "turn": turn}}


async def _forward(
    tmp_path: Path, events: list[dict[str, Any]], codex_client: _HistoryCodexClient
) -> _RecordingClient:
    _seed_active_turn(tmp_path, "turn_123")
    client = _RecordingClient()
    state = fwd._CodexForwarderState()
    for event in events:
        await _deliver_to_parent(client, tmp_path, state, event, codex_client=codex_client)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events",
    [[_safety_error_event(), _safety_failed_turn(None)], [_safety_failed_turn()]],
    ids=["error-notification", "turn-error"],
)
async def test_safety_blocked_turn_is_dropped_from_codex_history(
    tmp_path: Path, events: list[dict[str, Any]]
) -> None:
    """A safety refusal fails the turn once and drops it so follow-ups are not refused."""
    codex_client = _HistoryCodexClient()

    client = await _forward(tmp_path, events, codex_client)

    assert codex_client.history_methods() == ["thread/turns/list", "thread/revert"]
    assert ("thread/revert", {"threadId": "thread_123", "beforeTurnId": "turn_123"}) in (
        codex_client.requests
    )
    statuses = [
        body["data"] for _url, body in client.posts if body["type"] == "external_session_status"
    ]
    assert statuses == [
        {
            "status": "failed",
            "response_id": "codex_turn_123",
            "report_id": "codex_turn_123",
            "output": _SAFETY_BLOCK_MESSAGE,
        }
    ]


@pytest.mark.asyncio
async def test_other_turn_failures_stay_in_codex_history(tmp_path: Path) -> None:
    """Only safety refusals are dropped; other failed turns keep their context."""
    codex_client = _HistoryCodexClient()

    await _forward(tmp_path, [_safety_failed_turn("You've hit your usage limit.")], codex_client)

    assert codex_client.history_methods() == []


@pytest.mark.asyncio
async def test_codex_without_thread_revert_rolls_back_the_safety_blocked_turn(
    tmp_path: Path,
) -> None:
    """Codex releases that predate thread/revert drop the refused turn by rollback."""
    unknown_revert = {
        "code": -32600,
        "message": "Invalid request: unknown variant `thread/revert`, expected one of "
        "`initialize`, `thread/rollback`",
    }
    codex_client = _HistoryCodexClient(rejections={"thread/revert": unknown_revert})

    await _forward(tmp_path, [_safety_failed_turn()], codex_client)

    assert codex_client.history_methods() == [
        "thread/turns/list",
        "thread/revert",
        "thread/rollback",
    ]
    assert ("thread/rollback", {"threadId": "thread_123", "numTurns": 1}) in codex_client.requests


@pytest.mark.asyncio
async def test_safety_blocked_turn_is_kept_when_a_newer_turn_exists(tmp_path: Path) -> None:
    """Dropping cuts the thread tail, so a newer turn keeps the refusal in history."""
    codex_client = _HistoryCodexClient(newest_turn_id="turn_456")

    await _forward(tmp_path, [_safety_failed_turn()], codex_client)

    assert codex_client.history_methods() == ["thread/turns/list"]


@pytest.mark.asyncio
async def test_unanswered_drop_does_not_stall_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An app-server that never answers the drop cannot hold up later events."""
    monkeypatch.setattr(fwd, "_CODEX_SAFETY_DROP_TIMEOUT_SECONDS", 0.01)
    codex_client = _HistoryCodexClient(hangs="thread/revert")

    with caplog.at_level(logging.WARNING, logger=fwd.__name__):
        await asyncio.wait_for(_forward(tmp_path, [_safety_failed_turn()], codex_client), 5)

    assert any("could not drop" in record.getMessage() for record in caplog.records)


def _hook_run_params(
    *,
    status: str,
    entries: list[dict[str, str]] | None = None,
    event_name: str = "userPromptSubmit",
    source_path: str | None = "/home/user/.codex/hooks.json",
) -> dict[str, object]:
    """
    Build Codex ``hook/started`` / ``hook/completed`` params for ``turn_123``.

    :param status: Run status, e.g. ``"blocked"``.
    :param entries: Hook output entries, e.g. ``[{"kind": "feedback", "text": "no"}]``.
    :param event_name: Hook event, e.g. ``"userPromptSubmit"``.
    :param source_path: Hook file the run came from; ``None`` omits the field.
    :returns: Notification params shaped like the app-server's ``HookRunSummary``.
    """
    run: dict[str, object] = {
        "id": "hook_run_1",
        "eventName": event_name,
        "status": status,
        "statusMessage": None,
        "entries": entries or [],
        "handlerType": "command",
        "executionMode": "sync",
        "scope": "turn",
        "source": "user",
        "displayOrder": 0,
        "startedAt": 1,
        "completedAt": 2,
        "durationMs": 1,
    }
    if source_path is not None:
        run["sourcePath"] = source_path
    return {"threadId": "thread_123", "turnId": "turn_123", "run": run}


_MISSING_SCRIPT_FEEDBACK = (
    "python3: can't open file '/tmp/plugin/activate.py': [Errno 2] No such file or directory"
)
_ROUTING_HANDOFF_NOTICE = routed_prompt_block_reason("gpt-5.6")


def _hook_run_error(
    params: dict[str, object], bridge_dir: Path, session_id: str = "conv_x"
) -> fwd._CodexTerminalError | None:
    """Classify the hook run in *params* the way the forwarder does for *session_id*."""
    return fwd._terminal_error_from_hook_run(
        fwd._hook_run_from_params(params), bridge_dir=bridge_dir, session_id=session_id
    )


def _owe_replay(bridge_dir: Path, session_id: str = "conv_x") -> None:
    """Record the replay the runner owes *session_id*, as it does before the hook blocks."""
    assert write_pending_replay(
        bridge_dir,
        session_id=session_id,
        prompt="hello",
        blocked_turn_id="turn_123",
        model="gpt-5.6",
    )


def test_terminal_error_from_hook_run_blocked_prompt_carries_hook_output(tmp_path: Path) -> None:
    """A blocked ``userPromptSubmit`` run yields the TUI's label, the hook text, and the file."""
    error = _hook_run_error(
        _hook_run_params(
            status="blocked", entries=[{"kind": "feedback", "text": _MISSING_SCRIPT_FEEDBACK}]
        ),
        tmp_path,
    )

    assert error is not None
    assert error.message == (
        f"Blocked by hook: {_MISSING_SCRIPT_FEEDBACK}\nHook: /home/user/.codex/hooks.json"
    )
    assert error.kind == fwd._CODEX_ERROR_KIND_GENERIC


def test_terminal_error_from_hook_run_stopped_prompt_uses_stop_reason(tmp_path: Path) -> None:
    """A ``continue: false`` run reads as stopped, with its stop reason."""
    error = _hook_run_error(
        _hook_run_params(
            status="stopped",
            entries=[{"kind": "stop", "text": "stopped by hook"}],
            source_path=None,
        ),
        tmp_path,
    )

    assert error is not None
    assert error.message == "Stopped by hook: stopped by hook"


def test_terminal_error_from_hook_run_without_user_output_names_outcome(tmp_path: Path) -> None:
    """Model-addressed ``context`` entries are not user-facing; the label stands alone."""
    error = _hook_run_error(
        _hook_run_params(
            status="blocked",
            entries=[{"kind": "context", "text": "for the model"}],
            source_path=None,
        ),
        tmp_path,
    )

    assert error is not None
    assert error.message == "Blocked by hook"


def test_terminal_error_from_hook_run_mixed_entries_keep_user_facing_order(
    tmp_path: Path,
) -> None:
    """``context`` stays hidden while the user-facing entries keep their order."""
    error = _hook_run_error(
        _hook_run_params(
            status="blocked",
            entries=[
                {"kind": "context", "text": "for the model"},
                {"kind": "warning", "text": "plugin cache is stale"},
                {"kind": "error", "text": _MISSING_SCRIPT_FEEDBACK},
                {"kind": "feedback", "text": "run the plugin sync and retry"},
            ],
            source_path=None,
        ),
        tmp_path,
    )

    assert error is not None
    assert error.message == (
        "Blocked by hook: plugin cache is stale\n"
        f"{_MISSING_SCRIPT_FEEDBACK}\n"
        "run the plugin sync and retry"
    )


@pytest.mark.parametrize(
    "params",
    [
        pytest.param(
            _hook_run_params(
                status="failed", entries=[{"kind": "error", "text": "hook exited with code 1"}]
            ),
            id="failed-run-lets-the-turn-continue",
        ),
        pytest.param(_hook_run_params(status="completed"), id="completed"),
        pytest.param(_hook_run_params(status="running"), id="running"),
        pytest.param(
            _hook_run_params(
                status="blocked",
                event_name="preToolUse",
                entries=[{"kind": "feedback", "text": "no rm -rf"}],
            ),
            id="pre-tool-use-block-denies-a-call-not-the-turn",
        ),
        pytest.param(
            {"threadId": "thread_123", "turnId": "turn_123", "run": "garbage"}, id="malformed"
        ),
    ],
)
def test_terminal_error_from_hook_run_ignores_runs_that_leave_the_turn_running(
    params: dict[str, object], tmp_path: Path
) -> None:
    """Only a halted ``userPromptSubmit`` run is a turn failure."""
    assert _hook_run_error(params, tmp_path) is None


def test_terminal_error_from_hook_run_exempts_routing_handoff_only_while_replay_owed(
    tmp_path: Path,
) -> None:
    """Smart Routing's block is a handoff only while its reason and the owed replay agree.

    The runner records the replay before the route-turn hook blocks and clears
    it once delivered, so the reason text alone (another hook could print it)
    never hides a block, nor does a record left by another session or one
    already delivered. The session's routing marker outlives the replay and
    therefore does not count either.
    """
    routed = _hook_run_params(
        status="blocked", entries=[{"kind": "feedback", "text": _ROUTING_HANDOFF_NOTICE}]
    )

    error = _hook_run_error(routed, tmp_path)
    assert error is not None
    assert error.message.startswith(f"Blocked by hook: {_ROUTING_HANDOFF_NOTICE}")

    _owe_replay(tmp_path, session_id="conv_other")
    assert _hook_run_error(routed, tmp_path) is not None
    _owe_replay(tmp_path)
    assert _hook_run_error(routed, tmp_path) is None
    clear_pending_replay(tmp_path)
    assert _hook_run_error(routed, tmp_path) is not None

    assert write_turn_routing_marker(tmp_path, session_id="conv_x", decision_id="decision_1")
    assert _hook_run_error(routed, tmp_path) is not None
    (tmp_path / MARKER_FILE).unlink()

    _owe_replay(tmp_path)
    for entries in (
        [{"kind": "feedback", "text": f"{ROUTED_PROMPT_BLOCK_PREFIX}gpt-5.6"}],
        [
            {"kind": "feedback", "text": _ROUTING_HANDOFF_NOTICE},
            {"kind": "error", "text": "rejected by the team policy hook"},
        ],
    ):
        assert _hook_run_error(_hook_run_params(status="blocked", entries=entries), tmp_path)


@pytest.mark.asyncio
async def test_handle_event_hook_blocked_prompt_fails_turn_and_owns_terminal_boundary(
    tmp_path: Path,
) -> None:
    """A hook-blocked prompt surfaces as the turn's failure instead of a silent idle.

    Codex follows the ``blocked`` run with a zero-item ``turn/completed``; that
    boundary must not flip the session back to ``idle`` and hide the reason.
    """
    _seed_active_turn(tmp_path, "turn_123")
    client = _RecordingClient()
    usage_coalescer = fwd._SessionUsageCoalescer(client, "conv_x")  # type: ignore[arg-type]
    elicitation_tracker = fwd._CodexElicitationTaskTracker()
    forwarder_state = fwd._CodexForwarderState()

    for event in (
        {"method": "hook/started", "params": _hook_run_params(status="running")},
        {
            "method": "hook/completed",
            "params": _hook_run_params(
                status="blocked", entries=[{"kind": "feedback", "text": _MISSING_SCRIPT_FEEDBACK}]
            ),
        },
        {
            "method": "turn/completed",
            "params": {
                "threadId": "thread_123",
                "turn": {"id": "turn_123", "status": "completed", "items": [], "error": None},
            },
        },
    ):
        await fwd._handle_event(
            client,  # type: ignore[arg-type]
            session_id="conv_x",
            bridge_dir=tmp_path,
            event=event,
            usage_coalescer=usage_coalescer,
            elicitation_tracker=elicitation_tracker,
            expected_thread_id="thread_123",
            forwarder_state=forwarder_state,
        )

    assert client.posts == [
        (
            "/v1/sessions/conv_x/events",
            {
                "type": "external_session_status",
                "data": {
                    "status": "failed",
                    "response_id": "codex_turn_123",
                    "output": (
                        f"Blocked by hook: {_MISSING_SCRIPT_FEEDBACK}\n"
                        "Hook: /home/user/.codex/hooks.json"
                    ),
                },
            },
        )
    ]
    assert forwarder_state.turn_failure_surfaced
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id is None


@pytest.mark.asyncio
async def test_handle_event_failed_hook_run_leaves_turn_lifecycle_alone(tmp_path: Path) -> None:
    """A non-blocking hook failure posts nothing; the turn still ends idle on its own."""
    _seed_active_turn(tmp_path, "turn_123")
    client = _RecordingClient()
    usage_coalescer = fwd._SessionUsageCoalescer(client, "conv_x")  # type: ignore[arg-type]
    elicitation_tracker = fwd._CodexElicitationTaskTracker()
    forwarder_state = fwd._CodexForwarderState()

    for event in (
        {
            "method": "hook/completed",
            "params": _hook_run_params(
                status="failed", entries=[{"kind": "error", "text": "hook exited with code 1"}]
            ),
        },
        {
            "method": "turn/completed",
            "params": {
                "threadId": "thread_123",
                "turn": {
                    "id": "turn_123",
                    "status": "completed",
                    "items": [{"type": "agentMessage", "id": "a", "text": "done"}],
                },
            },
        },
    ):
        await fwd._handle_event(
            client,  # type: ignore[arg-type]
            session_id="conv_x",
            bridge_dir=tmp_path,
            event=event,
            usage_coalescer=usage_coalescer,
            elicitation_tracker=elicitation_tracker,
            expected_thread_id="thread_123",
            forwarder_state=forwarder_state,
        )

    assert client.posts == [
        (
            "/v1/sessions/conv_x/events",
            {
                "type": "external_session_status",
                "data": {"status": "idle", "response_id": "codex_turn_123"},
            },
        )
    ]


@pytest.mark.asyncio
async def test_handle_event_routing_shaped_block_after_replay_posts_failed_edge(
    tmp_path: Path,
) -> None:
    """Once the replay has landed, a block using the routing words is a real rejection.

    The session marker the route-turn hook left behind must not exempt it: the
    forwarder posts the failed edge and owns the terminal boundary as for any
    other hook rejection.
    """
    _seed_active_turn(tmp_path, "turn_123")
    assert write_turn_routing_marker(tmp_path, session_id="conv_x", decision_id="decision_1")
    client = _RecordingClient()
    usage_coalescer = fwd._SessionUsageCoalescer(client, "conv_x")  # type: ignore[arg-type]
    elicitation_tracker = fwd._CodexElicitationTaskTracker()
    forwarder_state = fwd._CodexForwarderState()

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={
            "method": "hook/completed",
            "params": _hook_run_params(
                status="blocked", entries=[{"kind": "feedback", "text": _ROUTING_HANDOFF_NOTICE}]
            ),
        },
        usage_coalescer=usage_coalescer,
        elicitation_tracker=elicitation_tracker,
        expected_thread_id="thread_123",
        forwarder_state=forwarder_state,
    )

    assert len(client.posts) == 1
    path, body = client.posts[0]
    assert path == "/v1/sessions/conv_x/events"
    assert body["data"]["status"] == "failed"
    assert body["data"]["output"].startswith(f"Blocked by hook: {_ROUTING_HANDOFF_NOTICE}")
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id is None


@pytest.mark.asyncio
async def test_handle_event_smart_routing_block_does_not_fail_replayed_turn(
    tmp_path: Path,
) -> None:
    """Smart Routing's deliberate prompt block is a handoff, not a failure.

    The runner replays the prompt on the routed model and waits for the blocked
    turn's own ``turn/completed`` to clear the active turn, so the forwarder
    must post no failed edge and leave that boundary intact. The runner recorded
    the replay it owes before the hook blocked, as it does for real.
    """
    _seed_active_turn(tmp_path, "turn_123")
    _owe_replay(tmp_path)
    client = _RecordingClient()
    usage_coalescer = fwd._SessionUsageCoalescer(client, "conv_x")  # type: ignore[arg-type]
    elicitation_tracker = fwd._CodexElicitationTaskTracker()
    forwarder_state = fwd._CodexForwarderState()

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={
            "method": "hook/completed",
            "params": _hook_run_params(
                status="blocked", entries=[{"kind": "feedback", "text": _ROUTING_HANDOFF_NOTICE}]
            ),
        },
        usage_coalescer=usage_coalescer,
        elicitation_tracker=elicitation_tracker,
        expected_thread_id="thread_123",
        forwarder_state=forwarder_state,
    )

    assert client.posts == []
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == "turn_123"

    await fwd._handle_event(
        client,  # type: ignore[arg-type]
        session_id="conv_x",
        bridge_dir=tmp_path,
        event={
            "method": "turn/completed",
            "params": {
                "threadId": "thread_123",
                "turn": {"id": "turn_123", "status": "completed", "items": [], "error": None},
            },
        },
        usage_coalescer=usage_coalescer,
        elicitation_tracker=elicitation_tracker,
        expected_thread_id="thread_123",
        forwarder_state=forwarder_state,
    )

    assert client.posts == [
        (
            "/v1/sessions/conv_x/events",
            {
                "type": "external_session_status",
                "data": {"status": "idle", "response_id": "codex_turn_123"},
            },
        )
    ]
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id is None

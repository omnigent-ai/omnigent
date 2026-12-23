"""Tests for the typed SSE event payloads.

Each event model wraps a wire shape that the legacy raw-dict emit
sites in workflow.py / approval.py / responses.py produce today.
The tests below verify (a) the typed model constructs and dumps to
the same shape the legacy emits use, (b) the discriminated union
dispatches by ``type``, (c) loose-by-default ``extra="ignore"``
forward compatibility, and (d) MCP-style ``extra="allow"`` on the
elicitation params block.

The event models live in :mod:`omnigent.server.schemas`;
this module only references the request/response schemas in
:mod:`omnigent.server.schemas` for the embedded ``ResponseObject``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from omnigent.entities import Agent
from omnigent.server.routes import builtin_agents
from omnigent.server.routes.sessions import routes_permissions
from omnigent.server.schemas import (
    CancelledEvent,
    CompletedEvent,
    CreatedEvent,
    CreateResponseRequest,
    ElicitationRequestEvent,
    ElicitationRequestParams,
    FailedEvent,
    FailedResponseObject,
    HeartbeatEvent,
    IncompleteEvent,
    InProgressEvent,
    OutputItemDoneEvent,
    OutputTextDeltaEvent,
    QueuedEvent,
    ReasoningStartedEvent,
    ReasoningSummaryTextDeltaEvent,
    ReasoningTextDeltaEvent,
    ResponseObject,
    ServerStreamEvent,
    SessionHeartbeatEvent,
    ToolOutputDeltaEvent,
    _mcp_url_origin,
    mcp_server_summary,
)
from omnigent.spec.types import MCPServerConfig

# ── Round-trip serialization ──────────────────────────────────


def test_output_text_delta_roundtrip() -> None:
    """OutputTextDeltaEvent dumps exactly the legacy raw-dict shape."""
    event = OutputTextDeltaEvent(type="response.output_text.delta", delta="Hello")
    # exclude_none drops the unset sequence_number — matches the
    # producer-side raw dict at workflow.py:818.
    assert event.model_dump(exclude_none=True) == {
        "type": "response.output_text.delta",
        "delta": "Hello",
    }


def test_reasoning_started_roundtrip() -> None:
    """ReasoningStartedEvent has no fields beyond type."""
    event = ReasoningStartedEvent(type="response.reasoning.started")
    assert event.model_dump(exclude_none=True) == {
        "type": "response.reasoning.started",
    }


def test_reasoning_text_delta_roundtrip() -> None:
    event = ReasoningTextDeltaEvent(type="response.reasoning_text.delta", delta="Considering")
    assert event.model_dump(exclude_none=True) == {
        "type": "response.reasoning_text.delta",
        "delta": "Considering",
    }


def test_reasoning_summary_text_delta_roundtrip() -> None:
    event = ReasoningSummaryTextDeltaEvent(
        type="response.reasoning_summary_text.delta", delta="Will use search"
    )
    assert event.model_dump(exclude_none=True) == {
        "type": "response.reasoning_summary_text.delta",
        "delta": "Will use search",
    }


def test_output_item_done_roundtrip() -> None:
    """OutputItemDoneEvent passes the inner item dict through verbatim."""
    item = {
        "id": "fc_abc123",
        "type": "function_call",
        "status": "action_required",
        "name": "search.web",
        "arguments": '{"q": "foo"}',
        "call_id": "call_xyz",
    }
    event = OutputItemDoneEvent(type="response.output_item.done", item=item)
    assert event.model_dump(exclude_none=True) == {
        "type": "response.output_item.done",
        "item": item,
    }


def test_heartbeat_roundtrip_minimal() -> None:
    """
    HeartbeatEvent without timing metadata round-trips to just the
    type — older AP→harness pairs that pre-date the field addition
    must keep parsing cleanly.

    What breaks if this fails: a harness that emits the legacy
    ``HeartbeatEvent(type="response.heartbeat")`` shape would
    fail validation at the AP-side consumer, killing every turn
    those harnesses run.
    """
    event = HeartbeatEvent(type="response.heartbeat")
    # exclude_none drops the timing fields — wire stays minimal
    # for legacy emitters.
    assert event.model_dump(exclude_none=True) == {
        "type": "response.heartbeat",
    }
    assert event.server_time is None
    assert event.last_event_seq is None


def test_heartbeat_roundtrip_with_timing_metadata() -> None:
    """
    HeartbeatEvent populated with ``server_time`` and
    ``last_event_seq`` round-trips both fields verbatim per
    contract §Heartbeats.

    What breaks if this fails: consumers can't detect clock
    drift (no server_time) or dropped events (no
    last_event_seq), regressing the contract's dead-detection
    promise.
    """
    event = HeartbeatEvent(
        type="response.heartbeat",
        server_time="2026-04-27T15:30:00Z",
        last_event_seq=42,
    )
    assert event.model_dump(exclude_none=True) == {
        "type": "response.heartbeat",
        "server_time": "2026-04-27T15:30:00Z",
        "last_event_seq": 42,
    }
    # Round-trip through JSON to guarantee the wire shape
    # matches the contract — pydantic's serialization could
    # silently rename these on a future bump and only a JSON
    # round-trip would catch it.
    raw = event.model_dump_json(exclude_none=True)
    assert '"server_time":"2026-04-27T15:30:00Z"' in raw
    assert '"last_event_seq":42' in raw


def test_session_heartbeat_roundtrip_minimal() -> None:
    """
    SessionHeartbeatEvent without server_time round-trips to just the type.

    What breaks if this fails: the session-stream route emits the
    minimal ``{"type": "session.heartbeat"}`` shape from the
    pub-sub layer on idle, and the SDK / external consumers must
    parse it cleanly. A regression here makes idle-stream keepalive
    fail validation at the route's wire boundary.
    """
    event = SessionHeartbeatEvent(type="session.heartbeat")
    assert event.model_dump(exclude_none=True) == {
        "type": "session.heartbeat",
    }
    assert event.server_time is None


def test_elicitation_request_roundtrip() -> None:
    """ElicitationRequestEvent matches approval.py:175 wire shape verbatim."""
    params = ElicitationRequestParams(
        mode="form",
        message="Approve running 'rm -rf /tmp/cache'?",
        requestedSchema={
            "type": "object",
            "properties": {"approve": {"type": "boolean"}},
        },
        phase="pre_tool_use",
        policy_name="approve_shell_commands",
        content_preview="rm -rf /tmp/cache",
    )
    event = ElicitationRequestEvent(
        type="response.elicitation_request",
        elicitation_id="elicit_abc123",
        params=params,
    )
    dumped = event.model_dump(exclude_none=True)
    # method is the MCP standard literal — kept default-on so producers
    # don't have to re-state it but parsers see it explicitly.
    assert dumped == {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit_abc123",
        "method": "elicitation/create",
        "params": {
            "mode": "form",
            "message": "Approve running 'rm -rf /tmp/cache'?",
            "requestedSchema": {
                "type": "object",
                "properties": {"approve": {"type": "boolean"}},
            },
            "phase": "pre_tool_use",
            "policy_name": "approve_shell_commands",
            "content_preview": "rm -rf /tmp/cache",
        },
    }


@pytest.fixture
def sample_response_object() -> ResponseObject:
    """Minimal ResponseObject for terminal-event tests."""
    return ResponseObject(
        id="resp_abc123",
        status="completed",
        model="research-agent",
        created_at=1234567890,
    )


@pytest.mark.parametrize(
    "event_class,type_literal,status_value",
    [
        # Initial events
        (CreatedEvent, "response.created", "queued"),
        (QueuedEvent, "response.queued", "queued"),
        (InProgressEvent, "response.in_progress", "in_progress"),
        # Terminal events
        (CompletedEvent, "response.completed", "completed"),
        (FailedEvent, "response.failed", "failed"),
        (CancelledEvent, "response.cancelled", "cancelled"),
        (IncompleteEvent, "response.incomplete", "incomplete"),
    ],
)
def test_response_envelope_event_carries_real_response_object(
    event_class: type,
    type_literal: str,
    status_value: str,
    sample_response_object: ResponseObject,
) -> None:
    """Initial + terminal envelope events embed a real ResponseObject.

    Covers both initial (created / queued / in_progress) and
    terminal (completed / failed / cancelled / incomplete) event
    variants — they all wrap a :class:`ResponseObject`. Catches a
    regression where the ``response`` field was loosened to
    ``dict[str, Any]`` — the typed contract requires
    :class:`ResponseObject` so consumers can read structured fields
    without a second parse step.
    """
    response = sample_response_object.model_copy(update={"status": status_value})
    event = event_class(type=type_literal, response=response.model_dump())
    # response field must be a real ResponseObject, not a dict — so
    # downstream consumers see typed field access.
    assert isinstance(event.response, (ResponseObject, FailedResponseObject))
    assert event.response.status == status_value
    # model_dump produces the canonical wire shape with response nested.
    dumped = event.model_dump(exclude_none=True)
    assert dumped["type"] == type_literal
    assert dumped["response"]["id"] == "resp_abc123"
    assert dumped["response"]["status"] == status_value


# ── Discriminated union dispatch ──────────────────────────────


@pytest.mark.parametrize(
    "raw_dict,expected_class",
    [
        (
            {"type": "response.output_text.delta", "delta": "x"},
            OutputTextDeltaEvent,
        ),
        (
            {
                "type": "response.function_call_output.delta",
                "call_id": "call_123",
                "delta": "x",
            },
            ToolOutputDeltaEvent,
        ),
        ({"type": "response.reasoning.started"}, ReasoningStartedEvent),
        (
            {"type": "response.reasoning_text.delta", "delta": "x"},
            ReasoningTextDeltaEvent,
        ),
        (
            {"type": "response.reasoning_summary_text.delta", "delta": "x"},
            ReasoningSummaryTextDeltaEvent,
        ),
        (
            {"type": "response.output_item.done", "item": {"id": "x"}},
            OutputItemDoneEvent,
        ),
        ({"type": "response.heartbeat"}, HeartbeatEvent),
        ({"type": "session.heartbeat"}, SessionHeartbeatEvent),
        (
            {
                "type": "response.elicitation_request",
                "elicitation_id": "e1",
                "params": {"message": "ok?"},
            },
            ElicitationRequestEvent,
        ),
    ],
)
def test_response_stream_event_dispatches_to_concrete_class(
    raw_dict: dict[str, Any], expected_class: type
) -> None:
    """TypeAdapter routes raw dicts to the right typed model via type."""
    adapter: TypeAdapter[ServerStreamEvent] = TypeAdapter(ServerStreamEvent)
    parsed = adapter.validate_python(raw_dict)
    # type(parsed) must equal expected_class — if the discriminator
    # changes (or a variant gets removed from the union), this flips
    # to a different class or raises.
    assert type(parsed) is expected_class


@pytest.mark.parametrize(
    "type_literal,expected_class,status_value",
    [
        # Initial events
        ("response.created", CreatedEvent, "queued"),
        ("response.queued", QueuedEvent, "queued"),
        ("response.in_progress", InProgressEvent, "in_progress"),
        # Terminal events
        ("response.completed", CompletedEvent, "completed"),
        ("response.failed", FailedEvent, "failed"),
        ("response.cancelled", CancelledEvent, "cancelled"),
        ("response.incomplete", IncompleteEvent, "incomplete"),
    ],
)
def test_response_stream_event_dispatches_envelope_events(
    type_literal: str,
    expected_class: type,
    status_value: str,
    sample_response_object: ResponseObject,
) -> None:
    """Each envelope event variant dispatches to its concrete class.

    Covers initial (created / queued / in_progress) and terminal
    (completed / failed / cancelled / incomplete) — they all share
    the same wire shape (``{"type", "response"}``) and only the
    type discriminator distinguishes them. Catches a regression
    where any envelope variant gets removed from the union (the
    dispatch flips to ValidationError) or its discriminator
    literal drifts (the dispatch picks the wrong class).
    """
    response = sample_response_object.model_copy(update={"status": status_value})
    adapter: TypeAdapter[ServerStreamEvent] = TypeAdapter(ServerStreamEvent)
    raw = {
        "type": type_literal,
        "response": response.model_dump(),
    }
    parsed = adapter.validate_python(raw)
    assert type(parsed) is expected_class
    # Narrow ``parsed`` to the 7-class envelope union so mypy sees
    # the .response field; the type(parsed) check above proves the
    # exact variant.
    assert isinstance(
        parsed,
        (
            CreatedEvent,
            QueuedEvent,
            InProgressEvent,
            CompletedEvent,
            FailedEvent,
            CancelledEvent,
            IncompleteEvent,
        ),
    )
    # response field round-trips back to a ResponseObject — proves
    # the union didn't downgrade it to a dict.
    assert isinstance(parsed.response, (ResponseObject, FailedResponseObject))
    assert parsed.response.id == "resp_abc123"
    assert parsed.response.status == status_value


def test_response_failed_accepts_preallocation_failure_payload() -> None:
    """Transport failures may occur before response metadata is allocated."""
    adapter: TypeAdapter[ServerStreamEvent] = TypeAdapter(ServerStreamEvent)

    parsed = adapter.validate_python(
        {
            "type": "response.failed",
            "response": {
                "status": "failed",
                "error": {
                    "code": "connection_error",
                    "message": "Harness stream connection error",
                    "type": "RemoteProtocolError",
                },
            },
        }
    )

    assert isinstance(parsed, FailedEvent)
    assert type(parsed.response) is FailedResponseObject
    assert parsed.response.id is None
    assert parsed.response.model is None
    assert parsed.response.created_at is None
    assert parsed.response.error is not None
    assert parsed.response.error.code == "connection_error"
    assert "id" not in parsed.response.model_dump()
    assert "model" not in parsed.response.model_dump()
    assert "created_at" not in parsed.response.model_dump()


def test_response_failed_accepts_allocated_response_model() -> None:
    """Harnesses may construct a failed event from a strict response model."""
    response = ResponseObject(
        id="resp_abc123",
        status="failed",
        model="test-agent",
        created_at=1,
        error={"code": "model_not_found", "message": "model not found"},
    )

    event = FailedEvent(type="response.failed", response=response)

    assert event.response is response


@pytest.mark.parametrize(
    "event_type,status",
    [
        ("response.created", "queued"),
        ("response.queued", "queued"),
        ("response.in_progress", "in_progress"),
        ("response.completed", "completed"),
        ("response.cancelled", "cancelled"),
        ("response.incomplete", "incomplete"),
    ],
)
def test_nonfailed_response_events_reject_missing_metadata(event_type: str, status: str) -> None:
    """Only pre-allocation failure events may omit response metadata."""
    adapter: TypeAdapter[ServerStreamEvent] = TypeAdapter(ServerStreamEvent)

    with pytest.raises(ValidationError):
        adapter.validate_python(
            {
                "type": event_type,
                "response": {"status": status},
            }
        )


def test_response_stream_event_rejects_unknown_type() -> None:
    """Discriminated union fails loud on type values it doesn't know.

    A ``response.something_invented`` event indicates either a typo on
    the producer side or a contract version skew where the consumer
    is older than the producer. Either way, fail loud rather than
    silently dropping the event.
    """
    adapter: TypeAdapter[ServerStreamEvent] = TypeAdapter(ServerStreamEvent)
    with pytest.raises(ValidationError):
        adapter.validate_python({"type": "response.something_invented"})


# ── Required-field validation ─────────────────────────────────


@pytest.mark.parametrize(
    "event_class,kwargs",
    [
        # delta is required for the text/reasoning delta events —
        # producing one of these without text means the producer is
        # broken; fail loud at parse time.
        (OutputTextDeltaEvent, {"type": "response.output_text.delta"}),
        (
            ToolOutputDeltaEvent,
            {"type": "response.function_call_output.delta", "call_id": "call_123"},
        ),
        (
            ReasoningTextDeltaEvent,
            {"type": "response.reasoning_text.delta"},
        ),
        (
            ReasoningSummaryTextDeltaEvent,
            {"type": "response.reasoning_summary_text.delta"},
        ),
        # item is required for output_item.done — without it, consumers
        # have nothing to render.
        (OutputItemDoneEvent, {"type": "response.output_item.done"}),
        # ElicitationRequestEvent needs both correlation id and params
        # (consumers can't reply without the id; can't render without
        # the params).
        (
            ElicitationRequestEvent,
            {
                "type": "response.elicitation_request",
                "elicitation_id": "e1",
            },
        ),
        (
            ElicitationRequestEvent,
            {
                "type": "response.elicitation_request",
                "params": {"message": "?"},
            },
        ),
        # Terminal events require a response object — that's the
        # entire payload, not just a nice-to-have.
        (CompletedEvent, {"type": "response.completed"}),
        (FailedEvent, {"type": "response.failed"}),
    ],
)
def test_event_missing_required_field_fails_loud(
    event_class: type, kwargs: dict[str, Any]
) -> None:
    """Each event raises ValidationError on a missing required field.

    Catches regressions where a load-bearing field gets a default of
    ``None`` (which would silently accept malformed events). Per the
    contract's loose-by-default discipline, fields the receiver
    actually uses MUST be required.
    """
    with pytest.raises(ValidationError):
        event_class(**kwargs)


def test_elicitation_request_params_requires_message() -> None:
    """The MCP-standard ``message`` field is required (no implicit empty)."""
    with pytest.raises(ValidationError):
        ElicitationRequestParams()  # type: ignore[call-arg]


# ── Loose-by-default forward compatibility ────────────────────


@pytest.mark.parametrize(
    "event_class,base_kwargs",
    [
        (
            OutputTextDeltaEvent,
            {"type": "response.output_text.delta", "delta": "x"},
        ),
        (HeartbeatEvent, {"type": "response.heartbeat"}),
        (
            OutputItemDoneEvent,
            {"type": "response.output_item.done", "item": {"id": "i"}},
        ),
    ],
)
def test_event_silently_drops_unknown_fields(
    event_class: type, base_kwargs: dict[str, Any]
) -> None:
    """Forward-compat: unknown top-level fields are silently dropped.

    This is the v1 validation discipline (extra="ignore" on event
    models) — newer producers can add fields without breaking older
    parsers. Required for the contract's "version skew doesn't
    break harnesses" guarantee.
    """
    parsed = event_class(**base_kwargs, future_field="surprise")
    dumped = parsed.model_dump(exclude_none=True)
    # The unknown field is dropped — not preserved, not raised.
    assert "future_field" not in dumped


def test_elicitation_request_params_preserves_unknown_fields() -> None:
    """ElicitationRequestParams uses extra="allow" to mirror MCP.

    MCP's ElicitRequestParams allows arbitrary extras under params
    (the spec uses extra="allow") so MCP servers can attach context.
    Our params model preserves the same behavior so an MCP server's
    elicitation/create call traversing harness → Omnigent → client doesn't
    lose fields the MCP server attached.
    """
    params = ElicitationRequestParams(
        message="hi",
        # mcp_specific_field is NOT declared on the model — extra="allow"
        # should preserve it through model_dump.
        mcp_specific_field="server-defined-context",  # type: ignore[call-arg]
    )
    dumped = params.model_dump(exclude_none=True)
    # If extra were "ignore", this would fail (field stripped).
    assert dumped["mcp_specific_field"] == "server-defined-context"


# ── Sequence-number ambient field ─────────────────────────────


def test_sequence_number_defaults_to_none() -> None:
    """Producers leave sequence_number unset; AP's serializer assigns it.

    Verifies the producer-side contract — the field exists for
    consumers but doesn't burden producers with assigning it.
    """
    event = HeartbeatEvent(type="response.heartbeat")
    assert event.sequence_number is None
    # exclude_none drops it from the wire shape on the producer side
    # (matches the legacy raw-dict emit behavior).
    assert "sequence_number" not in event.model_dump(exclude_none=True)


def test_sequence_number_included_when_assigned() -> None:
    """Once assigned, sequence_number rides on the wire shape."""
    event = HeartbeatEvent(type="response.heartbeat", sequence_number=42)
    dumped = event.model_dump(exclude_none=True)
    assert dumped["sequence_number"] == 42


# ── CreateResponseRequest model validator ─────────────────────


def test_create_response_request_model_required_for_fresh_conversation() -> None:
    """
    model=None without previous_response_id raises ValidationError (→ 422).

    The validator enforces that fresh conversations must name an agent.
    Without it, downstream code would fail deep inside the handler with
    an obscure error rather than a clean 422 at the API boundary.

    What breaks if this fails: a caller can POST ``{input: "hi"}`` with
    no model, bypass Pydantic, and reach the route handler with
    ``req.model=None`` — the handler then has no agent to resolve and
    raises a 400 runtime error or hits a None-dereference.
    """
    with pytest.raises(ValidationError):
        CreateResponseRequest(input="hi")


@pytest.mark.parametrize(
    "kwargs",
    [
        # Fresh conversation with explicit model — the normal path.
        {"input": "hi", "model": "my-agent"},
        # Continuation turn: model omitted because server resolves agent
        # from the prior task. This is the idle-injection path.
        {"input": "hi", "previous_response_id": "resp_abc123"},
        # Continuation turn with model explicitly repeated — also valid.
        {
            "input": "hi",
            "model": "my-agent",
            "previous_response_id": "resp_abc123",
        },
    ],
)
def test_create_response_request_model_validator_accepts_valid_payloads(
    kwargs: dict[str, Any],
) -> None:
    """
    CreateResponseRequest constructs without error for all valid payload
    shapes: fresh turn with model, continuation without model, and
    continuation with model repeated.

    What breaks if this fails: valid client requests are rejected with
    422 — either fresh turns fail because model is treated as always
    required, or continuation turns fail because model=None is always
    rejected.
    """
    req = CreateResponseRequest(**kwargs)
    assert req.input == "hi"
    # model and previous_response_id carry through verbatim — Pydantic
    # must not strip or coerce either field during validation.
    if "model" in kwargs:
        assert req.model == kwargs["model"]
    if "previous_response_id" in kwargs:
        assert req.previous_response_id == kwargs["previous_response_id"]


def test_session_create_git_requires_host_id() -> None:
    """``git`` without ``host_id`` is rejected at validation (422).

    Worktree creation needs a host; failing in the model means the
    route returns 422 instead of reaching the worktree path and
    failing late. If this validator is dropped, the request would
    validate and the error would surface deeper in the create flow.
    """
    from omnigent.server.schemas import SessionCreateRequest, SessionGitOptions

    with pytest.raises(ValidationError, match="git worktree creation requires host_id"):
        SessionCreateRequest(
            agent_id="ag_x",
            git=SessionGitOptions(branch_name="feature/x"),
        )


def test_session_title_request_limits() -> None:
    """User titles allow 200 characters, while default generated titles allow 100."""
    from omnigent.entities import (
        DEFAULT_GENERATED_TITLE_MAX_CHARS,
        USER_SESSION_TITLE_MAX_CHARS,
    )
    from omnigent.server.schemas import (
        AutomaticSessionRenameRequest,
        SessionCreateMetadata,
        SessionCreateRequest,
        SessionForkRequest,
        UpdateSessionRequest,
    )

    user_title = "x" * USER_SESSION_TITLE_MAX_CHARS
    user_requests = (
        SessionCreateRequest(agent_id="ag_x", title=user_title),
        SessionCreateMetadata(title=user_title),
        SessionForkRequest(title=user_title),
        UpdateSessionRequest(title=user_title),
    )
    assert all(request.title == user_title for request in user_requests)

    for request_type, kwargs in (
        (SessionCreateRequest, {"agent_id": "ag_x"}),
        (SessionCreateMetadata, {}),
        (SessionForkRequest, {}),
        (UpdateSessionRequest, {}),
    ):
        with pytest.raises(ValidationError, match="at most 200 characters"):
            request_type(title=user_title + "x", **kwargs)

    generated_title = "x" * DEFAULT_GENERATED_TITLE_MAX_CHARS
    assert AutomaticSessionRenameRequest(title=generated_title).title == generated_title
    with pytest.raises(ValidationError, match="at most 100 characters"):
        AutomaticSessionRenameRequest(title=generated_title + "x")


def test_session_create_git_with_host_id_ok() -> None:
    """``git`` with ``host_id`` validates cleanly."""
    from omnigent.server.schemas import SessionCreateRequest, SessionGitOptions

    req = SessionCreateRequest(
        agent_id="ag_x",
        host_id="host_abc",
        workspace="/repo",
        git=SessionGitOptions(branch_name="feature/x"),
    )
    assert req.git is not None
    assert req.git.branch_name == "feature/x"


def test_session_git_existing_worktree_still_requires_host_id() -> None:
    """``git`` in bind mode without ``host_id`` is rejected (422).

    ``existing_worktree`` records the branch as the session's
    ``git_branch``, which is only meaningful for a host-bound session —
    so the ``git`` → ``host_id`` requirement applies to bind mode too.
    """
    from omnigent.server.schemas import SessionCreateRequest, SessionGitOptions

    with pytest.raises(ValidationError, match="git worktree creation requires host_id"):
        SessionCreateRequest(
            agent_id="ag_x",
            workspace="/repo/worktrees/feature-x",
            git=SessionGitOptions(branch_name="feature/x", existing_worktree=True),
        )


def test_session_git_existing_worktree_rejects_base_branch() -> None:
    """Bind mode + ``base_branch`` is contradictory and rejected (422).

    ``base_branch`` selects the ref a *new* branch forks from; it is
    meaningless when binding to a worktree that already exists.
    """
    from omnigent.server.schemas import SessionGitOptions

    with pytest.raises(
        ValidationError, match="base_branch cannot be set when existing_worktree is true"
    ):
        SessionGitOptions(branch_name="feature/x", base_branch="main", existing_worktree=True)


def test_session_git_existing_branch_rejects_base_branch() -> None:
    """Recreate mode + ``base_branch`` is contradictory and rejected (422).

    An existing branch has no base to fork; sending both would be an
    ambiguous request.
    """
    from omnigent.server.schemas import SessionGitOptions

    with pytest.raises(
        ValidationError, match="base_branch cannot be set when existing_branch is true"
    ):
        SessionGitOptions(branch_name="fix-1", base_branch="main", existing_branch=True)


def test_session_git_existing_branch_rejects_existing_worktree() -> None:
    """``existing_branch`` and ``existing_worktree`` are distinct modes (422).

    Bind mode reuses a directory that exists; recreate mode makes a new
    directory for a branch that exists — both at once is contradictory.
    """
    from omnigent.server.schemas import SessionGitOptions

    with pytest.raises(
        ValidationError, match="existing_branch and existing_worktree cannot both be true"
    ):
        SessionGitOptions(branch_name="fix-1", existing_branch=True, existing_worktree=True)


def test_session_git_existing_branch_ok() -> None:
    """Recreate mode alone validates cleanly and round-trips the flag."""
    from omnigent.server.schemas import SessionGitOptions

    git = SessionGitOptions(branch_name="fix-1", existing_branch=True)
    assert git.existing_branch is True
    assert git.base_branch is None


def test_session_git_existing_worktree_with_host_id_ok() -> None:
    """Bind mode with ``host_id`` and no ``base_branch`` validates cleanly."""
    from omnigent.server.schemas import SessionCreateRequest, SessionGitOptions

    req = SessionCreateRequest(
        agent_id="ag_x",
        host_id="host_abc",
        workspace="/repo/worktrees/feature-x",
        git=SessionGitOptions(branch_name="feature/x", existing_worktree=True),
    )
    assert req.git is not None
    assert req.git.existing_worktree is True
    assert req.git.branch_name == "feature/x"


def test_session_create_host_type_defaults_external() -> None:
    """
    ``host_type`` defaults to ``"external"`` — the pre-existing
    contract for every client that doesn't send the field (backcompat).
    """
    from omnigent.server.schemas import SessionCreateRequest

    req = SessionCreateRequest(agent_id="ag_x")
    assert req.host_type == "external"


def test_session_create_managed_host_id_names_the_new_host() -> None:
    """
    A managed create's ``host_id`` names the sandbox host it provisions, in
    the shape the server mints (``uuid.uuid4().hex``). It moves to
    ``requested_host_id`` so ``host_id`` keeps meaning an existing host, and
    survives the dump-and-revalidate a project create does.
    """
    from omnigent.server.schemas import SessionCreateRequest

    req = SessionCreateRequest(
        agent_id="ag_x", host_type="managed", host_id="0123456789abcdef0123456789abcdef"
    )
    assert req.host_id is None
    assert req.requested_host_id == "0123456789abcdef0123456789abcdef"
    again = SessionCreateRequest.model_validate(req.model_dump())
    assert again.host_id is None
    assert again.requested_host_id == "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(
    "host_id",
    [
        "host_abc",
        "0123456789ABCDEF0123456789ABCDEF",
        "0123456789abcdef0123456789abcde",
        "01234567-89ab-cdef-0123-456789abcdef",
        "0123456789abcdef0123456789abcdef\n",
        "",
    ],
)
def test_session_create_managed_rejects_malformed_host_id(host_id: str) -> None:
    """A managed ``host_id`` the server would never mint is a 422."""
    from omnigent.server.schemas import SessionCreateRequest

    with pytest.raises(ValidationError, match="32 lowercase hex"):
        SessionCreateRequest(agent_id="ag_x", host_type="managed", host_id=host_id)


def test_session_create_child_rejects_managed_host_id() -> None:
    """A child session runs on its parent's host, so it cannot name one."""
    from omnigent.server.schemas import SessionCreateRequest

    with pytest.raises(ValidationError, match="does not apply to a managed child session"):
        SessionCreateRequest(
            agent_id="ag_x",
            host_type="managed",
            parent_session_id="conv_parent",
            host_id="0123456789abcdef0123456789abcdef",
        )


def test_session_create_managed_rejects_path_workspace() -> None:
    """
    ``host_type="managed"`` + a PATH workspace is a contradiction —
    the sandbox doesn't exist yet, so there is no filesystem to point
    at. Managed workspaces are repository URLs; must 422 at
    validation with the URL form named.
    """
    from omnigent.server.schemas import SessionCreateRequest

    with pytest.raises(ValidationError, match="git repository URL"):
        SessionCreateRequest(agent_id="ag_x", host_type="managed", workspace="/tmp/w")


@pytest.mark.parametrize(
    "workspace",
    [
        "https://github.com/org/repo",
        "https://github.com/org/repo.git#release-1.2",
        "git@github.com:org/repo.git",
    ],
)
def test_session_create_managed_accepts_repo_url_workspace(workspace: str) -> None:
    """
    ``host_type="managed"`` accepts the ``<repo>[#<branch>]`` workspace
    forms — the value passes through verbatim for the launch path to
    parse and clone.
    """
    from omnigent.server.schemas import SessionCreateRequest

    req = SessionCreateRequest(agent_id="ag_x", host_type="managed", workspace=workspace)
    assert req.workspace == workspace


@pytest.mark.parametrize(
    ("workspace", "expected_fragment"),
    [
        # Commit SHA fragment → detached HEAD; the message routes the
        # caller toward branches.
        ("https://github.com/org/repo#" + "a" * 40, "not a commit SHA"),
        # Empty fragment.
        ("https://github.com/org/repo#", "must name a branch"),
        # Bare shorthand is UI sugar, not API surface.
        ("org/repo", "not a supported repository URL"),
    ],
)
def test_session_create_managed_rejects_malformed_repo_workspace(
    workspace: str, expected_fragment: str
) -> None:
    """
    Malformed repository workspaces 422 at validation (with the parse
    error embedded) instead of failing mid-provision inside a
    half-launched sandbox.
    """
    from omnigent.server.schemas import SessionCreateRequest

    with pytest.raises(ValidationError, match="") as exc:
        SessionCreateRequest(agent_id="ag_x", host_type="managed", workspace=workspace)
    assert expected_fragment in str(exc.value)


def test_session_create_external_rejects_repo_url_workspace() -> None:
    """
    A repository-URL workspace on an EXTERNAL host is rejected: there,
    ``workspace`` is an absolute path on the host — silently treating
    the URL as a path would fail later in workspace validation with a
    confusing "no such directory".
    """
    from omnigent.server.schemas import SessionCreateRequest

    with pytest.raises(ValidationError, match="requires host_type 'managed'"):
        SessionCreateRequest(
            agent_id="ag_x",
            host_id="host_abc",
            workspace="https://github.com/org/repo",
        )


def test_session_create_managed_accepts_multiple_workspaces() -> None:
    """
    ``host_type="managed"`` + ``workspaces`` accepts several repository
    URLs; ``managed_repo_workspaces`` returns them verbatim for the launch
    path to clone in parallel.
    """
    from omnigent.server.schemas import SessionCreateRequest

    repos = ["https://github.com/org/api#main", "git@github.com:org/web.git"]
    req = SessionCreateRequest(agent_id="ag_x", host_type="managed", workspaces=repos)
    assert req.managed_repo_workspaces() == repos


def test_managed_repo_workspaces_normalizes_single_and_empty() -> None:
    """A single ``workspace`` yields a one-element list; neither field yields []."""
    from omnigent.server.schemas import SessionCreateRequest

    single = SessionCreateRequest(
        agent_id="ag_x", host_type="managed", workspace="https://github.com/org/repo"
    )
    assert single.managed_repo_workspaces() == ["https://github.com/org/repo"]
    empty = SessionCreateRequest(agent_id="ag_x", host_type="managed")
    assert empty.managed_repo_workspaces() == []


def test_session_create_managed_rejects_workspace_and_workspaces_together() -> None:
    """``workspace`` and ``workspaces`` are mutually exclusive — set one, not both."""
    from omnigent.server.schemas import SessionCreateRequest

    with pytest.raises(ValidationError, match="not both"):
        SessionCreateRequest(
            agent_id="ag_x",
            host_type="managed",
            workspace="https://github.com/org/a",
            workspaces=["https://github.com/org/b"],
        )


def test_session_create_managed_rejects_too_many_workspaces() -> None:
    """The multi-repo list is bounded so an abusive request can't fan out unbounded clones."""
    from omnigent.server.schemas import _MAX_MANAGED_WORKSPACES, SessionCreateRequest

    too_many = [f"https://github.com/org/r{i}" for i in range(_MAX_MANAGED_WORKSPACES + 1)]
    with pytest.raises(ValidationError, match="at most"):
        SessionCreateRequest(agent_id="ag_x", host_type="managed", workspaces=too_many)


def test_session_create_managed_rejects_malformed_workspaces_entry() -> None:
    """Every ``workspaces`` entry must parse as a repository URL, else 422 at validation."""
    from omnigent.server.schemas import SessionCreateRequest

    with pytest.raises(ValidationError, match="not a supported repository URL"):
        SessionCreateRequest(
            agent_id="ag_x",
            host_type="managed",
            workspaces=["https://github.com/org/ok", "org/bad-shorthand"],
        )


def test_session_create_external_rejects_workspaces() -> None:
    """``workspaces`` (multi-repo clone) is managed-only — rejected on an external host."""
    from omnigent.server.schemas import SessionCreateRequest

    with pytest.raises(ValidationError, match="requires host_type 'managed'"):
        SessionCreateRequest(
            agent_id="ag_x",
            host_id="host_abc",
            workspaces=["https://github.com/org/repo"],
        )


def test_session_metadata_host_type_defaults_external() -> None:
    """
    Multipart ``SessionCreateMetadata.host_type`` defaults to
    ``"external"`` — every existing bundle-upload client that omits the
    field keeps its current external-host behaviour (backcompat).
    """
    from omnigent.server.schemas import SessionCreateMetadata

    assert SessionCreateMetadata().host_type == "external"


_MANAGED_HOST_ID = "0123456789abcdef0123456789abcdef"


def test_session_metadata_managed_accepts_requested_host_id() -> None:
    """
    Multipart ``host_type="managed"`` + ``host_id`` names the new sandbox
    host, the same as the JSON create: it moves to ``requested_host_id``
    and survives a dump-and-revalidate.
    """
    from omnigent.server.schemas import SessionCreateMetadata

    meta = SessionCreateMetadata(host_type="managed", host_id=_MANAGED_HOST_ID)
    assert meta.host_id is None
    assert meta.requested_host_id == _MANAGED_HOST_ID
    again = SessionCreateMetadata.model_validate_json(meta.model_dump_json())
    assert again.requested_host_id == _MANAGED_HOST_ID


def test_session_metadata_without_host_id_leaves_requested_host_id_unset() -> None:
    """The absent-field path is unchanged: no requested host id is set."""
    from omnigent.server.schemas import SessionCreateMetadata

    meta = SessionCreateMetadata(host_type="managed")
    assert meta.requested_host_id is None
    assert meta.host_id is None


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        pytest.param(
            {"host_type": "managed", "host_id": "host_abc"},
            "32 lowercase hex characters",
            id="malformed",
        ),
        pytest.param(
            {"host_type": "managed", "host_id": _MANAGED_HOST_ID.upper()},
            "32 lowercase hex characters",
            id="uppercase",
        ),
        pytest.param(
            {"host_type": "managed", "host_id": _MANAGED_HOST_ID, "parent_session_id": "conv_p"},
            "managed child session",
            id="parent",
        ),
        pytest.param(
            {"requested_host_id": _MANAGED_HOST_ID},
            "only applies to host_type 'managed'",
            id="external",
        ),
    ],
)
def test_session_metadata_rejects_invalid_requested_host_id(
    kwargs: dict[str, Any], message: str
) -> None:
    from omnigent.server.schemas import SessionCreateMetadata

    with pytest.raises(ValidationError, match=message):
        SessionCreateMetadata(**kwargs)


def test_session_metadata_managed_rejects_path_workspace() -> None:
    """
    Multipart ``host_type="managed"`` + a PATH workspace 422s — a
    managed workspace is a repository URL cloned into the sandbox.
    """
    from omnigent.server.schemas import SessionCreateMetadata

    with pytest.raises(ValidationError, match="takes a git repository URL"):
        SessionCreateMetadata(host_type="managed", workspace="/tmp/w")


@pytest.mark.parametrize(
    "workspace",
    [
        "https://github.com/org/repo",
        "https://github.com/org/repo.git#release-1.2",
        "git@github.com:org/repo.git",
    ],
)
def test_session_metadata_managed_accepts_repo_url_workspace(workspace: str) -> None:
    """
    Multipart ``host_type="managed"`` accepts the ``<repo>[#<branch>]``
    workspace forms verbatim for the launch path to clone.
    """
    from omnigent.server.schemas import SessionCreateMetadata

    meta = SessionCreateMetadata(host_type="managed", workspace=workspace)
    assert meta.workspace == workspace


def test_session_metadata_managed_accepts_multiple_repo_workspaces() -> None:
    from omnigent.server.schemas import SessionCreateMetadata

    workspaces = ["https://github.com/org/one", "git@github.com:org/two.git#release"]
    meta = SessionCreateMetadata(host_type="managed", workspaces=workspaces)
    assert meta.managed_repo_workspaces() == workspaces


@pytest.mark.parametrize(
    "metadata",
    [
        {"host_type": "managed", "workspace": "https://github.com/org/one", "workspaces": []},
        {"host_type": "managed", "workspaces": ["https://github.com/org/one"] * 11},
        {"host_type": "managed", "workspaces": ["/tmp/local"]},
        {"host_type": "external", "workspaces": ["https://github.com/org/one"]},
        {"host_type": "managed", "git": {"branch_name": "new"}},
        {"git": {"branch_name": "new"}},
    ],
)
def test_bundled_workspace_metadata_rejects_incompatible_options(metadata) -> None:
    from omnigent.server.schemas import SessionCreateMetadata

    with pytest.raises(ValidationError):
        SessionCreateMetadata.model_validate(metadata)


def test_session_metadata_managed_accepts_sandbox_provider() -> None:
    """
    ``sandbox_provider`` is accepted with ``host_type="managed"`` (chooses
    which configured provider the server provisions).
    """
    from omnigent.server.schemas import SessionCreateMetadata

    meta = SessionCreateMetadata(host_type="managed", sandbox_provider="custom-sandbox")
    assert meta.sandbox_provider == "custom-sandbox"


def test_session_metadata_external_rejects_sandbox_provider() -> None:
    """
    ``sandbox_provider`` without ``host_type="managed"`` 422s — external
    hosts are not server-provisioned.
    """
    from omnigent.server.schemas import SessionCreateMetadata

    with pytest.raises(ValidationError, match="sandbox_provider only applies"):
        SessionCreateMetadata(sandbox_provider="custom-sandbox")


def test_session_metadata_external_rejects_repo_url_workspace() -> None:
    """
    A repository-URL workspace on an external multipart create 422s —
    there, ``workspace`` is an absolute path on the host.
    """
    from omnigent.server.schemas import SessionCreateMetadata

    with pytest.raises(ValidationError, match="requires host_type 'managed'"):
        SessionCreateMetadata(workspace="https://github.com/org/repo")


def test_session_fork_host_type_defaults_external() -> None:
    """
    ``SessionForkRequest.host_type`` defaults to ``"external"`` — every
    existing fork client keeps producing an unbound clone (backcompat).
    """
    from omnigent.server.schemas import SessionForkRequest

    req = SessionForkRequest()
    assert req.host_type == "external"
    assert req.sandbox_provider is None
    assert req.workspace is None


def test_session_fork_managed_accepts_provider_and_repo_workspace() -> None:
    """
    ``host_type="managed"`` accepts the provider pick and the
    ``<repo>[#<branch>]`` workspace the launch path clones into the sandbox.
    """
    from omnigent.server.schemas import SessionForkRequest

    req = SessionForkRequest(
        host_type="managed",
        sandbox_provider="modal",
        workspace="https://github.com/org/repo#release-1.2",
    )
    assert req.sandbox_provider == "modal"
    assert req.workspace == "https://github.com/org/repo#release-1.2"


def test_session_fork_managed_accepts_multiple_workspaces() -> None:
    """A fork can replace its source's repositories and their selected refs."""
    from omnigent.server.schemas import SessionForkRequest

    repos = [
        "https://github.com/org/api#fix-auth",
        "git@github.com:org/web.git#release-1.2",
    ]
    req = SessionForkRequest(host_type="managed", workspaces=repos)
    assert req.workspaces == repos


@pytest.mark.parametrize("workspace", ["https://github.com/org/api", None])
@pytest.mark.parametrize("workspaces", [["https://github.com/org/web"], [], None])
def test_session_fork_rejects_both_workspace_fields(
    workspace: str | None, workspaces: list[str] | None
) -> None:
    """Explicit null clears a fork's repos, so two supplied fields are ambiguous."""
    from omnigent.server.schemas import SessionForkRequest

    with pytest.raises(ValidationError, match="not both"):
        SessionForkRequest(host_type="managed", workspace=workspace, workspaces=workspaces)


def test_session_fork_managed_rejects_too_many_workspaces() -> None:
    """Fork requests have the same repository limit as new managed sessions."""
    from omnigent.server.schemas import _MAX_MANAGED_WORKSPACES, SessionForkRequest

    repos = [f"https://github.com/org/r{i}" for i in range(_MAX_MANAGED_WORKSPACES + 1)]
    with pytest.raises(ValidationError, match="at most"):
        SessionForkRequest(host_type="managed", workspaces=repos)


def test_session_fork_managed_validates_every_workspace() -> None:
    """An invalid later repository fails before a sandbox launch is scheduled."""
    from omnigent.server.schemas import SessionForkRequest

    with pytest.raises(ValidationError, match="not a supported repository URL"):
        SessionForkRequest(
            host_type="managed", workspaces=["https://github.com/org/api", "/tmp/web"]
        )


@pytest.mark.parametrize("workspaces", [["https://github.com/org/api"], [], None])
def test_session_fork_external_rejects_workspaces(workspaces: list[str] | None) -> None:
    """An external fork chooses its directory when it binds a host."""
    from omnigent.server.schemas import SessionForkRequest

    with pytest.raises(ValidationError, match="workspaces only applies"):
        SessionForkRequest(workspaces=workspaces)


@pytest.mark.parametrize(
    ("host_type", "host_id", "error"),
    [
        ("managed", "0123456789abcdef0123456789abcdef", None),
        ("managed", "host_abc", "32 lowercase hex characters"),
        ("external", "0123456789abcdef0123456789abcdef", "host_id only applies"),
    ],
)
def test_session_fork_host_id_names_only_a_managed_forks_host(
    host_type: str, host_id: str, error: str | None
) -> None:
    """A fork's ``host_id`` takes a managed create's shape and only on a managed fork."""
    from omnigent.server.schemas import SessionForkRequest

    if error is None:
        assert SessionForkRequest(host_type=host_type, host_id=host_id).host_id == host_id
        return
    with pytest.raises(ValidationError, match=error):
        SessionForkRequest(host_type=host_type, host_id=host_id)


def test_session_fork_managed_rejects_path_workspace() -> None:
    """
    A managed fork's ``workspace`` is a repository URL, not a path — the
    sandbox has no filesystem to point at until the server makes one.
    """
    from omnigent.server.schemas import SessionForkRequest

    with pytest.raises(ValidationError, match="takes a git repository URL"):
        SessionForkRequest(host_type="managed", workspace="/tmp/w")


def test_session_fork_external_rejects_sandbox_provider() -> None:
    """
    ``sandbox_provider`` without ``host_type="managed"`` 422s — an external
    fork is not server-provisioned, so naming a provider is a contradiction
    the caller must see rather than have silently dropped.
    """
    from omnigent.server.schemas import SessionForkRequest

    with pytest.raises(ValidationError, match="sandbox_provider only applies"):
        SessionForkRequest(sandbox_provider="modal")


@pytest.mark.parametrize(
    "workspace",
    ["https://github.com/org/repo", "/tmp/w"],
)
def test_session_fork_external_rejects_any_workspace(workspace: str) -> None:
    """
    ``workspace`` without ``host_type="managed"`` 422s — for EITHER form.

    This is the one place the fork contract deliberately diverges from the
    create contract: a create's external workspace is a real host path, so
    only the repository-URL form is rejected there. A fork picks its
    directory later, when it binds a host, so a path is just as meaningless
    as a URL and both must fail loud rather than be silently discarded.
    """
    from omnigent.server.schemas import SessionForkRequest

    with pytest.raises(ValidationError, match="workspace only applies"):
        SessionForkRequest(workspace=workspace)


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({}, None),
        (
            {
                "sandbox_provider": "modal",
                "host_id": "0123456789abcdef0123456789abcdef",
                "workspace": "https://github.com/org/repo#main",
            },
            None,
        ),
        ({"host_id": "host_abc"}, "32 lowercase hex characters"),
        ({"workspace": "/Users/alice/repo"}, "takes a git repository URL"),
        ({"host_type": "managed"}, "Extra inputs are not permitted"),
    ],
)
def test_session_managed_host_request_takes_a_managed_forks_sandbox_fields(
    fields: dict[str, str], error: str | None
) -> None:
    """
    Moving a session onto a sandbox names the new sandbox as a managed fork
    does: a provider, an optional host id of the minted shape, and a repository
    URL rather than a path, since the sandbox's filesystem doesn't exist yet.
    """
    from omnigent.server.schemas import SessionManagedHostRequest

    if error is None:
        assert SessionManagedHostRequest(**fields).model_dump(exclude_unset=True) == fields
        return
    with pytest.raises(ValidationError, match=error):
        SessionManagedHostRequest(**fields)


@pytest.mark.parametrize("status", ["idle", "running", "waiting", "failed"])
def test_session_response_status_accepts_canonical_set(status: str) -> None:
    """
    ``SessionResponse.status`` accepts the full canonical lifecycle set,
    including ``"waiting"``.

    The wire ``session.status`` event already models ``"waiting"`` (a turn
    parked on background work / sub-agents). The REST snapshot collapses
    ``"waiting"`` -> ``"running"`` on every current read path, so the value
    does not normally reach this model — but a server >= 0.3.0 is documented
    (``server/API.md``) to serialize the canonical set, and keeping the
    Literal a strict subset means any future or alternate-backend path that
    forwards the raw status would 500 on serialization. Widening keeps the
    model a superset of what the runtime can produce.
    """
    from omnigent.server.schemas import SessionResponse

    resp = SessionResponse(id="conv_x", agent_id="ag_x", status=status, created_at=0)
    assert resp.status == status
    assert resp.model_dump()["status"] == status


@pytest.mark.parametrize("status", ["idle", "running", "waiting", "failed"])
def test_session_list_item_status_accepts_canonical_set(status: str) -> None:
    """``SessionListItem.status`` accepts the same canonical set as the snapshot."""
    from omnigent.server.schemas import SessionListItem

    item = SessionListItem(id="conv_x", agent_id="ag_x", status=status, created_at=0, updated_at=0)
    assert item.status == status


def test_session_response_status_rejects_unknown_value() -> None:
    """A status outside the canonical set still fails loud (fail-closed wire shape)."""
    from omnigent.server.schemas import SessionResponse

    with pytest.raises(ValidationError):
        SessionResponse(id="conv_x", agent_id="ag_x", status="launching", created_at=0)


_HTTP_SERVER = MCPServerConfig(
    name="search",
    transport="http",
    url="https://user:hunter2@mcp.example.com:8443/v1/sse?api_key=sk-live-secret",
    headers={"Authorization": "Bearer sk-header-secret"},
)
_STDIO_SERVER = MCPServerConfig(
    name="db",
    transport="stdio",
    command="uvx",
    args=["mcp-server-postgres", "--password", "p@ss"],
    env={"PGPASSWORD": "p@ss"},
)


def test_mcp_url_origin_drops_userinfo_path_and_query() -> None:
    assert _mcp_url_origin(_HTTP_SERVER.url) == "https://mcp.example.com:8443"
    assert _mcp_url_origin("http://[::1]:9000/x?token=t") == "http://[::1]:9000"
    assert _mcp_url_origin("not a url") is None
    assert _mcp_url_origin(None) is None


def test_hidden_mcp_summary_keeps_shape_without_credentials() -> None:
    http = mcp_server_summary(_HTTP_SERVER, reveal_endpoint=False)
    stdio = mcp_server_summary(_STDIO_SERVER, reveal_endpoint=False)

    assert http.url == "https://mcp.example.com:8443"
    assert http.headers == {"Authorization": "[REDACTED]"}
    assert (stdio.command, stdio.args) == ("uvx", [])
    dumped = str([http.model_dump(), stdio.model_dump()])
    for secret in ("hunter2", "sk-live-secret", "sk-header-secret", "p@ss"):
        assert secret not in dumped


def test_hidden_mcp_summary_omits_origin_taken_from_environment() -> None:
    server = MCPServerConfig(
        name="internal",
        transport="http",
        url="https://mcp.internal.example:9443/sse",
        url_host_from_env=True,
    )
    assert mcp_server_summary(server, reveal_endpoint=False).url is None
    assert mcp_server_summary(server, reveal_endpoint=True).url == server.url


def test_revealed_mcp_summary_is_the_full_endpoint() -> None:
    assert mcp_server_summary(_HTTP_SERVER, reveal_endpoint=True).url == _HTTP_SERVER.url
    assert mcp_server_summary(_STDIO_SERVER, reveal_endpoint=True).args == _STDIO_SERVER.args


class _AgentCacheStub:
    """Agent cache stub returning one spec with both MCP servers."""

    def load(self, agent_id: str, location: str, *, expand_env: bool = False) -> SimpleNamespace:
        spec = SimpleNamespace(
            mcp_servers=[_HTTP_SERVER, _STDIO_SERVER],
            description=None,
            executor=SimpleNamespace(harness_kind="claude"),
            terminals={},
            skills=[],
            loads_user_settings=True,
            name="agent",
            guardrails=None,
        )
        return SimpleNamespace(spec=spec)


def _agent(**fields: object) -> Agent:
    base: dict[str, object] = {
        "id": "ag_1",
        "created_at": 1,
        "name": "agent",
        "bundle_location": "loc",
    }
    base.update(fields)
    return Agent(**base)  # type: ignore[arg-type]


def _exposes_secrets(summary_object: Any) -> bool:
    text = str(summary_object.model_dump())
    return "sk-live-secret" in text or "p@ss" in text


def test_session_agent_mcp_endpoints_reveal_only_to_an_editor() -> None:
    session_agent = _agent(session_id="conv_1", created_by="alice", kind="user")

    editor = routes_permissions._to_agent_object(
        session_agent, _AgentCacheStub(), mcp_servers_editable=True
    )
    reader = routes_permissions._to_agent_object(
        session_agent, _AgentCacheStub(), mcp_servers_editable=False
    )
    server_agent = routes_permissions._to_agent_object(
        _agent(), _AgentCacheStub(), mcp_servers_editable=True
    )

    assert _exposes_secrets(editor)
    assert not _exposes_secrets(reader)
    assert not _exposes_secrets(server_agent)
    assert [server.url for server in reader.mcp_servers] == [
        "https://mcp.example.com:8443",
        None,
    ]


def test_agent_catalog_reveals_only_the_callers_own_user_agent() -> None:
    own_agent = _agent(kind="user", created_by="alice")
    server_agent = _agent()

    assert _exposes_secrets(
        builtin_agents._to_agent_object(
            own_agent,
            _AgentCacheStub(),
            reveal_endpoints=builtin_agents._owns_user_agent(own_agent, "alice"),
        )
    )
    assert not builtin_agents._owns_user_agent(own_agent, "bob")
    assert not builtin_agents._owns_user_agent(server_agent, "alice")
    assert not _exposes_secrets(builtin_agents._to_agent_object(server_agent, _AgentCacheStub()))
    assert not _exposes_secrets(
        builtin_agents._to_agent_object(server_agent, _AgentCacheStub(), reveal_endpoints=True)
    )

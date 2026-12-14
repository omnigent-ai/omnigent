"""Coverage for the SSE stream-event single source of truth.

Two flavors live here:

1. **Direct unit tests on the union (Part 1)** — fast, pure-Python
   invariants over :data:`omnigent.server.schemas.ServerStreamEvent`.
   They guard the structural shape of the SoT (uniqueness of wire
   types, predicate correctness, every emit-site wire name is in the
   union).

2. **OpenAPI surface (Part 2)** — loads ``openapi.json`` (generated
   by ``scripts/dump_openapi.py``) and verifies the two SSE routes
   surface ``text/event-stream`` content with a schema reference to
   ``ServerStreamEvent``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from omnigent.server.schemas import (
    OutputItemDoneEvent,
    OutputTextDeltaEvent,
    PolicyDeniedEvent,
    ServerStreamEvent,
    SessionChildSessionUpdatedEvent,
    SessionCreatedEvent,
    SessionModelOptionsEvent,
    SessionStatusEvent,
    SessionUsageEvent,
    StreamEventModelDump,
    TurnCompletedEvent,
    is_canonical_stream_event_dump,
    is_known_event,
)

# Module-level adapter — TypeAdapter caches the validator so each
# union ``validate_python`` call has no per-call setup cost.
_ADAPTER: TypeAdapter[ServerStreamEvent] = TypeAdapter(ServerStreamEvent)


# ── Part 1: Direct union unit tests ──────────────────────────────


def test_every_event_class_has_unique_wire_type() -> None:
    """Every event class in the union maps to a distinct wire type."""
    # Pull every variant's ``type`` Literal out of the union.
    # ``ServerStreamEvent`` is ``Annotated[Union[...], Field(...)]``;
    # ``__args__[0]`` is the Union, ``__args__`` of which is the
    # tuple of variant types.
    union = ServerStreamEvent.__args__[0]  # type: ignore[attr-defined]
    types = [
        cls.model_fields["type"].annotation.__args__[0]  # type: ignore[union-attr]
        for cls in union.__args__
    ]
    duplicates = [t for t in types if types.count(t) > 1]
    # A duplicate wire type would mean Pydantic can't dispatch
    # by ``type`` to a single concrete class — the discriminator
    # would refuse the union at class build time, so this test
    # is also a sanity check that Pydantic's construction
    # succeeded.
    assert len(types) == len(set(types)), (
        f"Duplicate wire types in ServerStreamEvent union: {duplicates}. "
        f"Two variants pinning the same Literal would prevent the "
        f"discriminator from dispatching."
    )


def test_is_known_event_accepts_every_union_variant() -> None:
    """is_known_event returns True for every wire type in the union."""
    union = ServerStreamEvent.__args__[0]  # type: ignore[attr-defined]
    for cls in union.__args__:
        wire = cls.model_fields["type"].annotation.__args__[0]  # type: ignore[union-attr]
        # If this fails, ``_KNOWN_EVENT_TYPES`` is out of sync with
        # the union body — ``is_known_event`` would false-positive
        # on legitimate events.
        assert is_known_event(wire), (
            f"is_known_event rejected a defined variant: {wire!r} "
            f"(class {cls.__name__}). _KNOWN_EVENT_TYPES drifted from "
            f"the union."
        )


def test_is_known_event_rejects_unknown_strings() -> None:
    """is_known_event returns False for arbitrary strings."""
    # A True return on arbitrary input would silently accept a
    # truly-drifted emission as a known event.
    assert not is_known_event("not.a.real.event")
    # ``response.output_text`` is close-but-wrong: real wire name
    # is ``response.output_text.delta``. Catches accidental prefix
    # matching.
    assert not is_known_event("response.output_text")
    # Empty string — guards against the antipattern of treating
    # ``""`` as a sentinel for "no type" (project rule 19).
    assert not is_known_event("")


def test_emit_sites_referenced_by_grep_are_all_in_the_union() -> None:
    """
    Every wire-name string literal AP/runtime emits via
    ``session_stream.publish`` is in the union.

    This is a coverage audit: we walk a fixed list of source files
    and verify every ``"type": "<...>"`` literal is a known wire
    name. If a future emit site introduces a new literal without
    registering its event class, this test catches the addition
    statically (no workflow needed).

    Production breakage that causes this test to fail: someone
    publishes ``{"type": "response.something_new", ...}`` without
    adding ``SomethingNewEvent`` to the union.
    """
    import re

    # Scope: every file that publishes onto the SSE stream. Each
    # routes its events through the SSE serializer in
    # routes/sessions.py.
    repo_root = Path(__file__).resolve().parent.parent.parent
    paths = [
        repo_root / "omnigent/runtime/workflow.py",
        repo_root / "omnigent/runtime/compaction.py",
        repo_root / "omnigent/runtime/policies/approval.py",
        repo_root / "omnigent/runtime/llm_retry.py",
        repo_root / "omnigent/runtime/tool_retry.py",
        repo_root / "omnigent/server/routes/sessions.py",
    ]
    pattern = re.compile(r'"type":\s*"(response\.[^"]+|session\.[^"]+)"')
    found: set[str] = set()
    for p in paths:
        if not p.exists():
            continue
        for match in pattern.finditer(p.read_text()):
            found.add(match.group(1))

    unknown = {wire for wire in found if not is_known_event(wire)}
    assert not unknown, (
        f"Wire-name string literals emitted by the runtime/server "
        f"that are NOT registered in ServerStreamEvent: "
        f"{sorted(unknown)}. Either add a typed event subclass to "
        f"omnigent.server.schemas and include it in the "
        f"union, or remove the offending emit site."
    )


# ── Part 2: OpenAPI surface ────────────────────────────────────────


def test_openapi_json_surfaces_sse_routes_with_typed_schema() -> None:
    """openapi.json declares text/event-stream + ServerStreamEvent on SSE routes.

    The spec is generated by ``scripts/dump_openapi.py``; a missing
    file means a developer changed routes/schemas without
    regenerating. We don't run the script in this test (CI would
    re-run it via ``--check``); we only verify the on-disk file
    matches the contract.

    What breaks if this fails: SDK codegen / interactive docs would
    no longer see the SSE event union, regressing the wire contract
    visibility.
    """
    repo_root = Path(__file__).resolve().parent.parent.parent
    openapi_path = repo_root / "openapi.json"
    if not openapi_path.exists():
        pytest.skip(
            "openapi.json not generated yet — run "
            "`scripts/dump_openapi.py` before running this test.",
        )
    spec = json.loads(openapi_path.read_text())
    # OpenAPI 3.2 — ``scripts/dump_openapi.py`` post-processes the
    # FastAPI-emitted 3.1 doc to bump the version + inject the SSE
    # ``itemSchema`` shape. If the version regressed, the SSE
    # ``itemSchema`` keyword wouldn't be valid OAS for the parser.
    assert spec["openapi"].startswith("3.2"), (
        f"openapi.json version is {spec['openapi']!r}; expected 3.2.x. "
        f"The dump script must bump the version when post-processing."
    )

    # The session-keyed SSE route is the canonical surface we
    # maintain typed OpenAPI for. The legacy ``POST /v1/responses``
    # streaming endpoint is intentionally NOT in this list — we are
    # not maintaining accurate OpenAPI docs for the
    # ``/v1/responses`` family since it's being deprecated by the
    # ``/v1/sessions`` migration. See ``scripts/dump_openapi.py``'s
    # ``_SSE_ROUTES`` list (the source of truth driving generation).
    sse_paths = ["/v1/sessions/{session_id}/stream"]
    methods = {"/v1/sessions/{session_id}/stream": "get"}
    for path in sse_paths:
        op = spec["paths"][path][methods[path]]
        content = op["responses"]["200"]["content"]
        assert "text/event-stream" in content, (
            f"{methods[path].upper()} {path}: response 200 is missing "
            f"text/event-stream content. The route's "
            f"``responses=`` decorator argument may have regressed."
        )
        # OpenAPI 3.2's per-event keyword for sequential media
        # types is ``itemSchema``. The dump script rewrites the
        # FastAPI-emitted 3.1 ``schema`` field to ``itemSchema``
        # for SSE responses.
        sse_entry = content["text/event-stream"]
        assert "itemSchema" in sse_entry, (
            f"{methods[path].upper()} {path}: text/event-stream "
            f"missing itemSchema (OAS 3.2 sequential-stream keyword). "
            f"dump_openapi.py post-processing regressed."
        )
        ref = sse_entry["itemSchema"].get("$ref", "")
        assert ref.endswith("/ServerStreamEvent"), (
            f"{methods[path].upper()} {path}: itemSchema does not "
            f"reference ServerStreamEvent (got {ref!r}). The SSE "
            f"event union is the source of truth — schema must "
            f"point at it."
        )

    # The components block must contain a ServerStreamEvent schema
    # that's a oneOf over every variant. Without this, the $ref
    # above would be dangling.
    schemas = spec["components"]["schemas"]
    assert "ServerStreamEvent" in schemas, (
        "components.schemas.ServerStreamEvent is missing. "
        "dump_openapi.py must materialize the discriminated union "
        "as a top-level schema for the $ref to resolve."
    )


# ── Part 4: New event variants from the session-rearchitecture port ──
#
# Direct construction tests (using the real Pydantic types — no
# MagicMock per project rule) for the two events added to support
# the session-rearchitecture spec §3 / §7 flows: ``session.status``
# gains a new ``waiting`` literal, and the new ``session.created``
# event is published onto a parent's stream when a sub-agent spawns.


def test_session_status_event_accepts_waiting_literal() -> None:
    """``session.status`` rejects unknown values but accepts ``waiting``.

    The ``waiting`` literal is the spec-mandated session-status
    value emitted by the runtime when the parent agent loop parks
    on the async-work drain. If a refactor accidentally drops the
    literal, every emitter would silently raise ValidationError at
    runtime — this test catches the drop at static-import time.
    """
    event = SessionStatusEvent(
        type="session.status",
        conversation_id="conv_abc",
        status="waiting",
    )
    # Verify the value round-trips intact through model_dump (the
    # exact path session_loop / workflow use to publish).
    dumped = event.model_dump()
    assert dumped["status"] == "waiting"
    assert dumped["conversation_id"] == "conv_abc"
    assert dumped["type"] == "session.status"

    # All four allowed literals must validate cleanly.
    for status in ("idle", "running", "waiting", "failed"):
        SessionStatusEvent(
            type="session.status",
            conversation_id="conv_abc",
            status=status,  # type: ignore[arg-type]
        )

    # An out-of-set value must raise ValidationError — fail loud
    # rather than silently shipping a non-conforming wire shape
    # (project rule 15).
    with pytest.raises(ValidationError):
        SessionStatusEvent(
            type="session.status",
            conversation_id="conv_abc",
            status="parked",  # type: ignore[arg-type]
        )


def test_session_status_waiting_round_trips_through_union() -> None:
    """A waiting status dict round-trips through the ServerStreamEvent adapter."""
    raw = {
        "type": "session.status",
        "conversation_id": "conv_xyz",
        "status": "waiting",
    }
    parsed = _ADAPTER.validate_python(raw)
    # Discriminator routes the dict to SessionStatusEvent (not some
    # other variant); status is preserved.
    assert isinstance(parsed, SessionStatusEvent)
    assert parsed.status == "waiting"


def test_session_model_options_event_round_trips_through_union() -> None:
    """``session.model_options`` routes via the discriminator."""
    event = SessionModelOptionsEvent(
        type="session.model_options",
        conversation_id="conv_abc",
    )
    dumped = event.model_dump()
    assert dumped == {
        "type": "session.model_options",
        "conversation_id": "conv_abc",
        "sequence_number": None,
    }
    parsed = _ADAPTER.validate_python(dumped)
    # Discriminator must route to the model-options nudge, otherwise
    # clients would never be told to refetch the cache-warmed snapshot.
    assert isinstance(parsed, SessionModelOptionsEvent)
    assert parsed.conversation_id == "conv_abc"


def test_session_created_event_basic_fields() -> None:
    """``session.created`` carries parent + child + agent ids on the wire."""
    event = SessionCreatedEvent(
        type="session.created",
        conversation_id="conv_parent",
        child_session_id="conv_child",
        agent_id="agent_xyz",
        parent_session_id="conv_parent",
    )
    dumped = event.model_dump()
    # Exact wire fields the spec §3 calls out — assert each one
    # so a typo in any field name regresses the test.
    assert dumped["type"] == "session.created"
    assert dumped["conversation_id"] == "conv_parent"
    assert dumped["child_session_id"] == "conv_child"
    assert dumped["agent_id"] == "agent_xyz"
    assert dumped["parent_session_id"] == "conv_parent"


def test_session_created_event_round_trips_through_union() -> None:
    """A session.created dict is dispatched to SessionCreatedEvent."""
    raw = {
        "type": "session.created",
        "conversation_id": "conv_parent",
        "child_session_id": "conv_child",
        "agent_id": "agent_xyz",
        "parent_session_id": "conv_parent",
    }
    parsed = _ADAPTER.validate_python(raw)
    assert isinstance(parsed, SessionCreatedEvent)
    # Verify the discriminator did NOT misroute to e.g.
    # SessionInputConsumedEvent (both have a ``data``/dict field
    # at the top level) — concrete-class assertion proves dispatch.
    assert parsed.child_session_id == "conv_child"


def test_session_created_event_optional_agent_id() -> None:
    """``agent_id`` defaults to None for back-compat with legacy spawn paths.

    The spec recommends populating ``agent_id`` always, but the
    field is optional on the wire so older runners that haven't
    been updated do not fail validation against the typed union.
    Production code in
    :func:`omnigent.tools.builtins.spawn._publish_session_created_on_parent`
    raises ``ValueError`` when ``agent_id`` is empty — that's the
    fail-loud check at the emit site, not on the schema.
    """
    event = SessionCreatedEvent(
        type="session.created",
        conversation_id="conv_parent",
        child_session_id="conv_child",
    )
    assert event.agent_id is None
    assert event.parent_session_id is None


def test_session_created_event_is_known() -> None:
    """``session.created`` is registered in the union's known-set."""
    # The wire-name audit (test_emit_sites_referenced_by_grep_are_
    # all_in_the_union) relies on ``is_known_event`` — a missed
    # registration would let the new event slip past the gate.
    assert is_known_event("session.created")


def test_policy_denied_event_round_trips_through_union() -> None:
    """``response.policy_denied`` routes via the discriminator.

    ``_publish_policy_denied`` publishes this on a native tool-call DENY so
    observers (web UI, capability bench) see the decision. If the variant were
    missing from the union, the SSE serializer's boundary validation would
    reject the emit and kill the stream. The wire name must be
    ``response.policy_denied`` (not ``policy_denied``): the web-UI wire decoder
    matches the raw ``event:`` name literally.
    """
    event = PolicyDeniedEvent(
        type="response.policy_denied",
        conversation_id="conv_abc",
        reason="Blocked by policy.",
        phase="tool_call",
    )
    dumped = event.model_dump()
    parsed = _ADAPTER.validate_python(dumped)
    assert isinstance(parsed, PolicyDeniedEvent)
    assert parsed.conversation_id == "conv_abc"
    assert parsed.phase == "tool_call"
    assert parsed.reason == "Blocked by policy."
    assert is_known_event("response.policy_denied")


def test_publish_policy_denied_helper_emits_typed_event() -> None:
    """``sessions._publish_policy_denied`` publishes a typed, union-valid event.

    Captures the published payload via the live publish hook (the same pattern
    as the status helper test) and asserts the wire name / fields, plus that
    the dict round-trips the union adapter — the wire-validation gate.
    """
    from omnigent.runtime import session_stream as cs
    from omnigent.server.routes.sessions import _publish_policy_denied

    captured: list[tuple[str, dict[str, Any]]] = []
    real_publish = cs.publish

    def capturing_publish(conversation_id: str, event: dict[str, Any]) -> None:
        captured.append((conversation_id, event))

    cs.publish = capturing_publish  # type: ignore[assignment]
    try:
        _publish_policy_denied("conv_abc", "Blocked by policy.", "tool_call")
    finally:
        cs.publish = real_publish  # type: ignore[assignment]

    assert len(captured) == 1
    conv, event = captured[0]
    assert conv == "conv_abc"
    assert event["type"] == "response.policy_denied"
    assert event["conversation_id"] == "conv_abc"
    assert event["phase"] == "tool_call"
    assert event["reason"] == "Blocked by policy."
    parsed = _ADAPTER.validate_python(event)
    assert isinstance(parsed, PolicyDeniedEvent)


def test_policy_denied_format_sse_uses_response_prefixed_wire_name() -> None:
    """``_format_sse`` emits ``event: response.policy_denied``.

    Locks the exact ``event:`` line the web-UI wire decoder and the bench's
    native driver key on — a rename to ``policy_denied`` would silently break
    both (the web UI drops the frame, the driver's key misses).
    """
    from omnigent.server.routes.sessions import _format_sse

    sse = _format_sse("response.policy_denied", {"type": "response.policy_denied"})
    assert sse.startswith("event: response.policy_denied\ndata: {")


@pytest.mark.asyncio
async def test_stream_overflow_closes_without_done_for_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Subscriber overflow ends as a reconnectable drop, not a clean close."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes.sessions import _stream_live_events

    async def overflowing_subscribe(*_args: Any, **_kwargs: Any):
        yield {"type": "session.heartbeat"}
        raise session_stream.SubscriberOverflowError("conv_slow overflowed")

    class ConnectedRequest:
        """Request stub that keeps the stream connected through its first event."""

        async def is_disconnected(self) -> bool:
            """Return ``False`` so overflow, not disconnect, ends the stream."""
            return False

    monkeypatch.setattr(session_stream, "subscribe", overflowing_subscribe)
    request: Any = ConnectedRequest()
    frames = [frame async for frame in _stream_live_events(request, "conv_slow")]

    assert len(frames) == 1
    assert frames[0].startswith("event: session.heartbeat\n")
    assert all("[DONE]" not in frame for frame in frames)


def test_publish_session_status_helper_uses_waiting_literal() -> None:
    """``workflow._publish_session_status`` publishes a typed waiting event.

    Verifies the runtime helper added for the session-rearchitecture
    port constructs a real :class:`SessionStatusEvent` (not a raw
    dict) so any future change to the wire shape is enforced by the
    Pydantic model. We capture published payloads via the live
    publish hook on the session_stream module.
    """
    from omnigent.runtime import session_stream as cs
    from omnigent.server.routes.sessions import _publish_status as _publish_session_status

    captured: list[tuple[str, dict[str, Any]]] = []
    real_publish = cs.publish

    def capturing_publish(conversation_id: str, event: dict[str, Any]) -> None:
        captured.append((conversation_id, event))

    cs.publish = capturing_publish  # type: ignore[assignment]
    try:
        _publish_session_status("conv_abc", "waiting")
        _publish_session_status("conv_abc", "running")
    finally:
        cs.publish = real_publish  # type: ignore[assignment]

    assert len(captured) == 2
    waiting_conv, waiting_event = captured[0]
    running_conv, running_event = captured[1]
    assert waiting_conv == "conv_abc"
    assert waiting_event["type"] == "session.status"
    assert waiting_event["status"] == "waiting"
    assert waiting_event["conversation_id"] == "conv_abc"
    assert running_conv == "conv_abc"
    assert running_event["status"] == "running"
    # Each event must round-trip the union adapter — proves the
    # helper produces dicts that the wire-validation gate accepts.
    parsed_w = _ADAPTER.validate_python(waiting_event)
    parsed_r = _ADAPTER.validate_python(running_event)
    assert isinstance(parsed_w, SessionStatusEvent)
    assert isinstance(parsed_r, SessionStatusEvent)


def test_publish_session_status_rejects_unknown_status() -> None:
    """The helper fails loud on out-of-set status values (rule 15)."""
    from omnigent.server.routes.sessions import _publish_status as _publish_session_status

    with pytest.raises(ValidationError):
        _publish_session_status("conv_abc", "bogus")


def test_session_created_event_payload_shape() -> None:
    """``SessionCreatedEvent`` validates the payload shape the runner publishes.

    The DBOS-removal cutover folded the standalone
    ``_publish_session_created_on_parent`` helper from
    ``spawn.py`` into the runner's sub-agent dispatch (see
    ``omnigent/runner/tool_dispatch.py::_execute_subagent_tool``).
    The wire-level invariants the helper used to encode are still
    enforced by the model itself — that the event identifies a
    parent-side ``conversation_id``, a ``child_session_id``, the
    ``agent_id``, and the discriminator. Pin them here against the
    typed model so a future renamed/dropped field can't drift past
    the SSE union silently.
    """
    payload = {
        "type": "session.created",
        "conversation_id": "conv_parent",
        "child_session_id": "conv_child",
        "agent_id": "agent_xyz",
        "parent_session_id": "conv_parent",
    }
    parsed = _ADAPTER.validate_python(payload)
    assert isinstance(parsed, SessionCreatedEvent)
    assert parsed.conversation_id == "conv_parent"
    assert parsed.child_session_id == "conv_child"
    assert parsed.agent_id == "agent_xyz"


# ── Part 5: live-tail serializer fast path ─────────────────────────
#
# The session live-tail SSE loop serializes each published event with
# ``canonical_stream_event_payload``: a variant's default-option
# ``model_dump()`` output is emitted verbatim (it is a fixed point of
# the validate-and-redump round trip), everything else is validated
# against the union as before. These tests pin the wire equivalence —
# byte-identical SSE frames — between the fast path and the round
# trip it replaces, on representative payloads for every event family
# the stream relays: text deltas, completed conversation items,
# session status/usage, child-session (pull-request) updates, and
# turn lifecycle.


def _old_path_payload(event: dict[str, Any]) -> dict[str, Any]:
    """Serialize *event* the way the live-tail loop did before the fast path."""
    return _ADAPTER.validate_python(event).model_dump()


def _new_path_payload(event: dict[str, Any]) -> dict[str, Any]:
    """Serialize *event* the way the live-tail loop does now."""
    from omnigent.server.routes._sessions.common import canonical_stream_event_payload

    return canonical_stream_event_payload(event, event["type"])  # type: ignore[index]


def _representative_stream_events() -> list[tuple[str, dict[str, Any]]]:
    """Build one representative published payload per streamed event family."""
    text_delta = OutputTextDeltaEvent(
        type="response.output_text.delta",
        delta="Hello, world",
        message_id="msg_abc",
        index=3,
        final=True,
    ).model_dump()
    reasoning_delta = OutputTextDeltaEvent(
        type="response.output_text.delta",
        delta="…",
    ).model_dump()
    item_done = OutputItemDoneEvent(
        type="response.output_item.done",
        item={
            "id": "msg_abc",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Hello, world"}],
        },
    ).model_dump()
    status = SessionStatusEvent(
        type="session.status",
        conversation_id="conv_abc",
        status="failed",
        error={"code": "setup_failed", "message": "no runner"},
    ).model_dump()
    usage = SessionUsageEvent(
        type="session.usage",
        conversation_id="conv_abc",
        context_tokens=12000,
        context_window=200000,
        total_cost_usd=0.42,
        usage_by_model={"claude-sonnet-4-6": {"input_tokens": 12000, "output_tokens": 3400}},
    ).model_dump()
    child_updated = SessionChildSessionUpdatedEvent(
        type="session.child_session.updated",
        conversation_id="conv_parent",
        child_session_id="conv_child",
        child={"id": "conv_child", "status": "running", "pull_requests": []},
    ).model_dump()
    turn_done = TurnCompletedEvent(type="turn.completed", session_id="conv_abc").model_dump()
    return [
        ("text delta (native streaming)", text_delta),
        ("text delta (response-scoped)", reasoning_delta),
        ("conversation item done", item_done),
        ("session status with error", status),
        ("session usage with per-model breakdown", usage),
        ("child session updated (pull requests)", child_updated),
        ("turn completed", turn_done),
    ]


@pytest.mark.parametrize(
    ("label", "event"),
    _representative_stream_events(),
    ids=[
        label.replace(" ", "-").replace("(", "").replace(")", "")
        for label, _ in _representative_stream_events()
    ],
)
def test_fast_path_payload_is_byte_identical_to_round_trip(label: str, event: Any) -> None:
    """Verbatim serialization of a variant dump matches the round trip exactly.

    The live-tail loop used to run every event through
    ``TypeAdapter.validate_python`` + ``model_dump`` before writing the
    SSE frame. The fast path returns the published ``model_dump()``
    output as-is; anything other than byte-identical JSON would change
    the wire contract (field order, defaults, nested normalization) for
    every connected client.
    """
    assert isinstance(event, StreamEventModelDump), (
        f"{label}: default-option model_dump() output must carry the "
        f"canonical marker for the fast path to engage"
    )
    assert json.dumps(_new_path_payload(event)) == json.dumps(_old_path_payload(event)), (
        f"{label}: fast-path and round-trip payloads differ"
    )
    assert is_canonical_stream_event_dump(event, event["type"])  # type: ignore[index]


def test_fast_path_sse_frame_is_byte_identical_to_round_trip() -> None:
    """The full SSE frame (event line + data line) is byte-identical too."""
    from omnigent.server.routes.sessions import _format_sse

    for label, event in _representative_stream_events():
        frame_new = _format_sse(event["type"], _new_path_payload(event))  # type: ignore[index]
        frame_old = _format_sse(event["type"], _old_path_payload(event))  # type: ignore[index]
        assert frame_new == frame_old, f"{label}: SSE frames differ"


def test_default_dump_is_marked_but_option_dumps_are_not() -> None:
    """Only default-option dumps are fixed points, so only they are marked.

    ``exclude_none`` (and any other shape-changing option) strips
    fields that re-validation would fill back in — treating such a
    dump as canonical would change the wire shape. They must stay
    plain dicts that take the validation path.
    """
    event = SessionUsageEvent(type="session.usage", conversation_id="conv_abc")
    assert isinstance(event.model_dump(), StreamEventModelDump)
    exclude_none = event.model_dump(exclude_none=True)
    assert type(exclude_none) is dict
    assert not is_canonical_stream_event_dump(exclude_none, "session.usage")
    # The exclude_none dump still serializes exactly as the old
    # round trip did: Nones are filled back in on the wire.
    assert json.dumps(_new_path_payload(exclude_none)) == json.dumps(
        _old_path_payload(exclude_none)
    )


def test_raw_dict_payload_still_validated_and_normalized() -> None:
    """Hand-built raw dicts keep full union validation: defaults filled, extras dropped.

    Runtime helpers publish literal dicts (compaction progress, turn
    lifecycle) rather than model dumps. The fast path must leave
    their serialization unchanged: defaults the union supplies
    (``sequence_number``) appear, and fields the union does not know
    are dropped, exactly as the round trip did.
    """
    raw = {
        "type": "response.compaction.completed",
        "total_tokens": 1234,
        "unknown_future_field": "dropped by extra=ignore",
    }
    assert not is_canonical_stream_event_dump(raw, "response.compaction.completed")
    payload = _new_path_payload(raw)
    # The union fills the variant's defaults (``sequence_number``,
    # optional summary fields) and drops the unknown extra key.
    assert payload == {
        "type": "response.compaction.completed",
        "total_tokens": 1234,
        "sequence_number": None,
        "summary": None,
        "summary_model": None,
        "compacted_messages": None,
    }
    assert json.dumps(payload) == json.dumps(_old_path_payload(raw))


def test_mutated_dump_falls_back_to_validation() -> None:
    """A dump modified after creation takes the validation path, not the fast path.

    The item-done emit site appends a ``message_id`` /
    ``cleared_pending_id`` key to the dumped payload — fields the
    variant does not declare. The key-set gate must notice the
    change and re-validate, so the extra key is dropped from the
    wire exactly as it was before the fast path existed.
    """
    event = OutputItemDoneEvent(
        type="response.output_item.done",
        item={"id": "msg_abc", "type": "message", "content": []},
    )
    dumped = event.model_dump()
    dumped["message_id"] = "msg_abc"  # the real emit-site mutation
    assert not is_canonical_stream_event_dump(dumped, "response.output_item.done")
    payload = _new_path_payload(dumped)
    assert "message_id" not in payload
    assert json.dumps(payload) == json.dumps(_old_path_payload(dumped))


def test_raw_dict_coercion_unchanged_by_fast_path() -> None:
    """Coercion the union performs on raw payloads is preserved verbatim.

    A raw payload carrying a string where the union declares an int
    used to be coerced by ``validate_python``; the fast path must
    not short-circuit that for plain dicts.
    """
    raw = {"type": "session.usage", "conversation_id": "conv_abc", "context_tokens": "12000"}
    payload = _new_path_payload(raw)
    assert payload["context_tokens"] == 12000
    assert payload == _old_path_payload(raw)


def test_unknown_event_type_still_fails_loud() -> None:
    """An unmodelled event type still raises ValidationError at the boundary.

    The typed boundary is what catches emit-site drift; the fast
    path must not weaken it for raw dicts.
    """
    raw = {"type": "response.not.a.real.event"}
    with pytest.raises(ValidationError):
        _new_path_payload(raw)

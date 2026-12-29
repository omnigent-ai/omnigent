"""WebSocket tunnel frame schema (Phase 4).

Typed JSON frames on the existing runner tunnel, per the runner frame
wire format. Frames carrying request/response correlation use an
``id`` field; ``hello`` / ``ping`` / ``pong`` don't.

Body-bearing frames (``request``, ``response.body``) carry an
explicit ``encoding`` field — ``"utf-8"`` (default; body is the
literal string) or ``"base64"`` (body is base64). Adapters pick
``utf-8`` for content-types like ``application/json`` /
``text/event-stream``; otherwise ``base64`` for binary payloads.

This module exports lightweight dataclasses for each kind plus
``encode_frame`` / ``decode_frame`` helpers. The dataclasses are
intentionally not pydantic — fewer dependencies, simpler
introspection, and the contract is small enough that hand-rolled
validation in decode_frame is fine.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import cast

from omnigent.util.json_types import JsonObject as _JsonObject

# Hello capability: native streams carrying context receipts recover before delivery.
CAP_NATIVE_STREAM_RECOVERY = "native_stream_recovery_v1"


class FrameKind(str, Enum):
    """All frame kinds; the value is the JSON wire string."""

    HELLO = "hello"
    REQUEST = "request"
    RESPONSE_HEAD = "response.head"
    RESPONSE_BODY = "response.body"
    RESPONSE_END = "response.end"
    REQUEST_CANCEL = "request.cancel"
    PING = "ping"
    PONG = "pong"
    # WebSocket-channel frames: carry tunneled WS attach to the runner
    # (e.g. browser xterm.js → runner tmux). Three frames, all JSON;
    # binary WS payloads ride in ws.frame with encoding="base64".
    WS_OPEN = "ws.open"
    WS_FRAME = "ws.frame"
    WS_CLOSE = "ws.close"
    EVENT_READY = "event.ready"
    EVENT_BATCH = "event.batch"
    EVENT_ACK = "event.ack"


# ── Frame dataclasses ────────────────────────────────────


@dataclass
class HelloFrame:
    """Runner's first frame on a fresh tunnel.

    :param runner_version: Runner's semver string, e.g. ``"0.1.2"``.
    :param frame_protocol_version: Wire-protocol major. Server refuses
        on major mismatch (RUNNER.md §2 "Version skew").
    :param harnesses: Names of harness kinds the runner can spawn.
    :param envs: Names of OS env types the runner supports.
    :param telemetry_opt_out: ``True`` when the runner's host has
        opted out of telemetry (``OMNIGENT_ANALYTICS=0``,
        ``DISABLE_TELEMETRY=true``, or ``telemetry: false`` in
        config.yaml).  The server honours this on a best-effort basis
        by skipping telemetry events for sessions on this runner.
    :param direct_attach_port: Loopback TCP port of the runner's
        direct terminal-attach listener, or ``None`` when the runner
        does not run one. Lets a browser on the same machine attach
        without the server relay.
    :param direct_attach_token: Per-process bearer token guarding the
        direct-attach listener. Only meaningful alongside
        *direct_attach_port*; both travel together or not at all.
    :param capabilities: Optional build features; omitted by older runners.
    :param connection_id: Runner-minted identifier for this connection
        attempt, stamped on both ends' tunnel debug-log rows. ``None``
        from runners that predate it.
    :param process_age_ms: Age of the runner process at its first hello, e.g.
        ``850``. ``None`` on a reconnect, or from an older runner.
    """

    runner_version: str
    frame_protocol_version: int
    harnesses: list[str] = field(default_factory=list)
    envs: list[str] = field(default_factory=list)
    telemetry_opt_out: bool = False
    direct_attach_port: int | None = None
    direct_attach_token: str | None = None
    capabilities: list[str] = field(default_factory=list)
    connection_id: str | None = None
    process_age_ms: int | None = None


@dataclass
class RequestFrame:
    """Server → runner: execute this HTTP request locally.

    With ``encoding="chunks"`` (:data:`CHUNKED_BODY_ENCODING`) the body is not in the
    frame: ``body_length`` bytes follow as binary body-chunk messages
    (:func:`encode_body_chunks`), sent only to a runner that advertised
    :data:`CAP_REQUEST_BODY_CHUNKS`.
    """

    id: str
    method: str
    path: str
    headers: list[list[str]] = field(default_factory=list)
    query_string: str = ""
    body: str | None = None
    encoding: str = "utf-8"  # "utf-8", "base64" or "chunks"
    stream: bool = False
    # Bytes that follow as body chunks; set only with ``encoding="chunks"``.
    body_length: int | None = None


@dataclass
class ResponseHeadFrame:
    """Runner → server: status code + response headers."""

    id: str
    status: int
    headers: list[list[str]] = field(default_factory=list)


@dataclass
class ResponseBodyFrame:
    """Runner → server: a body chunk; repeated for streaming responses."""

    id: str
    body: str
    encoding: str = "utf-8"


@dataclass
class ResponseEndFrame:
    """Runner → server: end of response.

    :param error: When set, the stream ended abnormally (e.g. a
        mid-stream generator raise).  The server routes this as an
        abort so the consumer receives an exception rather than a
        clean EOF after partial body.
    """

    id: str
    error: str | None = None


@dataclass
class RequestCancelFrame:
    """Server → runner: abort an in-flight request."""

    id: str
    reason: str = "client_disconnected"


@dataclass
class PingFrame:
    """Either direction: tunnel-level keepalive (request half)."""

    ts: int


@dataclass
class PongFrame:
    """Either direction: keepalive response — echoes the ping's ts.

    :param ts: The ping's timestamp, echoed back.
    :param keep_warm: Runner-to-server only. Whether the runner wants its managed
        sandbox kept warm (it is working, or within its idle timeout of the last
        work). ``None`` (omitted on the wire) means the runner does not report it.
    """

    ts: int
    keep_warm: bool | None = None


@dataclass
class WSOpenFrame:
    """Server → runner: open a tunneled WebSocket channel.

    The runner dispatches its local ASGI app at ``path`` with
    ``query_string`` and pumps frames between that endpoint and the
    server using ``ch_id`` for correlation.

    :param ch_id: Per-channel id, e.g. ``"a1b2c3d4"``. Unique within
        one runner session.
    :param path: ASGI path on the runner, e.g.
        ``"/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach"``.
    :param query_string: URL-encoded query string sans ``?``.
    """

    ch_id: str
    path: str
    query_string: str = ""


@dataclass
class WSFrame:
    """Either direction: one WebSocket frame on a channel.

    ``encoding="utf-8"`` carries the literal string payload (xterm.js
    resize JSON). ``encoding="base64"`` carries a base64 binary
    payload (PTY bytes).
    """

    ch_id: str
    data: str
    encoding: str = "utf-8"  # "utf-8" or "base64"


@dataclass
class WSCloseFrame:
    """Either direction: close a tunneled WebSocket channel."""

    ch_id: str
    code: int = 1000
    reason: str = ""


# Additive extension of the runner tunnel, negotiated after hello. These are
# not tunneled HTTP responses or terminal WebSocket channel frames.
EVENT_INGEST_CAPABILITY = "session-event-ingest-v1"
# Advertised on event.ready by a server that orders usage reports by
# ``data.usage_seq``, so the runner may send ``external_session_usage`` here.
EVENT_USAGE_SEQ_CAPABILITY = "session-usage-seq-v1"
# Acknowledgement error telling the runner to post this session's usage over HTTP.
USAGE_USE_HTTP_ERROR = "use_http"

# Close reason (with code 1000) a runner sends when its idle watchdog found no
# active work, so the server settles the runner's sessions instead of failing them.
RUNNER_IDLE_SHUTDOWN_CLOSE_REASON = "runner idle shutdown"


@dataclass
class EventReadyFrame:
    """Server → runner: event ingestion is available on this tunnel generation."""

    # Optional ingest features, e.g. EVENT_USAGE_SEQ_CAPABILITY. Omitted from the
    # wire when empty, and older runners ignore the key.
    capabilities: tuple[str, ...] = ()


@dataclass
class EventBatchFrame:
    """Runner → server: one ordered batch for a single bound session."""

    id: str
    session_id: str
    events: list[dict[str, object]]
    # W3C ``traceparent`` / ``tracestate`` of the sending span, when one is active.
    trace_context: dict[str, str] | None = None


@dataclass
class EventAckFrame:
    """Server → runner: entries [0, applied) completed; retry or reject the rest."""

    id: str
    applied: int
    error: str | None = None
    retryable: bool = False


Frame = (
    HelloFrame
    | RequestFrame
    | ResponseHeadFrame
    | ResponseBodyFrame
    | ResponseEndFrame
    | RequestCancelFrame
    | PingFrame
    | PongFrame
    | WSOpenFrame
    | WSFrame
    | WSCloseFrame
    | EventReadyFrame
    | EventBatchFrame
    | EventAckFrame
)


# ── Encode / decode ──────────────────────────────────────


def encode_frame(frame: Frame) -> str:
    """Serialize a frame to its JSON wire form.

    The output is what goes onto the WebSocket as a text message.
    """
    if isinstance(frame, HelloFrame):
        payload: dict[str, object] = {
            "kind": FrameKind.HELLO.value,
            "runner_version": frame.runner_version,
            "frame_protocol_version": frame.frame_protocol_version,
            "harnesses": list(frame.harnesses),
            "envs": list(frame.envs),
            "telemetry_opt_out": frame.telemetry_opt_out,
        }
        if frame.capabilities:
            payload["capabilities"] = list(frame.capabilities)
        if frame.connection_id:
            payload["connection_id"] = frame.connection_id
        if frame.process_age_ms is not None:
            payload["process_age_ms"] = frame.process_age_ms
        # Emitted only when the listener is actually up, so old servers
        # (which ignore unknown keys) and advert-less runners share one
        # wire shape.
        if frame.direct_attach_port is not None and frame.direct_attach_token:
            payload["direct_attach_port"] = frame.direct_attach_port
            payload["direct_attach_token"] = frame.direct_attach_token
        return json.dumps(payload)
    if isinstance(frame, RequestFrame):
        request: dict[str, object] = {
            "kind": FrameKind.REQUEST.value,
            "id": frame.id,
            "method": frame.method,
            "path": frame.path,
            "query_string": frame.query_string,
            "headers": [list(h) for h in frame.headers],
            "body": frame.body,
            "encoding": frame.encoding,
            "stream": frame.stream,
        }
        # Only chunked requests carry it, so every other frame keeps its wire shape.
        if frame.body_length is not None:
            request["body_length"] = frame.body_length
        return json.dumps(request)
    if isinstance(frame, ResponseHeadFrame):
        return json.dumps(
            {
                "kind": FrameKind.RESPONSE_HEAD.value,
                "id": frame.id,
                "status": frame.status,
                "headers": [list(h) for h in frame.headers],
            }
        )
    if isinstance(frame, ResponseBodyFrame):
        return json.dumps(
            {
                "kind": FrameKind.RESPONSE_BODY.value,
                "id": frame.id,
                "body": frame.body,
                "encoding": frame.encoding,
            }
        )
    if isinstance(frame, ResponseEndFrame):
        d: dict[str, object] = {"kind": FrameKind.RESPONSE_END.value, "id": frame.id}
        if frame.error is not None:
            d["error"] = frame.error
        return json.dumps(d)
    if isinstance(frame, RequestCancelFrame):
        return json.dumps(
            {
                "kind": FrameKind.REQUEST_CANCEL.value,
                "id": frame.id,
                "reason": frame.reason,
            }
        )
    if isinstance(frame, PingFrame):
        return json.dumps({"kind": FrameKind.PING.value, "ts": frame.ts})
    if isinstance(frame, PongFrame):
        pong: dict[str, object] = {"kind": FrameKind.PONG.value, "ts": frame.ts}
        if frame.keep_warm is not None:
            pong["keep_warm"] = frame.keep_warm
        return json.dumps(pong)
    if isinstance(frame, WSOpenFrame):
        return json.dumps(
            {
                "kind": FrameKind.WS_OPEN.value,
                "ch_id": frame.ch_id,
                "path": frame.path,
                "query_string": frame.query_string,
            }
        )
    if isinstance(frame, WSFrame):
        return json.dumps(
            {
                "kind": FrameKind.WS_FRAME.value,
                "ch_id": frame.ch_id,
                "data": frame.data,
                "encoding": frame.encoding,
            }
        )
    if isinstance(frame, WSCloseFrame):
        return json.dumps(
            {
                "kind": FrameKind.WS_CLOSE.value,
                "ch_id": frame.ch_id,
                "code": frame.code,
                "reason": frame.reason,
            }
        )
    if isinstance(frame, EventReadyFrame):
        ready: dict[str, object] = {"kind": FrameKind.EVENT_READY.value}
        if frame.capabilities:
            ready["capabilities"] = list(frame.capabilities)
        return json.dumps(ready)
    if isinstance(frame, EventBatchFrame):
        batch: dict[str, object] = {
            "kind": FrameKind.EVENT_BATCH.value,
            "id": frame.id,
            "session_id": frame.session_id,
            "events": _validated_batch_events(frame.events),
        }
        for key in _TRACE_CONTEXT_KEYS:
            value = (frame.trace_context or {}).get(key)
            if value:
                batch[key] = value
        return json.dumps(batch)
    if isinstance(frame, EventAckFrame):
        return json.dumps(
            {
                "kind": FrameKind.EVENT_ACK.value,
                "id": frame.id,
                "applied": frame.applied,
                "error": frame.error,
                "retryable": frame.retryable,
            }
        )
    raise TypeError(f"unknown frame type: {type(frame).__name__}")


def decode_frame(text: str) -> Frame:
    """Parse a JSON wire frame back into its dataclass.

    :raises ValueError: On malformed JSON, missing ``kind``, unknown
        kind, or missing required fields for the kind.
    """
    msg = _parse_frame_object(text)
    kind = _parse_frame_kind(msg)
    return _decode_known_frame(kind, msg)


def _parse_frame_object(text: str) -> _JsonObject:
    """Parse a JSON frame object.

    :param text: Raw JSON frame text.
    :returns: Decoded frame object.
    :raises ValueError: If the payload is not a JSON object.
    """
    try:
        value: object = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"frame is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"frame must be a JSON object, got {type(value).__name__}")
    if not all(isinstance(key, str) for key in value):
        raise ValueError("frame object keys must be strings")
    return cast("_JsonObject", value)


def _parse_frame_kind(msg: _JsonObject) -> FrameKind:
    """Parse the frame kind discriminator.

    :param msg: Decoded frame object.
    :returns: Frame kind enum.
    :raises ValueError: If ``kind`` is missing or unknown.
    """
    kind = msg.get("kind")
    if not isinstance(kind, str):
        raise ValueError("frame missing 'kind' field")
    try:
        return FrameKind(kind)
    except ValueError as exc:
        raise ValueError(f"unknown frame kind: {kind!r}") from exc


def _decode_known_frame(kind: FrameKind, msg: _JsonObject) -> Frame:
    """Decode a frame with a validated kind.

    :param kind: Parsed frame kind.
    :param msg: Decoded frame object.
    :returns: The typed frame dataclass.
    :raises ValueError: If the kind is unexpectedly unhandled.
    """
    match kind:
        case FrameKind.HELLO:
            return _decode_hello(msg)
        case FrameKind.REQUEST:
            return _decode_request(msg)
        case FrameKind.RESPONSE_HEAD:
            return _decode_response_head(msg)
        case FrameKind.RESPONSE_BODY:
            return _decode_response_body(msg)
        case FrameKind.RESPONSE_END:
            return ResponseEndFrame(
                id=_required_str(msg, "id"),
                error=msg.get("error") if isinstance(msg.get("error"), str) else None,
            )
        case FrameKind.REQUEST_CANCEL:
            return _decode_request_cancel(msg)
        case FrameKind.PING:
            return PingFrame(ts=_required_int(msg, "ts"))
        case FrameKind.PONG:
            keep_warm = msg.get("keep_warm")
            return PongFrame(
                ts=_required_int(msg, "ts"),
                keep_warm=keep_warm if isinstance(keep_warm, bool) else None,
            )
        case FrameKind.WS_OPEN:
            return _decode_ws_open(msg)
        case FrameKind.WS_FRAME:
            return _decode_ws_frame(msg)
        case FrameKind.WS_CLOSE:
            return _decode_ws_close(msg)
        case FrameKind.EVENT_READY:
            # Optional and advisory: a malformed list decodes as no features
            # rather than dropping the tunnel's event ingestion.
            raw_capabilities = msg.get("capabilities")
            return EventReadyFrame(
                capabilities=tuple(item for item in raw_capabilities if isinstance(item, str))
                if isinstance(raw_capabilities, list)
                else ()
            )
        case FrameKind.EVENT_BATCH:
            trace_context = {
                key: value
                for key in _TRACE_CONTEXT_KEYS
                if isinstance(value := msg.get(key), str) and value
            }
            return EventBatchFrame(
                id=_required_str(msg, "id"),
                session_id=_required_str(msg, "session_id"),
                events=_validated_batch_events(msg.get("events")),
                trace_context=trace_context or None,
            )
        case FrameKind.EVENT_ACK:
            applied = _required_int(msg, "applied")
            if applied < 0:
                raise ValueError("event.ack applied must be nonnegative")
            return EventAckFrame(
                id=_required_str(msg, "id"),
                applied=applied,
                error=_optional_nullable_str(msg, "error"),
                retryable=_optional_bool(msg, "retryable", False),
            )
    # Unreachable — all enum members handled above.
    raise ValueError(f"unhandled frame kind: {kind.value!r}")  # pragma: no cover


_TRACE_CONTEXT_KEYS = ("traceparent", "tracestate")


def _validated_batch_events(events: object) -> list[dict[str, object]]:
    if (
        not isinstance(events, list)
        or not events
        or not all(
            isinstance(event, dict) and isinstance(event.get("type"), str) for event in events
        )
    ):
        raise ValueError("event.batch requires a nonempty event array with string types")
    return cast("list[dict[str, object]]", events)


def _decode_hello(msg: _JsonObject) -> HelloFrame:
    """Decode a hello frame.

    :param msg: Decoded frame object.
    :returns: Typed hello frame.
    """
    # The direct-attach advert is optional and its two fields only mean
    # anything together — a half-present pair decodes as absent.
    raw_port = msg.get("direct_attach_port")
    raw_token = msg.get("direct_attach_token")
    direct_port = (
        raw_port if isinstance(raw_port, int) and not isinstance(raw_port, bool) else None
    )
    direct_token = raw_token if isinstance(raw_token, str) and raw_token else None
    if direct_port is None or direct_token is None:
        direct_port = None
        direct_token = None
    return HelloFrame(
        runner_version=_required_str(msg, "runner_version"),
        frame_protocol_version=_required_int(msg, "frame_protocol_version"),
        harnesses=_optional_str_list(msg, "harnesses"),
        envs=_optional_str_list(msg, "envs"),
        telemetry_opt_out=_optional_bool(msg, "telemetry_opt_out", False),
        direct_attach_port=direct_port,
        direct_attach_token=direct_token,
        capabilities=_optional_str_list(msg, "capabilities"),
        connection_id=_optional_str(msg, "connection_id", "") or None,
        # Diagnostic only: a malformed value must not refuse the runner.
        process_age_ms=age if type(age := msg.get("process_age_ms")) is int else None,
    )


def _decode_request(msg: _JsonObject) -> RequestFrame:
    """Decode a request frame.

    :param msg: Decoded frame object.
    :returns: Typed request frame.
    """
    return RequestFrame(
        id=_required_str(msg, "id"),
        method=_required_str(msg, "method"),
        path=_required_str(msg, "path"),
        query_string=_optional_str(msg, "query_string", ""),
        headers=_optional_headers(msg),
        body=_optional_body(msg),
        encoding=_optional_str(msg, "encoding", "utf-8"),
        stream=_optional_bool(msg, "stream", False),
        body_length=_optional_body_length(msg),
    )


def _optional_body_length(msg: _JsonObject) -> int | None:
    """Return a request frame's optional ``body_length``.

    :param msg: Decoded request frame object.
    :returns: The byte count, or ``None`` when absent.
    :raises ValueError: If present but not a non-negative integer.
    """
    val = msg.get("body_length")
    if val is None:
        return None
    if not isinstance(val, int) or isinstance(val, bool) or val < 0:
        raise ValueError("frame field must be a non-negative integer: 'body_length'")
    return val


def _decode_response_head(msg: _JsonObject) -> ResponseHeadFrame:
    """Decode a response-head frame.

    :param msg: Decoded frame object.
    :returns: Typed response-head frame.
    """
    return ResponseHeadFrame(
        id=_required_str(msg, "id"),
        status=_required_int(msg, "status"),
        headers=_optional_headers(msg),
    )


def _decode_response_body(msg: _JsonObject) -> ResponseBodyFrame:
    """Decode a response-body frame.

    :param msg: Decoded frame object.
    :returns: Typed response-body frame.
    """
    return ResponseBodyFrame(
        id=_required_str(msg, "id"),
        body=_required_str(msg, "body"),
        encoding=_optional_str(msg, "encoding", "utf-8"),
    )


def _decode_request_cancel(msg: _JsonObject) -> RequestCancelFrame:
    """Decode a request-cancel frame.

    :param msg: Decoded frame object.
    :returns: Typed request-cancel frame.
    """
    return RequestCancelFrame(
        id=_required_str(msg, "id"),
        reason=_optional_str(msg, "reason", "client_disconnected"),
    )


def _decode_ws_open(msg: _JsonObject) -> WSOpenFrame:
    """Decode a WebSocket-open frame.

    :param msg: Decoded frame object.
    :returns: Typed WebSocket-open frame.
    """
    return WSOpenFrame(
        ch_id=_required_str(msg, "ch_id"),
        path=_required_str(msg, "path"),
        query_string=_optional_str(msg, "query_string", ""),
    )


def _decode_ws_frame(msg: _JsonObject) -> WSFrame:
    """Decode a WebSocket data frame.

    :param msg: Decoded frame object.
    :returns: Typed WebSocket data frame.
    """
    return WSFrame(
        ch_id=_required_str(msg, "ch_id"),
        data=_required_str(msg, "data"),
        encoding=_optional_str(msg, "encoding", "utf-8"),
    )


def _decode_ws_close(msg: _JsonObject) -> WSCloseFrame:
    """Decode a WebSocket-close frame.

    :param msg: Decoded frame object.
    :returns: Typed WebSocket-close frame.
    """
    return WSCloseFrame(
        ch_id=_required_str(msg, "ch_id"),
        code=_optional_int(msg, "code", 1000),
        reason=_optional_str(msg, "reason", ""),
    )


def _required_str(msg: _JsonObject, key: str) -> str:
    val = msg.get(key)
    if not isinstance(val, str):
        raise ValueError(f"frame missing required string field: {key!r}")
    return val


def _optional_nullable_str(msg: _JsonObject, key: str) -> str | None:
    val = msg.get(key)
    if val is not None and not isinstance(val, str):
        raise ValueError(f"frame field must be a string or null: {key!r}")
    return val


def _required_int(msg: _JsonObject, key: str) -> int:
    val = msg.get(key)
    if not isinstance(val, int) or isinstance(val, bool):
        raise ValueError(f"frame missing required int field: {key!r}")
    return val


def _optional_str(msg: _JsonObject, key: str, default: str) -> str:
    """Return an optional string field.

    :param msg: Decoded frame object.
    :param key: Field name, e.g. ``"encoding"``.
    :param default: Protocol default used when the field is absent.
    :returns: The string value.
    :raises ValueError: If the field is present but not a string.
    """
    val = msg.get(key, default)
    if not isinstance(val, str):
        raise ValueError(f"frame field must be a string: {key!r}")
    return val


def _optional_bool(msg: _JsonObject, key: str, default: bool) -> bool:
    """Return an optional boolean field.

    :param msg: Decoded frame object.
    :param key: Field name, e.g. ``"stream"``.
    :param default: Protocol default used when the field is absent.
    :returns: The boolean value.
    :raises ValueError: If the field is present but not a boolean.
    """
    val = msg.get(key, default)
    if not isinstance(val, bool):
        raise ValueError(f"frame field must be a boolean: {key!r}")
    return val


def _optional_int(msg: _JsonObject, key: str, default: int) -> int:
    """Return an optional integer field.

    :param msg: Decoded frame object.
    :param key: Field name, e.g. ``"code"``.
    :param default: Protocol default used when the field is absent.
    :returns: The integer value.
    :raises ValueError: If the field is present but not an integer.
    """
    val = msg.get(key, default)
    if not isinstance(val, int) or isinstance(val, bool):
        raise ValueError(f"frame field must be an integer: {key!r}")
    return val


def _optional_body(msg: _JsonObject) -> str | None:
    """Return an optional request body field.

    :param msg: Decoded request frame object.
    :returns: The body string, or ``None`` when absent.
    :raises ValueError: If ``body`` is present but not a string.
    """
    val = msg.get("body")
    if val is not None and not isinstance(val, str):
        raise ValueError("frame field must be a string or null: 'body'")
    return val


def _optional_str_list(msg: _JsonObject, key: str) -> list[str]:
    """Return an optional list of strings.

    :param msg: Decoded frame object.
    :param key: Field name, e.g. ``"harnesses"``.
    :returns: A list of strings, empty when absent.
    :raises ValueError: If the field is not a string list.
    """
    val = msg.get(key, [])
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise ValueError(f"frame field must be a list of strings: {key!r}")
    return list(val)


def _optional_headers(msg: _JsonObject) -> list[list[str]]:
    """Return optional HTTP headers.

    :param msg: Decoded request or response-head frame object.
    :returns: Header pairs as ``[[name, value], ...]``.
    :raises ValueError: If ``headers`` is not a list of string pairs.
    """
    val = msg.get("headers", [])
    if not isinstance(val, list):
        raise ValueError("frame field must be a list of header pairs: 'headers'")
    headers: list[list[str]] = []
    for item in val:
        if (
            not isinstance(item, list)
            or len(item) != 2
            or not all(isinstance(part, str) for part in item)
        ):
            raise ValueError("frame field must be a list of header pairs: 'headers'")
        headers.append([item[0], item[1]])
    return headers


# ── Body encoding helpers ────────────────────────────────


_TEXT_CONTENT_TYPES = (
    "text/",
    "application/json",
    "application/jsonl",
    "application/x-ndjson",
    "text/event-stream",
)


def is_text_content_type(content_type: str) -> bool:
    """Decide whether a body of this content-type can be utf-8-encoded.

    True for the standard text-shaped types per RUNNER.md §3 "Frame
    wire format". False otherwise — those bodies must be base64-encoded.
    """
    ct = content_type.lower()
    return any(ct.startswith(prefix) for prefix in _TEXT_CONTENT_TYPES)


def encode_body(body: bytes, content_type: str) -> tuple[str, str]:
    """Return ``(encoded_body, encoding)`` for a body+content-type pair.

    Picks utf-8 inline for valid text-shaped content, base64 otherwise.
    """
    if is_text_content_type(content_type):
        try:
            return body.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            # Byte ranges and streaming chunks can split a UTF-8 character.
            pass
    return base64.b64encode(body).decode("ascii"), "base64"


def decode_body(body: str, encoding: str) -> bytes:
    """Decode a body string back to bytes per its declared encoding."""
    if encoding == "utf-8":
        return body.encode("utf-8")
    if encoding == "base64":
        return base64.b64decode(body)
    raise ValueError(f"unknown body encoding: {encoding!r}")


# ── Chunked request bodies ───────────────────────────────

# Hello capability: the runner reassembles request bodies sent as binary chunks.
CAP_REQUEST_BODY_CHUNKS = "request_body_chunks_v1"
# ``RequestFrame.encoding`` of a request whose body follows as chunks.
CHUNKED_BODY_ENCODING = "chunks"
# Bodies larger than this go as chunks to a runner that accepts them. Each chunk
# is at most this long: compressing a WebSocket message holds the event loop for
# about 30 ms per MiB of text, so one chunk stays a few milliseconds.
BODY_CHUNK_MAX_BYTES = 256 * 1024
# A body chunk is ``magic + request id + flag + bytes``; the flag marks the last chunk.
BODY_CHUNK_MAGIC = b"OGRB"
_REQUEST_ID_BYTES = 32
_LAST_CHUNK = 1
_CHUNK_HEADER_BYTES = len(BODY_CHUNK_MAGIC) + _REQUEST_ID_BYTES + 1


@dataclass(frozen=True)
class BodyChunk:
    """One decoded binary body chunk.

    :param request_id: Tunnel request id the bytes belong to.
    :param last: Whether this is the request's final chunk.
    :param data: The chunk's body bytes.
    """

    request_id: str
    last: bool
    data: memoryview


@dataclass(frozen=True, slots=True)
class PendingBodyChunk:
    """A body-chunk message not yet built: its header and a view of the body.

    Splitting a body this way copies none of it, so queueing a large upload costs
    the same whatever its size; the sender builds each bounded message just
    before writing it.

    :param header: The chunk header (magic, request id, last-chunk flag).
    :param data: A view of this chunk's slice of the request body.
    """

    header: bytes
    data: memoryview

    def encode(self) -> bytes:
        """Build the binary message: the header followed by this chunk's bytes."""
        return self.header + self.data


def body_chunk_slices(request_id: str, body: bytes) -> list[PendingBodyChunk]:
    """Split *body* into chunk messages for request *request_id*, without copying it.

    :param request_id: Tunnel request id, a 32-character hex string.
    :param body: The request body; must not be empty.
    :returns: One chunk per :data:`BODY_CHUNK_MAX_BYTES` slice, the last one flagged.
    :raises ValueError: If the id isn't 32 ASCII characters or the body is empty.
    """
    request_id_bytes = request_id.encode("ascii")
    if len(request_id_bytes) != _REQUEST_ID_BYTES or not body:
        raise ValueError("chunked bodies need a 32-character request id and a non-empty body")
    view = memoryview(body)
    header = BODY_CHUNK_MAGIC + request_id_bytes
    last_header = header + bytes((_LAST_CHUNK,))
    header += b"\x00"
    return [
        PendingBodyChunk(
            last_header if start + BODY_CHUNK_MAX_BYTES >= len(view) else header,
            view[start : start + BODY_CHUNK_MAX_BYTES],
        )
        for start in range(0, len(view), BODY_CHUNK_MAX_BYTES)
    ]


def encode_body_chunks(request_id: str, body: bytes) -> list[bytes]:
    """Split *body* into built binary chunk messages for request *request_id*.

    :param request_id: Tunnel request id, a 32-character hex string.
    :param body: The request body; must not be empty.
    :returns: One message per :data:`BODY_CHUNK_MAX_BYTES` slice, the last one flagged.
    :raises ValueError: If the id isn't 32 ASCII characters or the body is empty.
    """
    return [chunk.encode() for chunk in body_chunk_slices(request_id, body)]


def decode_body_chunk(message: bytes) -> BodyChunk | None:
    """Decode a binary body-chunk message.

    :param message: A binary WebSocket message from the server.
    :returns: The chunk, or ``None`` when *message* isn't a body chunk.
    """
    if len(message) < _CHUNK_HEADER_BYTES or not message.startswith(BODY_CHUNK_MAGIC):
        return None
    try:
        request_id = message[len(BODY_CHUNK_MAGIC) : _CHUNK_HEADER_BYTES - 1].decode("ascii")
    except UnicodeDecodeError:
        return None
    flag = message[_CHUNK_HEADER_BYTES - 1]
    return BodyChunk(
        request_id=request_id,
        last=flag == _LAST_CHUNK,
        data=memoryview(message)[_CHUNK_HEADER_BYTES:],
    )

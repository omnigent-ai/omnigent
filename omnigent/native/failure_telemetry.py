"""Bounded native failure evidence, independent of session status and display text."""

from __future__ import annotations

import json
import math
import re
import uuid

from omnigent.process_logging import redact_log_text

FailureContext = dict[str, str | int | float | bool]
_PROVIDER_ERROR_TEXT_LIMIT = 16384

_TEXT_FIELDS = frozenset(
    {
        "failure_id",
        "failure_source",
        "forwarder_source_id",
        "forwarder_rejection_reason",
        "detail_source",
        "failure_decision",
        "failure_context_error_type",
        "failure_context_error_phase",
        "suppression_reason",
        "native_error_category",
        "transcript_error_context_state",
        "native_error_message",
        "native_harness",
        "native_session_id",
        "native_agent_id",
        "native_agent_role",
        "native_parent_session_id",
        "native_record_id",
        "native_hook_event",
        "runner_version",
        "native_cli_version",
        "native_model",
        "native_request_id",
        "native_error_request_id",
        "gateway_request_id",
        "provider_request_id",
        "provider_error_type",
        "provider_error_code",
        "provider_error_param",
        "inference_detail_source",
        "diagnostic_capture_state",
        "diagnostic_launch_id",
        "diagnostic_read_error_kind",
        "exception_type",
        "exception_cause_type",
        "exception_context_type",
        "native_launch_os_errno_name",
        "native_launch_code_origin",
    }
)
_BOOL_FIELDS = frozenset(
    {
        "native_api_error_message",
        "diagnostic_capture_enabled",
        "diagnostic_marker_present",
        "diagnostic_file_present",
        "diagnostic_truncated",
    }
)
_INT_FIELDS = frozenset(
    {
        "native_hook_cursor",
        "native_hook_offset",
        "http_status",
        "diagnostic_read_offset",
        "diagnostic_lines_omitted",
        "diagnostic_bytes_omitted",
        "native_launch_os_errno",
        "native_launch_winerror",
    }
)
_TIME_FIELDS = frozenset({"native_hook_recorded_at", "diagnostic_last_read_at"})
_AVAILABILITY_FIELDS = (
    "native_error_category",
    "native_api_error_message",
    "native_session_id",
    "native_agent_id",
    "native_cli_version",
    "native_model",
    "http_status",
    "provider_error_type",
    "provider_error_code",
    "provider_error_param",
    "native_request_id",
    "native_error_request_id",
    "gateway_request_id",
    "provider_request_id",
)
_PROVENANCE_IDENTIFIERS = frozenset(
    {
        "native_hook_prompt_id",
        "transcript_candidate_record_id",
        "transcript_candidate_request_id",
        "transcript_candidate_message_id",
        "transcript_candidate_framework_response_id",
    }
)
_PROVENANCE_FIELDS = _PROVENANCE_IDENTIFIERS | {
    "native_provenance_schema",
    "native_hook_prompt_id_state",
    "native_hook_response_ownership",
    "transcript_candidate_origin_at",
    "transcript_candidate_origin_source",
    "transcript_candidate_hook_ownership",
}
_PROVENANCE_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,255}\Z")


def _provenance_context(value: dict[str, object]) -> FailureContext:
    """Keep supplied provenance exact, without granting it lifecycle authority."""
    if (
        type(value.get("native_provenance_schema")) is not int
        or value["native_provenance_schema"] != 1
    ):
        return {}
    result: FailureContext = {"native_provenance_schema": 1}
    for key in _PROVENANCE_IDENTIFIERS:
        raw = value.get(key)
        if (
            isinstance(raw, str)
            and _PROVENANCE_IDENTIFIER.fullmatch(raw)
            and redact_log_text(raw, include_whitespace_credentials=True) == raw
        ):
            result[key] = raw
    prompt_id = result.get("native_hook_prompt_id")
    if isinstance(prompt_id, str):
        try:
            if str(uuid.UUID(prompt_id)).lower() != prompt_id.lower():
                result.pop("native_hook_prompt_id")
        except ValueError:
            result.pop("native_hook_prompt_id")
    state = value.get("native_hook_prompt_id_state")
    if isinstance(state, str) and (
        (state == "supplied_valid" and "native_hook_prompt_id" in result)
        or (state == "invalid" and "native_hook_prompt_id" not in result)
        or (state == "absent" and "native_hook_prompt_id" not in value)
    ):
        result["native_hook_prompt_id_state"] = state
    for key in ("native_hook_response_ownership", "transcript_candidate_hook_ownership"):
        if value.get(key) == "unattested":
            result[key] = "unattested"
    origin = value.get("transcript_candidate_origin_at")
    if (
        value.get("transcript_candidate_origin_source") == "native_record_timestamp"
        and isinstance(origin, (int, float))
        and not isinstance(origin, bool)
        and 0 < origin <= 1e12
        and math.isfinite(origin)
    ):
        result["transcript_candidate_origin_at"] = origin
        result["transcript_candidate_origin_source"] = "native_record_timestamp"
    return result


def normalize_failure_context(value: object) -> FailureContext:
    """Ignore malformed/unknown metadata; never let it override canonical log fields."""
    if not isinstance(value, dict):
        return {}
    result: FailureContext = {}
    for key in _TEXT_FIELDS:
        raw = value.get(key)
        if key == "provider_error_code" and type(raw) is int and abs(raw) <= 2**63 - 1:
            raw = str(raw)
        if isinstance(raw, str) and raw.strip():
            limit = 1024 if key == "native_error_message" else 256
            # Clipping first can turn a quoted credential into an unrecognized fragment.
            redacted = redact_log_text(raw, include_whitespace_credentials=True).strip()[:limit]
            result[key] = redacted.encode("utf-8", errors="replace").decode("utf-8")
    for key in _BOOL_FIELDS:
        raw = value.get(key)
        if isinstance(raw, bool):
            result[key] = raw
    for key in _INT_FIELDS:
        raw = value.get(key)
        if type(raw) is int and 0 <= raw <= 2**63 - 1:
            if key != "http_status" or 100 <= raw <= 599:
                result[key] = raw
    for key in _TIME_FIELDS:
        raw = value.get(key)
        if (
            isinstance(raw, (int, float))
            and not isinstance(raw, bool)
            and 0 <= raw <= 1e12
            and math.isfinite(raw)
        ):
            result[key] = raw
    result.update(_provenance_context(value))
    return result


def failure_log_attributes(value: object) -> dict[str, str]:
    """Flatten evidence for the log sink and make unavailable source fields explicit."""
    result = normalize_failure_context(value)
    if any(key not in _PROVENANCE_FIELDS for key in result):
        result["failure_context_version"] = 1
        result["failure_context_missing_fields"] = ",".join(
            field for field in _AVAILABILITY_FIELDS if field not in result
        )
    return {key: str(field_value) for key, field_value in result.items()}


def provider_error_fields(error: object) -> FailureContext:
    """Read typed provider fields without retaining its message or unrelated keys."""
    if not isinstance(error, dict):
        return {}
    return normalize_failure_context(
        {
            "provider_error_type": error.get("type"),
            "provider_error_code": error.get("code")
            if error.get("code") is not None
            else error.get("error_code"),
            "provider_error_param": error.get("param"),
        }
    )


def provider_error_context_from_text(text: object) -> FailureContext:
    """Read at most three explicit provider/gateway error envelopes from bounded JSON."""
    if not isinstance(text, str) or len(text) > _PROVIDER_ERROR_TEXT_LIMIT:
        return {}
    pending = text.strip()
    context: FailureContext = {}
    for _ in range(3):
        if not pending.startswith("{"):
            break
        try:
            envelope = json.loads(pending)
        except (ValueError, RecursionError):
            break
        if not isinstance(envelope, dict):
            break
        error = envelope.get("error")
        if not isinstance(error, dict):
            if "error_code" not in envelope:
                break
            error = envelope
        context.update(provider_error_fields(error))
        context.update(
            normalize_failure_context(
                {
                    "http_status": envelope.get("status_code", envelope.get("status")),
                    "native_error_request_id": envelope.get("request_id"),
                    "gateway_request_id": envelope.get("gateway_request_id"),
                    "provider_request_id": envelope.get("provider_request_id"),
                }
            )
        )
        nested = error.get("message")
        if not isinstance(nested, str) or len(nested) > _PROVIDER_ERROR_TEXT_LIMIT:
            break
        pending = nested.strip()
    if context:
        context["inference_detail_source"] = "provider_error_json"
    return context


def native_failure_id(source: str, *identity: str | int | float | None) -> str:
    """Derive an observation ID from durable source identity, never a retry timestamp."""
    key = json.dumps([source, *identity], separators=(",", ":"), ensure_ascii=True)
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "omnigent:native-failure:" + key))


def exception_code_origin(
    exc: BaseException | None, *, prefer_module_prefix: str | None = None
) -> str | None:
    """Identify code from at most 64 frames without exporting paths or exception text."""
    traceback = exc.__traceback__ if exc is not None else None
    preferred: str | None = None
    fallback: str | None = None
    for _ in range(64):
        if traceback is None:
            break
        frame = traceback.tb_frame
        module = frame.f_globals.get("__name__", "")
        module = module if isinstance(module, str) else ""
        fallback = f"{module}.{frame.f_code.co_qualname}:{traceback.tb_lineno}"
        if prefer_module_prefix is None or module.startswith(prefer_module_prefix):
            preferred = fallback
        traceback = traceback.tb_next
    origin = preferred or fallback
    return redact_log_text(origin, include_whitespace_credentials=True)[:256] if origin else None

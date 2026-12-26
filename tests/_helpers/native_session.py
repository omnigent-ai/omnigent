"""Upload production native-wrapper specs to a real test server."""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any, Literal

import httpx
import yaml

from omnigent._wrapper_labels import (
    ANTIGRAVITY_NATIVE_WRAPPER_VALUE,
    CLAUDE_NATIVE_WRAPPER_VALUE,
    CODEX_NATIVE_WRAPPER_VALUE,
    CURSOR_NATIVE_WRAPPER_VALUE,
    GOOSE_NATIVE_WRAPPER_VALUE,
    HERMES_NATIVE_WRAPPER_VALUE,
    KIRO_NATIVE_WRAPPER_VALUE,
    PI_NATIVE_WRAPPER_VALUE,
    UI_MODE_LABEL_KEY,
    UI_MODE_TERMINAL_VALUE,
    WRAPPER_LABEL_KEY,
)
from omnigent.process_logging import redact_log_text
from tests._helpers.session import bundle_files, post_session_bundle

NativeHarness = Literal[
    "antigravity", "claude", "codex", "cursor", "goose", "kiro", "hermes", "pi"
]

_SENSITIVE_RESPONSE_KEY_PATTERN = re.compile(
    r"authorization|token|secret|password|passwd|passphrase|credential|cookie"
    r"|(?:api|private)[\s_.-]*key",
    re.IGNORECASE,
)
_ENCODED_RESPONSE_ESCAPE_PATTERN = re.compile(r"\\(?:u[0-9a-f]{4}|x[0-9a-f]{2})", re.IGNORECASE)
_MAX_DIAGNOSTIC_RESPONSE_BYTES = 16 * 1024


def _redacted_response_text(response: httpx.Response) -> str:
    if len(response.content) > _MAX_DIAGNOSTIC_RESPONSE_BYTES:
        return "[Response body omitted: too large]"

    def redact(value: Any) -> Any:
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                safe_key = redact(key)
                key_changed = safe_key != key
                if key_changed:
                    suffix = 1
                    while safe_key in value or safe_key in result:
                        safe_key = f"[REDACTED-{suffix}]"
                        suffix += 1
                result[safe_key] = "[REDACTED]" if key_changed else redact(item)
            return result
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, str):
            # Validation strings can echo arbitrary metadata, including containers.
            if (
                "input_value=" in value
                or _SENSITIVE_RESPONSE_KEY_PATTERN.search(value)
                or _ENCODED_RESPONSE_ESCAPE_PATTERN.search(value)
            ):
                return "[REDACTED]"
            redacted = redact_log_text(value, include_whitespace_credentials=True)
            return "[REDACTED]" if redacted != value else value
        return value

    try:
        return json.dumps(redact(response.json()))
    except (ValueError, RecursionError):
        return "[Response body omitted: invalid or excessively nested JSON]"


def create_native_session(
    client: httpx.Client | ModuleType,
    base_url: str,
    *,
    harness: NativeHarness,
    metadata: Mapping[str, Any] | None = None,
    model: str | None = None,
    instructions: str | None = None,
    tool_groups: Mapping[str, bool] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create an unbound wrapper session with caller metadata; return its response.

    Only Codex/Kiro materializers accept a model. Workspace, launch arguments,
    and extra labels belong in metadata. *tool_groups*, e.g. ``{"files": True}``,
    replaces the wrapper spec's ``tool_groups``. Binding and cleanup stay with callers.
    """
    if model is not None and harness not in {"codex", "kiro"}:
        raise ValueError(f"The {harness} wrapper materializer does not accept a model")
    with tempfile.TemporaryDirectory() as tmp:
        if harness == "antigravity":
            from omnigent.harnesses.antigravity_native.main import (
                _materialize_antigravity_agent_spec,
            )

            spec = _materialize_antigravity_agent_spec(Path(tmp))
            wrapper = ANTIGRAVITY_NATIVE_WRAPPER_VALUE
        elif harness == "claude":
            from omnigent.harnesses.claude_native.main import _materialize_claude_agent_spec

            spec = _materialize_claude_agent_spec(Path(tmp))
            wrapper = CLAUDE_NATIVE_WRAPPER_VALUE
        elif harness == "codex":
            from omnigent.harnesses.codex_native.main import _materialize_codex_agent_spec

            spec = _materialize_codex_agent_spec(Path(tmp), model=model)
            wrapper = CODEX_NATIVE_WRAPPER_VALUE
        elif harness == "cursor":
            from omnigent.harnesses.cursor_native.main import _materialize_cursor_agent_spec

            spec = _materialize_cursor_agent_spec(Path(tmp))
            wrapper = CURSOR_NATIVE_WRAPPER_VALUE
        elif harness == "goose":
            from omnigent.harnesses.goose_native.main import _materialize_goose_agent_spec

            spec = _materialize_goose_agent_spec(Path(tmp))
            wrapper = GOOSE_NATIVE_WRAPPER_VALUE
        elif harness == "kiro":
            from omnigent.harnesses.kiro_native.main import _materialize_kiro_agent_spec

            spec = _materialize_kiro_agent_spec(Path(tmp), model=model)
            wrapper = KIRO_NATIVE_WRAPPER_VALUE
        elif harness == "hermes":
            from omnigent.harnesses.hermes_native.main import _materialize_hermes_agent_spec

            spec = _materialize_hermes_agent_spec(Path(tmp))
            wrapper = HERMES_NATIVE_WRAPPER_VALUE
        elif harness == "pi":
            from omnigent.harnesses.pi_native.main import _materialize_pi_agent_spec

            spec = _materialize_pi_agent_spec(Path(tmp))
            wrapper = PI_NATIVE_WRAPPER_VALUE
        else:
            raise ValueError(f"Unsupported native harness: {harness}")
        if instructions is None and tool_groups is None:
            data = spec.read_bytes()
        else:
            document = yaml.safe_load(spec.read_text())
            if instructions is not None:
                document["prompt"] = instructions
            if tool_groups is not None:
                document["tool_groups"] = dict(tool_groups)
            data = yaml.safe_dump(document, sort_keys=False).encode()

    payload = dict(metadata) if metadata is not None else {}
    labels = dict(payload.get("labels", {}))
    required = {UI_MODE_LABEL_KEY: UI_MODE_TERMINAL_VALUE, WRAPPER_LABEL_KEY: wrapper}
    for key, value in required.items():
        if key in labels and labels[key] != value:
            raise ValueError(f"Native {harness} sessions require {key}={value!r}")
    payload["labels"] = {**labels, **required}
    name = f"{harness}-native-ui"
    # A non-config.yaml member exercises the legacy spec translator.
    response = post_session_bundle(
        client.post,
        f"{base_url}/v1/sessions",
        bundle_files({f"{name}.yaml": data}),
        metadata=payload,
        filename=f"{name}.tar.gz",
        headers=headers,
        timeout=30.0,
    )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        error.add_note(
            "Native session create response (redacted, up to 2048 characters): "
            + _redacted_response_text(response)[:2048]
        )
        raise
    return response.json()

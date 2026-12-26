"""Copilot account model list for the launch picker.

The host answers "model options" for ``copilot`` by starting a short-lived SDK
client with the executor's credential resolution and listing the account's
models. Rows are cached in the model catalog store keyed by the credential
source kind (never the token value), the host and the SDK version.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import importlib.util
import logging
import os
import re
import sys
import time
from typing import Any

_logger = logging.getLogger(__name__)

COPILOT_HARNESS = "copilot"
LIST_MODELS_TIMEOUT_S = 20.0
# A failed listing is answered from memory for this long; a new credential kind probes at once.
FAILURE_RETRY_AFTER_S = 60.0
_recent_failures: dict[str, tuple[float, str | None]] = {}
# Copilot's own default: the service picks the model per request.
_COPILOT_DEFAULT_MODEL = "auto"
_LOGIN_HINT = "Run `copilot login` or provide a GitHub token with Copilot access."

_CREDENTIAL_LABELS = {
    "config-token": "the GitHub token from `omnigent setup`",
    "ambient-token": "the GitHub token from the environment or the gh CLI",
    "cli-login": "the `copilot login` session",
}
_HTTP_STATUS = re.compile(r'"status"\s*:\s*(40[13])')
_HTTP_BODY = re.compile(r'"body"\s*:\s*"([^"\\]*)')
_TOKEN_LIKE = re.compile(
    r"\b(?:gh[opsur]_|github_pat_)[A-Za-z0-9_]+|\bBearer\s+\S+", re.IGNORECASE
)
_MAX_DETAIL = 200


def _credential() -> tuple[str, str | None, str | None]:
    """Return ``(source kind, token, host)`` using the executor's resolution."""
    from omnigent.inner.copilot_executor import _ambient_github_token, _configured_github_host
    from omnigent.onboarding.copilot_auth import resolve_copilot_github_token

    host = _configured_github_host()
    stored = resolve_copilot_github_token()
    if stored:
        return "config-token", stored, host
    ambient = _ambient_github_token(host)
    if ambient:
        return "ambient-token", ambient, host
    return "cli-login", None, host


def _sdk_version() -> str:
    try:
        return importlib.metadata.version("github-copilot-sdk")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _rows(models: list[Any]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for model in models:
        model_id = getattr(model, "id", None)
        if not isinstance(model_id, str) or not model_id:
            continue
        name = getattr(model, "name", None)
        row: dict[str, object] = {
            "id": model_id,
            "model": model_id,
            "displayName": name or model_id,
        }
        # A session without a pinned model gets "auto"; the picker labels the default from this.
        if model_id == _COPILOT_DEFAULT_MODEL:
            row["isDefault"] = True
        # Per-model effort levels, in the shared native-catalog shape the picker reads.
        efforts = getattr(model, "supported_reasoning_efforts", None) or []
        supported = [effort for effort in efforts if isinstance(effort, str) and effort]
        if supported:
            row["supportedReasoningEfforts"] = [{"reasoningEffort": e} for e in supported]
        default_effort = getattr(model, "default_reasoning_effort", None)
        if isinstance(default_effort, str) and default_effort in supported:
            row["defaultReasoningEffort"] = default_effort
        rows.append(row)
    return rows


MISSING_SDK_REASON = (
    "Listing Copilot models needs the GitHub Copilot SDK on the host; "
    "install Omnigent with the 'copilot' extra."
)


async def _list_with_client(token: str | None, host: str | None) -> list[dict[str, object]]:
    from copilot import CopilotClient

    from omnigent.inner.copilot_executor import COPILOT_HOST_ENV_VAR, _safe_stop

    env = os.environ.copy()
    if host:
        env[COPILOT_HOST_ENV_VAR] = host
    else:
        env.pop(COPILOT_HOST_ENV_VAR, None)
    client = CopilotClient(github_token=token, log_level="error", env=env)
    try:
        await client.start()
        return _rows(await client.list_models())
    finally:
        await _safe_stop(client)


def _rejection(kind: str, exc: BaseException) -> str | None:
    """Return a user-facing reason when Copilot refused the credential (HTTP 401/403)."""
    text = str(exc)
    status = _HTTP_STATUS.search(text)
    if status is None:
        return None
    body = _HTTP_BODY.search(text)
    # The reason reaches the web UI: keep it short and never echo a token-like value.
    message = _TOKEN_LIKE.sub("[redacted]", body.group(1).strip())[:_MAX_DETAIL] if body else ""
    detail = f"HTTP {status.group(1)}" + (f": {message}" if message else "")
    label = _CREDENTIAL_LABELS.get(kind, "the GitHub credential")
    return f"GitHub Copilot rejected {label} ({detail}). {_LOGIN_HINT}"


async def copilot_model_listing() -> tuple[list[dict[str, object]] | None, str | None]:
    """Return ``(rows, None)``, or ``(None, reason)`` when the SDK is missing or Copilot
    refused the credential.

    Other failures return ``(None, None)``.
    """
    from omnigent.models import model_catalog_store

    # copilot-native runs on the CLI alone, so name the missing SDK instead of a bare failure.
    if "copilot" not in sys.modules and importlib.util.find_spec("copilot") is None:
        return None, MISSING_SDK_REASON
    kind = "unknown"
    fingerprint: str | None = None
    try:
        kind, token, host = _credential()
        fingerprint = model_catalog_store.fingerprint_of(
            COPILOT_HARNESS, kind, host, _sdk_version()
        )
        failure = _recent_failures.get(fingerprint)
        if failure is not None and time.monotonic() - failure[0] < FAILURE_RETRY_AFTER_S:
            return None, failure[1]

        async def resolve() -> list[dict[str, Any]] | None:
            rows = await asyncio.wait_for(
                _list_with_client(token, host), timeout=LIST_MODELS_TIMEOUT_S
            )
            return list(rows) if rows else None

        rows = await model_catalog_store.ensure_catalog(COPILOT_HARNESS, fingerprint, resolve)
    except Exception as exc:  # no list, never a crash
        reason = _rejection(kind, exc)
        if reason is not None:
            _logger.warning("Copilot model list unavailable: %s", reason)
        else:
            _logger.warning("Copilot model list unavailable", exc_info=True)
        if fingerprint is not None:
            # Each probe starts the Copilot CLI; don't repeat a failed one on every picker open.
            _recent_failures[fingerprint] = (time.monotonic(), reason)
        return None, reason
    if fingerprint is not None:
        _recent_failures.pop(fingerprint, None)
    return (list(rows) if rows else None), None

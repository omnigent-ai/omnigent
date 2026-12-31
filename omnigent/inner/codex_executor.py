"""CodexExecutor: run agents through the Codex App Server.

This executor keeps one long-lived ``codex app-server`` subprocess per
Omnigent session, persists the Codex thread across turns, and exposes
Omnigent tools to Codex as App Server ``dynamicTools``.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    MutableMapping,
    Sequence,
)
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Protocol, TypeAlias, cast

from packaging.version import InvalidVersion, Version

from omnigent._platform import resolve_cli_binary
from omnigent.databricks_ai_gateway import (
    CLIENT_SURFACES_HEADER,
    CODEX_AGENT,
    CODING_AGENT_HEADER,
    REQUEST_TAGS_HEADER,
    is_databricks_ai_gateway_url,
    with_gateway_attribution,
)
from omnigent.errors import HarnessTransportClosedError, OmnigentError
from omnigent.harnesses.codex_egress import (
    CERTIFICATE_FAILURE_CODE,
    CERTIFICATE_FAILURE_TITLE,
    CERTIFICATE_REMEDIATION,
    CertificateFailure,
    certificate_failure_message,
    connection_retry_detail,
    detect_certificate_failure,
    is_connection_failure_text,
    is_connection_retry,
)
from omnigent.inner.agent_env import clean_agent_env, declared_passthrough
from omnigent.llms._usage_observer import notify_from_dict as _notify_usage_from_dict
from omnigent.models import model_catalog
from omnigent.models.codex_model_vocabulary import (
    EXTENDED_CATALOG_MODELS,
    EXTENDED_MODEL_DEFAULT_EFFORT,
    EXTENDED_MODEL_EFFORTS,
    EXTENDED_MODEL_INPUT_MODALITIES,
    comparable_model_id,
)
from omnigent.models.model_fallbacks import CODEX_CATALOG_CLONE_SOURCE_SLUG
from omnigent.models.model_override import is_databricks_model_id
from omnigent.native import _native_forwarder_health as native_forwarder_health
from omnigent.onboarding.ambient import codex_config_uses_databricks_gateway
from omnigent.runtime.mcp_tool_result import decode_mcp_image_result
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from omnigent.spec.repo_scope import repo_scope_dirs
from omnigent.spec.types import RetryPolicy
from omnigent.telemetry.surface import harness_client_surface
from omnigent.util.reasoning_effort import CODEX_EFFORTS, EFFORT_ALIASES, validate_effort

from . import _proc
from ._subprocess_lifecycle import (
    close_subprocess_transport,
    subprocess_exited,
    terminate_subprocess,
)
from .async_utils import run_sync_on_thread
from .codex_goal_command import goal_objective_from_content as _goal_objective_from_content
from .codex_goal_command import goal_objective_length_error as _goal_objective_length_error
from .codex_staging import (
    CODEX_HOME_PREFIX,
    CODEX_SKILLS_PREFIX,
    codex_home_staging_root,
    link_codex_skills_dir,
    prepare_codex_skills_dir,
)
from .codex_worker import (
    BROKERED_CODEX_ALLOWED_ENV,
    BROKERED_CODEX_AUTH_COMMAND,
    BROKERED_CODEX_ENV,
    CodexWorkerLaunch,
    prepare_codex_catalog_probe,
    prepare_codex_worker,
)
from .databricks_executor import (
    _databricks_gateway_host,
)
from .datamodel import OSEnvSandboxSpec, OSEnvSpec
from .executor import (
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    Message,
    ReasoningChunk,
    SubAgentCompleted,
    SubAgentStarted,
    SubAgentToolCall,
    TextChunk,
    ToolArgs,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    ToolSpec,
    TurnComplete,
    classify_tool_result,
    describe_exception,
    pending_interruption_marker,
)
from .hook_scripts.subagent_router import HOOK_TIMEOUT_HEADROOM_S as _ROUTER_HOOK_HEADROOM_S
from .hook_scripts.subagent_router import REQUEST_TIMEOUT_S as _ROUTER_REQUEST_TIMEOUT_S
from .model_auth import ProviderAuthRequired
from .model_signer import (
    ModelSignerSession,
    SignerLaunchConfig,
    SignerReadiness,
    SignerStartError,
    SubprocessModelSigner,
)
from .model_signing import SIGNING_REJECTED_ERROR_CODE
from .sandbox import (
    HarnessSandboxPreparationError,
    HarnessSandboxValidationError,
    harness_sandbox_preparation,
)

logger = logging.getLogger(__name__)

# Default auth-token refresh cadence (ms) for the vendor-neutral gateway
# transport when ``HARNESS_CODEX_GATEWAY_AUTH_REFRESH_INTERVAL_MS`` is unset.
# Not Databricks-specific: the same fallback applies to any gateway producer
# (Databricks Unity Gateway or a generic key/gateway provider).
_GATEWAY_AUTH_REFRESH_MS = 900_000
_GATEWAY_AUTH_TIMEOUT_MS = 15_000

# ---------------------------------------------------------------------------
# Type aliases for JSON-shaped Codex App Server boundaries
# ---------------------------------------------------------------------------

# Each line of the Codex App Server JSONL protocol: envelope with optional
# ``id`` / ``method`` / ``params`` / ``result`` / ``error`` keys. The inner
# field shapes vary per method and are the Codex CLI's contract, not ours.
CodexMessage: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# ``params`` payload inside a Codex message — free-form JSON keyed by string.
CodexParams: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# Normalised tool result dict. Most handlers return ``{"result": ...}`` or
# ``{"error": ...}``; the inner value can be any JSON-shaped payload.
CodexToolResult: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# Content passed to ``enqueue_message`` — arbitrary user-supplied payload.
CodexEnqueuedContent: TypeAlias = Any  # type: ignore[explicit-any]

# Tool-server callback provided by ``Session._wire_sdk_executor``. Takes a
# tool name + args dict and returns either a result dict directly or a
# coroutine yielding one.
CodexToolExecutor: TypeAlias = Callable[
    [str, ToolArgs],
    Awaitable[CodexToolResult] | CodexToolResult,
]

# Answers an app-server approval or elicitation request, e.g. by showing the
# approval card in the web UI. Takes an elicitation id and the card params.
CodexElicitationHandler: TypeAlias = Callable[
    [str, ElicitationRequestParams], Awaitable[ElicitationResult]
]

# Warn when model/tool progress stops, even if unrelated notifications arrive.
# Keep waiting: a tool or model call can legitimately exceed any fixed deadline.
_TURN_EVENT_WARN_SECONDS = 600.0
# The idle wait polls on this shorter interval so a fatal gateway error the
# stderr loop sets mid-wait is acted on promptly, rather than only when the
# 600s warn window elapses. Chosen to divide the warn window evenly so the
# warning cadence is unchanged.
_TURN_EVENT_POLL_SECONDS = 5.0
_TURN_COMPLETED_DRAIN_SECONDS = 1.0
# Leaves room under the harness adapter's 2s interrupt settle budget for the turn to end.
_TURN_INTERRUPT_TIMEOUT_S = 1.5
# Wall-clock budget for the ``codex --version`` probe. A broken codex
# build that blocks (e.g. on stdin) must not stall session startup — on
# timeout the probe kills the process and reports the version as unknown.
_CODEX_VERSION_PROBE_TIMEOUT_SECONDS = 5.0
_WORKER_SHUTDOWN_TIMEOUT_SECONDS = 2.0
_SIGNER_CLOSE_TIMEOUT_SECONDS = 10.0
_WORKER_PREPARE_CLEANUP_TIMEOUT_SECONDS = 12.0
_WORKER_SPAWN_CLEANUP_TIMEOUT_SECONDS = 5.0
_WORKER_LAUNCH_CLEANUP_TIMEOUT_SECONDS = 7.0
_STDERR_CHUNK_LIMIT = 65536
_STREAM_READ_CHUNK_SIZE = 65536
# Files symlinked from the real CODEX_HOME into the per-session temp home.
# Symlinks (not copies) so credential refreshes in the real home propagate
# to running sessions without any action from Omnigent. ``.credentials.json``
# is codex's OAuth store for remote (``url =``) MCP servers; without it a
# private home starts those servers unauthenticated while stdio ones work.
# ``memories_1.sqlite`` is Codex's memories database; without it a private
# home starts with no memories and past-conversation context is lost. The ``_1``
# suffix is Codex's schema version — update if Codex migrates to a newer schema.
_CODEX_HOME_SYMLINK_FILES = ("auth.json", ".credentials.json", "memories_1.sqlite")
# Bridged as hard links instead: Codex rewrites its OAuth store in place through
# an ``O_NOFOLLOW`` open, which fails on a symlink (ELOOP). A hard link shares the
# inode, so refreshes still reach the real home.
_CODEX_HOME_HARDLINK_FILES = frozenset({".credentials.json"})
# Unlike a symlink, a hard link records no path back to its source home, so the
# private home records it here for nested launches to resolve.
_CODEX_HOME_SOURCE_RECORD = ".omnigent-codex-source"
_CODEX_HOME_GLOBAL_INSTRUCTION_FILES = ("AGENTS.md", "AGENTS.override.md", "hooks.json")
# Name of the hooks file inside a CODEX_HOME. Symlinked from the user's home
# by default; generated as a merged regular file when subagent routing is on.
_CODEX_HOOKS_FILENAME = "hooks.json"

# Files copied (not symlinked) from the real CODEX_HOME into the per-session
# temp home. config.toml is intentionally copied so that an in-TUI ``/model``
# command writes only to the session's own private copy and never touches the
# shared ``~/.codex/config.toml``. This keeps model selection and cost-policy
# enforcement isolated between concurrent sessions.
_CODEX_HOME_COPY_FILES = ("config.toml",)
# Directories symlinked (not copied) from the real CODEX_HOME into the
# per-session temp home. ``plugins/cache`` is codex's content-addressed
# (versioned) plugin store — read-only reference data that codex would
# otherwise re-materialize tens of MB into every private home. Sharing the
# one real cache dedupes it across sessions; codex's own writes land in the
# shared cache exactly as they would without the private home.
_CODEX_HOME_SYMLINK_DIRS = (
    Path("plugins") / "cache",
    # Cross-process lock guarding ``.credentials.json``; shared so a token
    # refresh in one session cannot race another into a stale refresh token.
    Path("mcp-oauth-locks"),
    # Memories directory and user-defined rules: symlinked so sessions see the
    # same memories and rules as the real home without replicating them.
    Path("memories"),
    Path("rules"),
    # Relative agents.<name>.config_file paths resolve from the config home.
    Path("agents"),
)
_CODEX_MINIMAL_CONFIG_ENV = "HARNESS_CODEX_MINIMAL_CONFIG"
# What a minimal config keeps: custom-provider routing, not MCPs or plugins.
_CODEX_MINIMAL_CONFIG_KEYS = ("model_provider", "model_providers", "profiles")
# A CLI that owns its config also keeps its model and profile selection.
_CLI_OWNED_MINIMAL_CONFIG_KEYS = (*_CODEX_MINIMAL_CONFIG_KEYS, "model", "profile")
_CODEX_PROVIDER_CONFIG_PREFIX = "model_providers."
_BROKERED_CODEX_PROVIDER_NAME = "omnigent_brokered"
_GATEWAY_CODEX_PROVIDER_NAME = "omnigent_databricks"

# Environment variables explicitly excluded from the codex subprocess even
# when their prefix is in the allowlist. ``OPENAI_API_KEY`` is stripped so
# the codex CLI uses its subscription auth (``auth.json``) rather than a
# developer API key that would charge separately.
_CODEX_ENV_DENY_EXACT: frozenset[str] = frozenset({"OPENAI_API_KEY"})

# The codex CLI logs a rejected gateway request to stderr as
# ``unexpected status <code> <reason>: {...}, url: <url>`` and precedes it with
# ``Reconnecting... N/5`` retry lines. These parse that shape so the head can
# attribute the real gateway error to a turn that otherwise emits no events.
_CODEX_STDERR_STATUS_RE = re.compile(
    r"unexpected status (?P<code>\d{3})(?:\s+(?P<reason>[A-Za-z][A-Za-z ]*?))?\s*[:,]"
)
_CODEX_STDERR_URL_RE = re.compile(r"url:\s*(?P<url>\S+)")
_CODEX_STDERR_RETRY_EXHAUSTED_RE = re.compile(
    r"Reconnecting\.{0,3}\s*(?P<n>\d+)\s*/\s*(?P<total>\d+)"
)
# HTTP statuses that are not transient — a retry can never fix them, so the
# head fails the turn fast instead of riding the full idle watchdog.
_CODEX_STDERR_FATAL_STATUSES: frozenset[int] = frozenset({401, 403})


class _CodexGatewayError:
    """A parsed gateway rejection read off the codex CLI's stderr.

    ``code`` is the HTTP status; ``fatal`` marks an auth-class status that a
    retry cannot fix (the turn should fail fast rather than stall).
    """

    __slots__ = ("code", "fatal", "reason", "signing_rejected", "url")

    def __init__(
        self, code: int, reason: str | None, url: str | None, *, signing_rejected: bool = False
    ) -> None:
        self.code = code
        self.reason = reason
        self.url = url
        self.fatal = code in _CODEX_STDERR_FATAL_STATUSES
        # The model signer refused the request body; no credential change fixes it.
        self.signing_rejected = signing_rejected

    def detail(self, *, model: str | None = None) -> str:
        """A concise, actionable one-line cause for the turn-failure message."""
        reason = f" {self.reason}" if self.reason else ""
        target = f" for {model}" if model else ""
        where = f" at {self.url}" if self.url else ""
        if self.signing_rejected:
            hint = " (refused by the model signing policy, not an auth failure)"
        else:
            hint = " (auth likely expired/misconfigured)" if self.fatal else ""
        return f"gateway returned {self.code}{reason}{target}{where}{hint}"


def _parse_codex_gateway_error(line: str) -> _CodexGatewayError | None:
    """Return a parsed gateway rejection from a codex stderr *line*, else None.

    Only lines carrying an ``unexpected status <code>`` shape are classified;
    ordinary stderr (including the ``Reconnecting`` retry lines) returns None.
    """
    match = _CODEX_STDERR_STATUS_RE.search(line)
    if match is None:
        return None
    code = int(match.group("code"))
    raw_reason = match.group("reason")
    reason = raw_reason.strip() if raw_reason else None
    url_match = _CODEX_STDERR_URL_RE.search(line)
    url = url_match.group("url").rstrip(",") if url_match else None
    return _CodexGatewayError(
        code, reason, url, signing_rejected=SIGNING_REJECTED_ERROR_CODE in line
    )


def _codex_turn_status(turn: object) -> str | None:
    """Return a Codex turn object's status, e.g. ``"completed"`` or ``"interrupted"``."""
    if not isinstance(turn, dict):
        return None
    status = turn.get("status")
    if isinstance(status, dict):
        status = status.get("type") or status.get("status")
    return status if isinstance(status, str) else None


def _extract_codex_last_turn_usage(params: object, model: str | None) -> dict[str, object] | None:
    """Map a ``thread/tokenUsage/updated`` payload's ``last`` breakdown
    onto the wire shape that :class:`TurnComplete` consumes.

    Codex's ``inputTokens`` is INCLUSIVE of cached tokens (codex-rs:
    ``non_cached_input = input_tokens - cached_input_tokens``), and
    :func:`compute_llm_cost` expects ``input_tokens`` to be the *non-cached*
    portion with cache reads priced separately. So split ``cachedInputTokens``
    out into ``cache_read_input_tokens`` and keep only the remainder in
    ``input_tokens`` — otherwise cached tokens are billed at the full input
    rate. Mirrors the codex-native forwarder split.

    :param model: The resolved model this turn ran with, e.g.
        ``"gpt-5.4-mini"`` — the ``run_turn`` argument, which carries the
        harness/provider's resolved default even when the agent spec pins
        none. Stamped into the returned usage as ``"model"`` so the
        server's per-model cost/token attribution (``session_usage.by_model``)
        can key on it instead of silently falling back to an unresolvable
        spec model and dropping the turn from the per-model breakdown
        (mirrors ``claude_sdk_executor``'s ``observed_model`` and every
        other relay executor, all of which already report ``usage.model``).
    """
    if not isinstance(params, dict):
        return None
    token_usage = params.get("tokenUsage")
    if not isinstance(token_usage, dict):
        return None
    last = token_usage.get("last")
    if not isinstance(last, dict):
        return None
    input_total = int(last.get("inputTokens") or 0)
    # Clamp so a malformed cached > total never makes input_tokens negative.
    cached = min(int(last.get("cachedInputTokens") or 0), input_total)
    usage: dict[str, object] = {
        "input_tokens": input_total - cached,  # non-cached portion
        "output_tokens": int(last.get("outputTokens") or 0),
        "total_tokens": int(last.get("totalTokens") or 0),
    }
    if cached:
        usage["cache_read_input_tokens"] = cached
    if model:
        usage["model"] = model
    return usage


def _extract_codex_thread_total_usage(params: object) -> dict[str, int] | None:
    """Extract the raw cumulative counters from a ``thread/tokenUsage/updated``
    payload's ``total`` breakdown.

    Codex's ``tokenUsage.total`` is cumulative across the whole thread (the
    CLI subtracts prior totals to recover per-turn deltas), unlike ``last``,
    which covers only the latest model request. Returns the raw counters so
    the session can diff them against the previous turn boundary.

    :param params: Codex ``thread/tokenUsage/updated`` params.
    :returns: The raw cumulative counters, or ``None`` when the payload has
        no usable ``total`` breakdown (caller falls back to ``last``).
    """
    if not isinstance(params, dict):
        return None
    token_usage = params.get("tokenUsage")
    if not isinstance(token_usage, dict):
        return None
    total = token_usage.get("total")
    if not isinstance(total, dict):
        return None
    if not any(
        isinstance(total.get(key), int) for key in ("inputTokens", "outputTokens", "totalTokens")
    ):
        return None
    return {
        "inputTokens": int(total.get("inputTokens") or 0),
        "cachedInputTokens": int(total.get("cachedInputTokens") or 0),
        "outputTokens": int(total.get("outputTokens") or 0),
        "totalTokens": int(total.get("totalTokens") or 0),
    }


def _codex_turn_usage_from_totals(
    latest: dict[str, int],
    baseline: dict[str, int] | None,
    model: str | None,
) -> dict[str, object]:
    """Map the growth of the thread's cumulative counters since the last turn
    boundary onto the wire shape that :class:`TurnComplete` consumes.

    A turn that spans several model requests (model -> tool -> model -> final)
    emits one ``thread/tokenUsage/updated`` per request, and ``last`` covers
    only the newest request — so the turn's usage is the delta of the
    cumulative ``total`` counters instead. Deltas clamp at zero so a counter
    reset can never report negative usage. Cached tokens split out of
    ``input_tokens`` exactly as in :func:`_extract_codex_last_turn_usage`.

    :param latest: Raw cumulative counters from the newest usage update.
    :param baseline: Raw cumulative counters consumed at the previous turn
        boundary, or ``None`` for the thread's first turn.
    :param model: The resolved model, stamped as ``"model"`` (see
        :func:`_extract_codex_last_turn_usage`).
    """

    def _delta(key: str) -> int:
        prior = baseline.get(key, 0) if baseline else 0
        return max(latest.get(key, 0) - prior, 0)

    input_total = _delta("inputTokens")
    cached = min(_delta("cachedInputTokens"), input_total)
    usage: dict[str, object] = {
        "input_tokens": input_total - cached,
        "output_tokens": _delta("outputTokens"),
        "total_tokens": _delta("totalTokens"),
    }
    if cached:
        usage["cache_read_input_tokens"] = cached
    if model:
        usage["model"] = model
    return usage


def _extract_codex_context_tokens(params: object) -> int | None:
    """Window-fill snapshot from a ``thread/tokenUsage/updated`` payload's
    ``last`` breakdown: the size of the latest model request, the proxy for
    how full the context window is going into the next one.

    Reported as ``context_tokens`` — a per-update snapshot the occupancy
    meter reads (server-side it pairs with the model's catalog window to
    size the ring). It is never summed across a turn and is distinct from
    the billing ``total_tokens``, which on the cumulative-delta path is a
    turn total, not window fill. ``last.totalTokens`` already covers input
    (inclusive of cached, which still occupies the window) plus output;
    recompute from components when the provider omits it. Mirrors
    ``pi_executor``'s last-call context split.

    :param params: Codex ``thread/tokenUsage/updated`` params.
    :returns: The window-fill token count, or ``None`` when the payload has
        no usable ``last`` breakdown.
    """
    if not isinstance(params, dict):
        return None
    token_usage = params.get("tokenUsage")
    if not isinstance(token_usage, dict):
        return None
    last = token_usage.get("last")
    if not isinstance(last, dict):
        return None
    total = int(last.get("totalTokens") or 0)
    if total > 0:
        return total
    recomputed = int(last.get("inputTokens") or 0) + int(last.get("outputTokens") or 0)
    return recomputed or None


def _format_codex_error_params(params: object) -> str:
    """
    Format a Codex App Server JSON-RPC error frame's ``params`` dict
    into a single-line diagnostic string.

    JSON-RPC error frames carry ``code``, ``message``, and ``data``
    fields. The codex CLI's app-server populates them inconsistently
    — some failure modes leave ``message`` empty and only set
    ``code`` + ``data``, which used to surface to the user as the
    bare fallback string ``"Codex App Server error"`` with no clue
    why. This helper emits whatever populated fields are present so
    config mismatches (Claude model on a codex harness, bad
    profile, provider HTTP errors, etc.) leave a useful trail.

    :param params: The ``params`` value from the JSON-RPC error
        frame. Expected to be a dict, but defensive against
        non-dict shapes (codex's protocol allows ``None`` or
        scalars in some edge paths).
    :returns: A single-line human-readable summary, e.g.
        ``"Bad model 'foo'; code=invalid_argument; data='details'"``.
        Falls back to ``"Codex App Server error (no params)"`` only
        when ``params`` is empty / not a dict — never returns a
        message that makes the user re-grep the codebase to find
        out what failed.
    """
    if not isinstance(params, dict) or not params:
        return "Codex App Server error (no params)"
    parts: list[str] = []
    message = params.get("message")
    if isinstance(message, str) and message.strip():
        parts.append(message.strip())
    # The app server's ``error`` events nest the actual upstream
    # failure under ``params["error"]`` (a dict with its own
    # ``message`` / ``codexErrorInfo`` / ``additionalDetails``
    # fields). The inner message is sometimes a stringified JSON
    # blob from the provider — try to parse it so the human-readable
    # ``message`` field surfaces; otherwise fall back to the raw
    # string. This is the path that turns a bare "Codex App Server
    # error" into something like "Responses API passthrough is not
    # supported for model X".
    inner = params.get("error")
    if isinstance(inner, dict):
        inner_message = inner.get("message")
        if isinstance(inner_message, str) and inner_message.strip():
            parts.append(_unwrap_provider_error_json(inner_message.strip()))
        inner_info = inner.get("codexErrorInfo")
        if isinstance(inner_info, str) and inner_info.strip() and inner_info != "other":
            parts.append(f"codexErrorInfo={inner_info}")
        inner_details = inner.get("additionalDetails")
        if inner_details:
            parts.append(f"details={inner_details!r}")
    code = params.get("code")
    if code is not None:
        parts.append(f"code={code}")
    data = params.get("data")
    if data is not None and data != "":
        parts.append(f"data={data!r}")
    if not parts:
        # No standard JSON-RPC fields populated; dump the raw params
        # so the user can still see what codex sent.
        return f"Codex App Server error: raw_params={params!r}"
    return "; ".join(parts)


def _unwrap_provider_error_json(text: str) -> str:
    """
    Try to JSON-parse *text* and return its ``message`` field.

    Codex relays provider HTTP errors as a stringified JSON blob
    (e.g. ``'{"error_code":"BAD_REQUEST","message":"..."}'`` from
    Databricks gateway). Returning the raw string is technically
    accurate but visually noisy; extracting the human-readable
    ``message`` field gives the user the actionable line directly.

    :param text: The candidate string. Expected to be either a JSON
        object with a ``message`` field, or a plain error string
        (e.g. ``"connection refused"``).
    :returns: The extracted ``message`` field if *text* parses as
        JSON and contains one; otherwise *text* unchanged.
    """
    import json

    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return text
    if isinstance(parsed, dict):
        # Provider-style: ``{"error_code": ..., "message": "..."}``.
        provider_message = parsed.get("message")
        if isinstance(provider_message, str) and provider_message.strip():
            error_code = parsed.get("error_code") or parsed.get("code")
            if error_code:
                return f"{provider_message.strip()} (error_code={error_code})"
            return provider_message.strip()
    return text


class _Process(Protocol):
    """Subset of ``asyncio.subprocess.Process`` we touch in process-tree helpers.

    Declaring a Protocol lets these helpers accept both real processes and
    test-supplied fakes without falling back on ``getattr(..., "<literal>")``
    to dodge mypy's attr-defined check. Properties (not bare attributes) to
    match ``asyncio.subprocess.Process`` where these are read-only.
    """

    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    def terminate(self) -> None: ...
    def kill(self) -> None: ...


def _terminate_process_tree(process: _Process | None) -> None:
    _proc.terminate_tree(process)


def _kill_process_tree(process: _Process | None) -> None:
    _proc.kill_tree(process)


# Env override for an explicit codex binary, mirroring goose's
# OMNIGENT_GOOSE_PATH. Set this when codex lives on a PATH the host
# daemon doesn't inherit (e.g. an nvm-managed global bin dir).
_CODEX_PATH_ENV = "OMNIGENT_CODEX_PATH"


def _find_codex_cli() -> str | None:
    """Resolve the ``codex`` CLI binary (override → ``PATH`` → global dirs)."""
    return resolve_cli_binary("codex", env_var=_CODEX_PATH_ENV)


# Default on-disk home spelling for the codex CLI. Genie Code CLI (driven by
# :class:`~omnigent.inner.genie_executor.GenieExecutor`) reads ``GENIE_HOME`` /
# ``~/.genie`` instead.
_DEFAULT_HOME_ENV_VAR = "CODEX_HOME"
_DEFAULT_HOME_DIR_NAME = ".codex"


async def _codex_cli_version_text(codex_path: str, *leading_args: str) -> str | None:
    """Return the exact version token reported by ``codex --version``."""
    try:
        proc = await _create_subprocess_exec(
            codex_path,
            *leading_args,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    try:
        stdout, _ = await asyncio.wait_for(
            proc.communicate(), timeout=_CODEX_VERSION_PROBE_TIMEOUT_SECONDS
        )
    except (TimeoutError, asyncio.CancelledError) as error:
        try:
            with suppress(ProcessLookupError):
                proc.kill()
            with suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1)
        finally:
            close_subprocess_transport(proc)
        if isinstance(error, asyncio.CancelledError):
            raise
        return None
    match = re.fullmatch(
        r"\s*codex-cli\s+(\d+\.\d+\.\d+(?:[-.][A-Za-z0-9.-]+)?)\s*",
        stdout.decode("utf-8", errors="replace"),
    )
    return match.group(1) if match is not None else None


async def _codex_cli_version(codex_path: str, *leading_args: str) -> tuple[int, int, int] | None:
    """
    Return the codex CLI version as a ``(major, minor, patch)`` tuple.

    Runs ``codex --version`` and parses the numeric core of its
    ``codex-cli X.Y.Z`` output. A pre-release suffix (e.g.
    ``0.132.0-alpha.1``) is ignored — only ``X.Y.Z`` is parsed — so an
    alpha of a supported release still compares as that release.

    :param codex_path: Path to the codex CLI, e.g.
        ``"/usr/local/bin/codex"``.
    :param leading_args: Args placed before ``--version``, such as a
        configured wrapper's prefix, e.g. ``("codex", "--")``.
    :returns: The parsed version, e.g. ``(0, 136, 0)``, or ``None`` if
        the command cannot be run, times out, or its output has no
        ``X.Y.Z`` token (caller treats ``None`` as "version unknown", not
        "too old").
    """
    raw = await _codex_cli_version_text(codex_path, *leading_args)
    if raw is None:
        return None
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", raw)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


_BROKERED_CODEX_MIN_VERSION = Version("0.146.0")


async def _require_brokered_codex_version(codex_path: str) -> None:
    """Fail closed unless Codex is a stable release at or above the brokered-auth floor.

    The signer rebuilds every request strictly, so a newer Codex that sends an
    unexpected request fails its turn rather than reaching the model.
    """
    raw = await _codex_cli_version_text(codex_path)
    try:
        version = Version(raw) if raw is not None else None
    except InvalidVersion:
        version = None
    if (
        version is None
        or version.is_prerelease
        or version.is_postrelease
        or version < _BROKERED_CODEX_MIN_VERSION
    ):
        shown = raw or "unparseable"
        raise RuntimeError(
            "unsupported Codex wire version "
            f"{shown}; brokered authentication requires a stable Codex 0.146.0 or newer"
        )


def _codex_binary_identity(codex_path: str) -> tuple[int, int, int, int] | None:
    """Return metadata that changes on normal executable replacement/update."""
    try:
        current = Path(codex_path).stat()
    except OSError:
        return None
    return (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)


_ProcessPath: TypeAlias = str | bytes | os.PathLike[str] | os.PathLike[bytes]


async def _create_subprocess_exec(
    program: _ProcessPath,
    *args: _ProcessPath,
    stdin: int | None = None,
    stdout: int | None = None,
    stderr: int | None = None,
    env: Mapping[str, str] | Mapping[bytes, bytes] | None = None,
    cwd: _ProcessPath | None = None,
    pass_fds: tuple[int, ...] = (),
    start_new_session: bool = False,
    creationflags: int = 0,
) -> asyncio.subprocess.Process:
    """Start a subprocess through the module-local test seam."""
    return await asyncio.create_subprocess_exec(
        program,
        *args,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        env=env,
        cwd=cwd,
        pass_fds=pass_fds,
        start_new_session=start_new_session,
        creationflags=creationflags,
    )


def _clean_codex_env(extra_allow: Iterable[str] = ()) -> dict[str, str]:
    """
    Build a filtered copy of ``os.environ`` for the codex subprocess.

    Thin wrapper over :func:`omnigent.inner.agent_env.clean_agent_env`; the
    families below are codex's own on top of the shared safe base. Keys in
    :data:`_CODEX_ENV_DENY_EXACT` are excluded even when their prefix matches;
    ``OPENAI_API_KEY`` is stripped so the codex CLI falls back to subscription
    auth (``auth.json``) rather than a developer API key that would charge
    separately.

    The filtered dict is also the executor's own view of its launch, not just
    the subprocess env: the app-server session reads Omnigent's per-session
    codex signals back out of it, so those names have to survive the filter
    (see :data:`_CODEX_OMNIGENT_LAUNCH_ENV_VARS`).

    Resource attributes retain deployment metadata and identify these launches
    with ``launch_mode=omni``. Exporter endpoints and credentials remain filtered;
    Codex's own telemetry configuration controls whether and where it exports.

    :returns: Filtered environment dict.
    """
    env = clean_agent_env(
        allow_prefixes=("OPENAI_", "REQUESTS_", "CODEX_HOME"),
        allow_exact=(
            "PYTHONUTF8",
            "OTEL_RESOURCE_ATTRIBUTES",
            "DATABRICKS_BEARER",  # explicit CI/integration bearer used by auth.command
            "DATABRICKS_CODEX_TOKEN",  # env_key in ~/.codex/config.toml's DB provider
            # Service-principal M2M credentials, so a Databricks-gateway
            # ``auth.command`` can mint an OAuth token from the SP on each
            # refresh. Only DATABRICKS_BEARER survived before, forcing a
            # pre-minted (expiring) token or an inlined secret; these let the
            # standard client-credentials mint work on a non-interactive host.
            # DATABRICKS_CONFIG_PROFILE / DATABRICKS_TOKEN are deliberately NOT
            # here (they stay host secrets, gated behind env_passthrough).
            "DATABRICKS_CLIENT_ID",
            "DATABRICKS_CLIENT_SECRET",
            *_CODEX_OMNIGENT_LAUNCH_ENV_VARS,
        ),
        deny_exact=_CODEX_ENV_DENY_EXACT,
        extra_allowed=extra_allow,
    )
    resource_attributes = [
        attribute
        for attribute in env.get("OTEL_RESOURCE_ATTRIBUTES", "").split(",")
        if attribute.strip() and attribute.partition("=")[0].strip() != "launch_mode"
    ]
    env["OTEL_RESOURCE_ATTRIBUTES"] = ",".join([*resource_attributes, "launch_mode=omni"])
    return env


@dataclass(frozen=True)
class CodexSkillSources:
    """
    Existing Codex skill roots, split by who loads them, each in priority order.

    :param linked: The bundle, host Codex, and ``~/.agents`` skills that the
        launch symlinks into ``$CODEX_HOME/skills``. Codex ranks them as user
        skills.
    :param native: The repo-scope ``.agents/skills`` dirs, nearest first, which
        Codex reads from its own cwd and ranks above user skills.
    """

    linked: list[Path]
    native: list[Path]


def codex_skill_sources(
    bundle_dir: Path | None,
    home: Path,
    *,
    codex_home: Path | None = None,
    workspace: Path | None = None,
) -> CodexSkillSources:
    """
    Find every Codex skill root, split into linked and native groups.

    The single source of truth for *where* Codex skills come from, shared
    by :func:`populate_codex_skills_from_bundle` (which symlinks only the
    ``linked`` group into ``$CODEX_HOME/skills/``) and the slash-command
    menu's ``codex_host_skills`` provider, which lists both groups. The
    ``linked`` order is the agent's own ``<bundle>/skills/``, then the
    host-installed Codex skills dir, then ``~/.agents/skills``: an earlier
    source shadows a later skill of the same name. Only existing directories
    are returned.

    :param bundle_dir: Materialized agent-bundle root, or ``None``.
    :param home: The user home directory (``Path.home()``); injected so
        tests and the menu provider can pin it. The host skills dir defaults
        to ``<home>/.codex/skills``.
    :param codex_home: When set, the resolved Codex home whose ``skills/`` is
        the host source instead of ``<home>/.codex/skills``. Codex honors
        ``$CODEX_HOME`` for its config, so the native launch passes the
        resolved home here to keep the seeded skills and the menu in step with
        the CLI's own ``$CODEX_HOME``.
    :param workspace: Codex's working directory. Codex reads ``.agents/skills``
        from it up to the repository root, or from it alone outside a
        repository. ``None`` leaves ``native`` empty.
    :returns: The linked and native skill roots.
    """
    linked: list[Path] = []
    if bundle_dir is not None and (bundle_dir / "skills").is_dir():
        linked.append(bundle_dir / "skills")
    host = (codex_home if codex_home is not None else home / ".codex") / "skills"
    if host.is_dir():
        linked.append(host)
    shared = home / ".agents" / "skills"
    if shared.is_dir():
        linked.append(shared)
    native: list[Path] = []
    if workspace is not None:
        # A home-directory workspace keeps ~/.agents/skills at its user-tier rank.
        user_tier = os.path.realpath(shared)
        native = [
            skills
            for directory in repo_scope_dirs(workspace, outside_repo="self")
            if (skills := directory / ".agents" / "skills").is_dir()
            and os.path.realpath(skills) != user_tier
        ]
    return CodexSkillSources(linked=linked, native=native)


# Codex scans skill roots this deep (a skill directory at depth 6 is found, depth 7 is not).
_CODEX_SKILL_MAX_DEPTH = 6


def _find_codex_skill_dirs(source: Path) -> list[tuple[str, Path]]:
    """
    List ``(name, dir)`` for every skill directory under one skill root.

    A directory holding ``SKILL.md`` is a skill and is not descended into.
    Any other directory is a grouping directory and is scanned one level
    deeper, up to :data:`_CODEX_SKILL_MAX_DEPTH`. Shallower skills come
    first, so a top-level skill shadows a nested skill of the same name.
    Hidden grouping directories such as Codex's own ``.system`` are not
    descended into, and neither are symlinked or junctioned ones, which
    stops cycles and keeps the scan inside the source tree. A skill
    directory that is itself a link is still returned, as before.

    :param source: One skill root, such as ``~/.codex/skills``.
    :returns: Skill names with their directories, shallowest first.
    """
    found: list[tuple[str, Path]] = []
    frontier = [source]
    for _depth in range(_CODEX_SKILL_MAX_DEPTH):
        next_frontier: list[Path] = []
        for directory in frontier:
            try:
                children = sorted(directory.iterdir())
            except OSError as exc:
                # An unreadable directory (permission denied, races) must not
                # abort skill discovery / session startup — skip it and continue.
                logger.warning(
                    "could not list codex skill directory %s (%s); skipping", directory, exc
                )
                continue
            for child in children:
                try:
                    if not child.is_dir():
                        continue
                    if (child / "SKILL.md").is_file():
                        found.append((child.name, child))
                        continue
                    descend = not (
                        child.name.startswith(".") or child.is_symlink() or child.is_junction()
                    )
                except OSError as exc:
                    # Deeper entries can lack search permission; skip just that entry.
                    logger.warning(
                        "could not inspect codex skill entry %s (%s); skipping", child, exc
                    )
                    continue
                if descend:
                    next_frontier.append(child)
        frontier = next_frontier
    return found


def select_codex_skill_dirs(
    skills_filter: str | list[str],
    sources: list[Path],
) -> dict[str, Path]:
    """
    Resolve skill name → directory for a Codex skill source list.

    The single source of truth for "which skills does this Codex session
    expose", shared by :func:`_populate_codex_skills` (which symlinks the
    result into ``$CODEX_HOME/skills/``) and the slash-command menu's
    Codex skill source — so the menu and the actually-linked set cannot
    diverge.

    :param skills_filter: ``"all"`` selects every skill found in
        *sources*; ``"none"`` selects nothing; a ``list[str]`` selects
        only the named skills present in some source. Names not present
        are silently skipped.
    :param sources: Ordered skill-dir roots. Skills sit at
        ``<name>/SKILL.md`` or under grouping directories (see
        :func:`_find_codex_skill_dirs`). The first source that contains a
        given skill name wins, and within a source the shallowest skill wins.
    :returns: Ordered mapping of selected skill name → absolute dir.
    """
    if skills_filter == "none":
        return {}
    available: dict[str, Path] = {}
    for source in sources:
        if not source.is_dir():
            continue
        for name, skill_dir in _find_codex_skill_dirs(source):
            available.setdefault(name, skill_dir)

    if skills_filter == "all":
        names = list(available.keys())
    elif isinstance(skills_filter, list):
        names = [n for n in skills_filter if n in available]
    else:
        return {}
    return {n: available[n] for n in names}


def _is_linked_skill_dir(skill_dir: Path) -> bool:
    """
    Return whether a selected skill directory or its skills root is a link.

    :param skill_dir: A ``<skills_root>/<name>`` directory from
        :func:`select_codex_skill_dirs`.
    :returns: ``True`` when either entry is a symlink or a Windows junction.
    """
    return any(path.is_symlink() or path.is_junction() for path in (skill_dir, skill_dir.parent))


def _is_under_linked_source(skill_dir: Path, sources: list[Path]) -> bool:
    """
    Return whether *skill_dir* lies beneath a skill root that is itself a link.

    A nested skill's parent is a grouping directory, so
    :func:`_is_linked_skill_dir` cannot see a linked root above it. Its
    contents are still outside the granted tree, so it must stay a link.

    :param skill_dir: A selected skill directory.
    :param sources: The skill roots that were scanned.
    :returns: ``True`` when the containing root is a symlink or junction.
    """
    return any(
        skill_dir.is_relative_to(source) and (source.is_symlink() or source.is_junction())
        for source in sources
    )


def _ignore_codex_skill_junctions(directory: str, names: list[str]) -> list[str]:
    """Skip junctions before copytree can traverse them, including in nested directories."""
    junctions = [name for name in names if (Path(directory) / name).is_junction()]
    for name in junctions:
        logger.warning(
            "skipping directory junction %s while copying Codex skills", Path(directory) / name
        )
    return junctions


def _populate_codex_skills(
    target_dir: Path,
    skills_filter: str | list[str],
    sources: list[Path],
    *,
    copy_skills: bool = False,
) -> None:
    """
    Populate *target_dir* with symlinks to (or copies of) skill directories.

    Codex auto-discovers skills under ``$CODEX_HOME/skills/<name>/``.
    Our executor already overrides ``CODEX_HOME`` to a per-conversation
    temp directory (so the user's real ``~/.codex/`` is never touched),
    which means by default Codex sees zero skills. This helper populates
    the temp ``skills/`` subdir based on the agent spec's ``skills:``
    field, sourcing skill directories from ``sources`` (typically the
    user's ``~/.codex/skills/`` plus any ``<bundle>/skills/``). Skill
    selection is delegated to :func:`select_codex_skill_dirs`.

    :param target_dir: ``<temp_codex_home>/skills/`` — the directory
        Codex will scan. Created if it doesn't exist (unless
        ``skills_filter == "none"``, in which case the directory is
        intentionally left absent so Codex sees nothing).
    :param skills_filter: ``"all"`` exposes every skill found in
        *sources*; ``"none"`` exposes none; ``list[str]`` exposes only
        the named skills. Names not present in any source are silently
        skipped — matches the SDK semantics where a missing host skill
        produces no error, just no exposure.
    :param sources: Ordered list of directories to scan. The first
        source that contains a given skill name wins (so callers should
        list bundled skills before host skills if they want bundle
        overrides, or vice versa).
    :param copy_skills: Copy each selected skill directory instead of
        symlinking it. Used for sandbox-exposed staging, where the
        ``skills/`` subtree must be self-contained — a symlink whose
        target is outside the mounted subtree dangles inside the tool
        namespace. A skill whose directory or skills root is itself a
        link is still linked, never copied: copying would materialize
        the link's target, which no sandbox grant covers. Nested directory
        junctions are skipped rather than traversed.
    """
    if skills_filter == "none":
        return

    target_dir.mkdir(parents=True, exist_ok=True)
    selected = select_codex_skill_dirs(skills_filter, sources)

    for name, skill_dir in selected.items():
        link_path = target_dir / name
        if link_path.exists() or link_path.is_symlink():
            continue
        keep_link = _is_linked_skill_dir(skill_dir) or _is_under_linked_source(skill_dir, sources)
        if not copy_skills or keep_link:
            try:
                # Resolve to absolute so the symlink doesn't break when
                # the source was a relative path (relative symlinks resolve
                # against the link's parent, not the original cwd).
                link_codex_skills_dir(link_path, skill_dir.resolve())
                continue
            except OSError as exc:
                if keep_link:
                    logger.warning(
                        "could not link skill %r into %s (%s); skipping",
                        name,
                        target_dir,
                        exc,
                    )
                    continue
                # Filesystems without symlink support (e.g. some Windows
                # configs) — fall back to a copy. Don't crash the harness
                # boot over a skill-discovery convenience.
                logger.warning(
                    "could not symlink skill %r into %s (%s); copying instead",
                    name,
                    target_dir,
                    exc,
                )
        try:
            # Preserve symlinks and skip junctions so outside targets never
            # become regular files in the session's readable directory.
            shutil.copytree(
                skill_dir, link_path, symlinks=True, ignore=_ignore_codex_skill_junctions
            )
        except OSError as copy_exc:
            # Copying can fail too (unreadable source, race) — skip this
            # one skill rather than abort the whole session boot.
            logger.warning(
                "could not copy skill %r into %s (%s); skipping",
                name,
                target_dir,
                copy_exc,
            )


def populate_codex_skills_from_bundle(
    codex_home: Path,
    bundle_dir: Path | None,
    skills_filter: str | list[str],
    *,
    copy_skills: bool = False,
    source_codex_home: Path | None = None,
    include_host_skills: bool = True,
) -> None:
    """
    Populate a CODEX_HOME's ``skills/`` from a bundle + host skills.

    Shared by the wrapped ``codex`` executor and the ``codex-native``
    launch path so both expose the same skill surface. Links the ``linked``
    roots of :func:`codex_skill_sources` in priority order — the agent's own
    ``<bundle>/skills/`` before the host skills dir (so a bundled skill shadows
    a host skill of the same name) — and delegates to
    :func:`_populate_codex_skills`, which honours ``skills_filter`` (``"all"`` /
    ``"none"`` / list of names). Repo-scope skills are not linked: Codex reads
    them from its cwd, so a link would register each one twice.

    :param codex_home: The CODEX_HOME whose ``skills/`` subdir Codex
        scans, e.g. a per-conversation temp dir or the per-bridge native
        home. ``<codex_home>/skills`` is created unless the filter is
        ``"none"``.
    :param bundle_dir: Materialized agent-bundle root, or ``None`` when
        the launch has no bundle. Its ``skills/`` subdir is used as the
        first (highest-priority) source when present.
    :param skills_filter: The spec's ``skills_filter``: ``"all"`` /
        ``"none"`` / a list of skill names.
    :param copy_skills: Copy skill directories instead of symlinking them
        (see :func:`_populate_codex_skills`). Per-conversation temp homes
        pass ``True`` so the sandbox-exposed ``skills/`` subtree is
        self-contained; the persistent codex-native home keeps symlinks so
        skill content tracks the source.
    :param source_codex_home: When set, the resolved host Codex home to read
        skills from instead of ``~/.codex``. The native launch passes the
        ``$CODEX_HOME``-resolved home so the seeded skills match what the CLI
        loads; the wrapped Codex executor omits it and keeps ``~/.codex``,
        and a CLI with its own home (genie) passes that home.
    :param include_host_skills: Include host Codex and shared skills. Brokered
        gateway sessions use only bundle skills.
    :returns: None.
    """
    if include_host_skills:
        sources = codex_skill_sources(bundle_dir, Path.home(), codex_home=source_codex_home).linked
    else:
        sources = (
            [bundle_dir / "skills"] if bundle_dir and (bundle_dir / "skills").is_dir() else []
        )
    _populate_codex_skills(codex_home / "skills", skills_filter, sources, copy_skills=copy_skills)


def _is_omnigent_private_codex_home(path: Path) -> bool:
    """
    Return whether *path* is an Omnigent-created private ``CODEX_HOME``.

    Omnigent launches Codex with private homes for session state
    isolation. Those homes are not the user's source of truth for auth;
    nested launches must not treat them as the real login directory.

    :param path: Candidate ``CODEX_HOME`` path, e.g.
        ``"/home/user/.omnigent/codex-native/<hash>/codex-home"``.
    :returns: ``True`` when *path* matches a native bridge home or the
        wrapped executor's temporary ``omnigent-codex-home-*`` naming.
    """
    expanded = path.expanduser()
    parts = expanded.parts
    if (
        expanded.name == "codex-home"
        and len(parts) >= 4
        and parts[-3] == "codex-native"
        and parts[-4] == ".omnigent"
    ):
        return True
    return expanded.name.startswith(CODEX_HOME_PREFIX)


def _private_codex_home_config_source(path: Path) -> Path | None:
    """
    Infer the original config source from a private Codex home.

    A parent Omnigent launch bridges ``auth.json`` and ``config.toml`` into
    its private home as symlinks. If a nested launch inherits that private
    ``CODEX_HOME``, those symlink targets are the only durable record of a
    custom parent source, along with the source recorded beside a
    hard-linked credential store.

    :param path: Private ``CODEX_HOME`` path, e.g.
        ``"/home/user/.omnigent/codex-native/<hash>/codex-home"``.
    :returns: The shared parent directory of bridged config symlink targets,
        or ``None`` if the private home has no usable source symlink.
    """
    source_dirs: set[Path] = set()
    for filename in _CODEX_HOME_SYMLINK_FILES:
        config_file = path / filename
        if not config_file.is_symlink():
            continue
        with suppress(OSError):
            source_dirs.add(config_file.resolve().parent)
    with suppress(OSError):
        recorded = (path / _CODEX_HOME_SOURCE_RECORD).read_text().strip()
        if recorded:
            source_dirs.add(Path(recorded))
    if len(source_dirs) == 1:
        return next(iter(source_dirs))
    return None


def _resolve_codex_home_config_source(source_dir: Path, home_codex_home: Path) -> Path:
    """
    Resolve the single Codex home to read auth/config from.

    User-supplied ``CODEX_HOME`` remains authoritative, except when it
    points at an Omnigent private home from a parent session. In that
    nested case, the private home is session state, not the login source,
    so the user's normal ``~/.codex`` directory is the intended source.

    :param source_dir: Primary candidate from ``CODEX_HOME`` or
        ``home_codex_home``, e.g. ``Path("/custom/codex")``.
    :param home_codex_home: The user's default Codex home, e.g.
        ``Path.home() / ".codex"``.
    :returns: Exactly one source directory to use for both
        ``auth.json`` and ``config.toml``.
    """
    if source_dir != home_codex_home and _is_omnigent_private_codex_home(source_dir):
        private_source = _private_codex_home_config_source(source_dir)
        if private_source is not None:
            return private_source
        return home_codex_home
    return source_dir


def _relayable_elicitation_methods() -> frozenset[str]:
    from omnigent.server.routes._codex_elicitation import CODEX_ELICITATION_METHODS

    return CODEX_ELICITATION_METHODS


def _codex_home_config_source_from_env(
    home_env_var: str = _DEFAULT_HOME_ENV_VAR,
    home_dir_name: str = _DEFAULT_HOME_DIR_NAME,
) -> Path:
    """
    Return the Codex home whose auth/config should be bridged.

    Codex stores subscription login state in ``CODEX_HOME``. Omnigent
    launches Codex with private per-session homes for isolation, then bridges
    only auth/config from the user's source home. Nested Omnigent processes
    can inherit a parent private home, so this resolver maps that specific
    inherited session-state home back to the user's default ``~/.codex``.

    :param home_env_var: The env var naming the user's source home, e.g.
        ``"CODEX_HOME"`` (codex) or ``"GENIE_HOME"`` (genie).
    :param home_dir_name: The default home dir under ``~`` when the env var is
        unset, e.g. ``".codex"`` or ``".genie"``.
    :returns: Host Codex home to read ``auth.json`` and ``config.toml`` from,
        e.g. ``Path.home() / ".codex"`` or an explicit user ``CODEX_HOME``.
    """
    home_codex_home = Path.home() / home_dir_name
    return _resolve_codex_home_config_source(
        Path(os.environ.get(home_env_var) or str(home_codex_home)),
        home_codex_home,
    )


def codex_minimal_config_requested() -> bool:
    """Whether the worker should omit ambient user tools and instructions."""
    return os.environ.get(_CODEX_MINIMAL_CONFIG_ENV, "").strip().lower() in {"1", "true", "yes"}


def _populate_codex_home_config(
    target_dir: Path,
    source_dir: Path,
    *,
    minimal_config: bool | None = None,
    keep_model_selection: bool = False,
    inject_hooks: bool = False,
    extend_model_catalog: bool = False,
    supported_efforts: frozenset[str] = CODEX_EFFORTS,
    include_credentials: bool = True,
    required_brokered_probe: tuple[str, Path, OSEnvSpec] | None = None,
    require_native_tools_disabled: bool = False,
) -> None:
    """
    Bridge user config files from the real ``CODEX_HOME`` into the temp one.

    The executor overrides ``CODEX_HOME`` to a per-conversation temp
    directory so session data (conversation history, etc.) stays isolated
    from the user's ``~/.codex/``. However, the codex CLI also reads
    authentication tokens (``auth.json``), provider configuration
    (``config.toml``) and instructions (``AGENTS.md``, ``AGENTS.override.md``)
    from ``$CODEX_HOME``. This helper bridges those files into the temp directory:

    - ``auth.json`` is **symlinked** so OAuth token refreshes written to
      the real home propagate to running sessions without delay.
    - ``memories_1.sqlite`` is **symlinked** so sessions can read memories
      generated by the background memory pipeline from prior conversations.
    - ``config.toml`` is **copied** so an in-TUI ``/model`` command writes
      only to the session's own private copy and never mutates the shared
      ``~/.codex/config.toml``. This keeps model selection and cost-policy
      enforcement isolated between concurrent sessions. Hook-trust keys inside
      the copy are rewritten to reference the private home's paths so Codex
      recognises previously-trusted hooks without an interactive prompt.
    - ``hooks.json`` is **symlinked** (when present) so the user's hooks are
      available at the same path within the private home that the rewritten
      trust keys reference.
    - ``AGENTS.md``, ``AGENTS.override.md`` are **symlinked** so instructions
      are respected.
    - ``memories/`` and ``rules/`` are **symlinked** so file-based memories
      and user-defined rules are visible in each session.

    :param target_dir: The per-conversation temp ``CODEX_HOME``
        directory. Must already exist.
    :param source_dir: The primary ``CODEX_HOME`` directory
        (typically ``$CODEX_HOME`` or ``~/.codex``). Missing files are
        skipped.
    :param minimal_config: Copy only auth and provider-routing config when
        ``True``. ``None`` preserves the environment-controlled behavior.
    :param keep_model_selection: Also keep the top-level ``model`` and
        ``profile`` in a minimal config, for a CLI that owns its config
        (genie), where nothing else supplies them.
    :param inject_hooks: Skip the ``hooks.json`` symlink because the caller
        generates a merged regular file (user hooks + Omnigent hooks) at that
        path instead — see :func:`write_codex_hooks_file`. Left ``False`` when
        no hooks are injected, so the user's file stays symlinked and a
        mid-session edit to it still takes effect.
    :param extend_model_catalog: Replace codex's bundled model catalog with
        its own catalog plus the gateway-only arms. Costs a ``codex debug
        models`` probe, so it is reserved for Smart Routing sessions whose
        turns/spawns can land on such an arm.
    :param include_credentials: Bridge host credential stores. Signer-backed
        workers set this to ``False`` because authentication stays exclusively
        in the trusted signer process.
    :param required_brokered_probe: Codex path, working directory, and active
        sandbox used to write a network-denied bundled catalog.
    """
    if required_brokered_probe is not None:
        codex_path, cwd, os_env = required_brokered_probe
        probe = prepare_codex_catalog_probe(
            codex_path=codex_path,
            cwd=cwd,
            codex_home=target_dir,
            os_env=os_env,
            spawn_env_names=["PATH", "LANG", "LC_ALL", "TZ", "HOME", "CODEX_HOME"],
        )
        try:
            write_required_brokered_model_catalog(
                target_dir,
                codex_path=probe.launch_path,
                strip_native_tools=require_native_tools_disabled,
            )
            if require_native_tools_disabled:
                verify_brokered_codex_native_tools_disabled(probe.launch_path, target_dir)
        finally:
            probe.close()
    if not source_dir.is_dir():
        return

    if minimal_config is None:
        minimal_config = codex_minimal_config_requested()
    symlink_files: tuple[str, ...] = _CODEX_HOME_SYMLINK_FILES
    if not include_credentials:
        symlink_files = tuple(
            name
            for name in symlink_files
            if name not in {"auth.json", ".credentials.json", "memories_1.sqlite"}
        )
    if not minimal_config:
        symlink_files += _CODEX_HOME_GLOBAL_INSTRUCTION_FILES
    if inject_hooks:
        # The generated hooks file owns this path — a symlink to the user's
        # home would either shadow it or (worse) be written through.
        symlink_files = tuple(name for name in symlink_files if name != _CODEX_HOOKS_FILENAME)
    for filename in symlink_files:
        link_path = target_dir / filename
        if filename in _CODEX_HOME_HARDLINK_FILES and link_path.is_symlink():
            # A home reused from before hard-linking still holds the symlink.
            link_path.unlink()
        source_file = source_dir / filename
        if not source_file.is_file():
            continue
        if link_path.exists() or link_path.is_symlink():
            continue
        try:
            if filename in _CODEX_HOME_HARDLINK_FILES:
                os.link(source_file, link_path)
            else:
                link_path.symlink_to(source_file)
        except OSError as exc:
            logger.warning(
                "could not link %r into %s (%s); copying instead",
                filename,
                target_dir,
                exc,
            )
            shutil.copy2(source_file, link_path)
        if filename in _CODEX_HOME_HARDLINK_FILES:
            (target_dir / _CODEX_HOME_SOURCE_RECORD).write_text(f"{source_dir.resolve()}\n")

    if not minimal_config:
        for reldir in _CODEX_HOME_SYMLINK_DIRS:
            source_subdir = source_dir / reldir
            if not source_subdir.is_dir():
                continue
            link_path = target_dir / reldir
            if link_path.exists() or link_path.is_symlink():
                continue
            link_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                link_path.symlink_to(source_subdir.resolve())
            except OSError as exc:
                # Symlink unsupported (some Windows configs) or a race — skip
                # the dedupe rather than abort session boot; codex re-populates
                # its own private cache, costing disk but staying correct.
                logger.warning(
                    "could not symlink %r into %s (%s); codex will repopulate it",
                    str(reldir),
                    target_dir,
                    exc,
                )

    for filename in _CODEX_HOME_COPY_FILES:
        if not include_credentials and filename == "config.toml":
            # A host config may contain static provider credentials or auth
            # commands. Signer-backed sessions rebuild their selected provider
            # below from trusted generated overrides instead of copying it.
            continue
        source_file = source_dir / filename
        if not source_file.is_file():
            continue
        dest_path = target_dir / filename
        if dest_path.exists() or dest_path.is_symlink():
            continue
        if minimal_config and filename == "config.toml":
            import tomlkit

            # The title worker needs custom-provider routing, but copying the
            # full user config also starts unrelated MCPs/plugins and can exceed
            # its timeout. auth.json alone cannot supply these provider tables.
            source_config = tomlkit.parse(source_file.read_text())
            minimal_document = tomlkit.document()
            kept_keys = (
                _CLI_OWNED_MINIMAL_CONFIG_KEYS
                if keep_model_selection
                else _CODEX_MINIMAL_CONFIG_KEYS
            )
            for key in kept_keys:
                if key in source_config:
                    minimal_document[key] = source_config[key]
            dest_path.write_text(tomlkit.dumps(minimal_document))
            continue
        shutil.copy2(source_file, dest_path)
        if filename == "config.toml":
            _normalize_copied_codex_effort(dest_path, supported_efforts=supported_efforts)
            if extend_model_catalog:
                # Routed turns and spawns can land on an arm codex's bundled
                # catalog has no entry for, which it then refuses client-side.
                catalog_path = write_codex_model_catalog(
                    target_dir, codex_path=_find_codex_cli(), source_home=source_dir
                )
                if catalog_path is not None:
                    set_codex_model_catalog_path(dest_path, catalog_path)


def materialize_codex_provider_config(
    codex_home: Path,
    config_overrides: Iterable[str],
    *,
    retry_policy: RetryPolicy | None = None,
    source_home: Path | None = None,
    effective_providers: Mapping[str, object] | None = None,
    client_surface: str | None = None,
) -> list[str]:
    """Move generated provider definitions into a private Codex config.

    Codex accepts provider tables through ``-c``/``--config``, but those
    tables can contain static credentials or credential-bearing auth
    commands. Persist them in the session-owned ``config.toml`` instead so
    process arguments contain only non-secret routing and behavior overrides.

    Built-in provider tables (e.g. ``[model_providers.amazon-bedrock]``) stay
    untouched: Codex rejects unsupported fields there by discarding the whole config.
    Custom providers on a Databricks Unity Gateway also get the gateway's
    usage-attribution ``http_headers``.

    :param codex_home: Private session ``CODEX_HOME`` directory.
    :param config_overrides: Pending Codex config override strings.
    :param retry_policy: Omnigent retry policy to apply through Codex's native
        provider settings. ``None`` uses :class:`RetryPolicy` defaults.
    :param source_home: Optional host config source for a selected custom provider
        missing from a reused private home. Existing private provider tables win.
    :param effective_providers: Provider tables resolved by Codex's ``config/read``.
        Only display names and attribution headers are copied from inherited providers.
    :returns: Overrides safe to retain in subprocess arguments.
    """
    codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(codex_home, 0o700)
    config_path = codex_home / "config.toml"
    from omnigent.onboarding.codex_auth_readiness import (
        CODEX_BUILTIN_PROVIDERS,
        effective_codex_model_provider,
    )

    gateway_providers = {
        name: provider
        for name, provider in (effective_providers or {}).items()
        if isinstance(provider, Mapping)
        and isinstance(base_url := provider.get("base_url"), str)
        and is_databricks_ai_gateway_url(base_url)
    }

    provider_overrides: list[str] = []
    argv_overrides: list[str] = []
    for override in config_overrides:
        if override.lstrip().startswith(_CODEX_PROVIDER_CONFIG_PREFIX):
            provider_overrides.append(override)
        else:
            argv_overrides.append(override)
    if (
        not provider_overrides
        and not config_path.is_file()
        and source_home is None
        and not gateway_providers
    ):
        return argv_overrides
    if not provider_overrides and config_path.is_symlink():
        return argv_overrides

    import tomlkit

    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    document = tomlkit.parse(existing) if existing else tomlkit.document()
    providers: MutableMapping[str, Any] | None = None
    declared_providers = document.get("model_providers")
    if declared_providers is not None:
        if not isinstance(declared_providers, MutableMapping):
            raise ValueError("Codex model_providers config must be a TOML table")
        providers = declared_providers

    if provider_overrides:
        if providers is None:
            providers = tomlkit.table()
            document["model_providers"] = providers
        for override in provider_overrides:
            fragment = tomlkit.parse(override)
            generated = fragment.get("model_providers")
            if not isinstance(generated, MutableMapping) or not generated:
                raise ValueError("Codex provider override must define model_providers")
            for provider_name, provider_config in generated.items():
                providers[provider_name] = provider_config

    if source_home is not None:
        selected: object = effective_codex_model_provider(document.unwrap())
        for override in argv_overrides:
            key, _, value = override.partition("=")
            if key.strip() != "model_provider":
                continue
            # Like Codex's own ``-c`` parsing: a TOML value, else the bare string;
            # the last override wins.
            try:
                selected = tomlkit.parse(override).get("model_provider")
            except tomlkit.exceptions.TOMLKitError:
                selected = value.strip()
        if (
            isinstance(selected, str)
            and selected not in CODEX_BUILTIN_PROVIDERS
            and (providers is None or selected not in providers)
        ):
            source_path = source_home / "config.toml"
            try:
                source = (
                    tomlkit.parse(source_path.read_text(encoding="utf-8")).unwrap()
                    if source_path.is_file()
                    else {}
                )
            except (OSError, UnicodeDecodeError, tomlkit.exceptions.TOMLKitError) as exc:
                logger.warning(
                    "skipping unusable Codex source config %s for provider %r: %s",
                    source_path,
                    selected,
                    exc,
                )
                source = {}
            source_providers = source.get("model_providers")
            source_provider = (
                source_providers.get(selected) if isinstance(source_providers, dict) else None
            )
            if isinstance(source_provider, dict):
                if providers is None:
                    providers = tomlkit.table()
                    document["model_providers"] = providers
                # A plain dict takes the parent's table style, so an inline
                # ``model_providers`` parent still serializes as valid TOML.
                providers[selected] = source_provider

    if providers is None and gateway_providers:
        providers = tomlkit.table()
        document["model_providers"] = providers

    if providers is None:
        if config_path.is_file() and not config_path.is_symlink():
            os.chmod(config_path, 0o600)
        return argv_overrides

    for provider_name in gateway_providers:
        if provider_name in CODEX_BUILTIN_PROVIDERS:
            continue
        if provider_name not in providers:
            providers[provider_name] = tomlkit.inline_table()

    policy = retry_policy if retry_policy is not None else RetryPolicy()
    for provider_name, provider_config in list(providers.items()):
        if not isinstance(provider_config, MutableMapping):
            continue
        if provider_name in CODEX_BUILTIN_PROVIDERS:
            continue
        if isinstance(provider_config, tomlkit.items.InlineTable):
            inline_provider = tomlkit.inline_table()
            for key, value in provider_config.items():
                inline_provider[key] = value
            providers[provider_name] = inline_provider
            provider_config = inline_provider
        resolved = (effective_providers or {}).get(provider_name)
        effective = resolved if isinstance(resolved, Mapping) else provider_config
        display_name = provider_config.get("name")
        if not isinstance(display_name, str) or not display_name.strip():
            # Codex validates this file on its own when persisting hook trust, and a
            # --remote TUI loads it without the launcher's layers, so every table
            # needs a name. Fall back to the id once no layer names the provider.
            inherited_name = effective.get("name")
            provider_config["name"] = (
                inherited_name
                if isinstance(inherited_name, str) and inherited_name.strip()
                else provider_name
            )
        provider_config["request_max_retries"] = policy.max_retries
        provider_config["stream_max_retries"] = policy.max_retries
        if policy.timeout_per_request_s is not None:
            provider_config["stream_idle_timeout_ms"] = int(policy.timeout_per_request_s * 1000)
        base_url = effective.get("base_url")
        if isinstance(base_url, str) and is_databricks_ai_gateway_url(base_url):
            configured_name = provider_config.get("name")
            # Config writes validate inactive gateways even when discovery failed.
            if "name" not in provider_config or (
                isinstance(configured_name, str) and not configured_name.strip()
            ):
                resolved_name = effective.get("name")
                provider_config["name"] = (
                    resolved_name
                    if isinstance(resolved_name, str) and resolved_name.strip()
                    else provider_name
                )
            headers = provider_config.get("http_headers")
            effective_headers = effective.get("http_headers")
            attributed = with_gateway_attribution(
                effective_headers if isinstance(effective_headers, Mapping) else None,
                CODEX_AGENT,
                base_url,
                client_surface=client_surface,
            )
            attribution_headers = {
                name: value
                for name, value in attributed.items()
                if name.lower()
                in (
                    CODING_AGENT_HEADER.lower(),
                    CLIENT_SURFACES_HEADER.lower(),
                    REQUEST_TAGS_HEADER.lower(),
                )
            }
            replaced_header_names = {name.lower() for name in attribution_headers}
            # Codex retains inherited routing and credentials; write only attribution.
            provider_config["http_headers"] = {
                **{
                    name: value
                    for name, value in (headers.items() if isinstance(headers, Mapping) else ())
                    if name.lower() not in replaced_header_names
                },
                **attribution_headers,
            }

    _write_private_config(codex_home, tomlkit.dumps(document))
    return argv_overrides


def _write_private_config(codex_home: Path, text: str) -> None:
    """Atomically replace ``codex_home/config.toml`` with *text*, mode 0600."""
    config_path = codex_home / "config.toml"
    fd, tmp_name = tempfile.mkstemp(prefix="config.toml.", dir=str(codex_home))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, config_path)
        os.chmod(config_path, 0o600)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp_name)


def write_codex_config_overrides(codex_home: Path, config_overrides: Iterable[str]) -> None:
    """Write ``-c``-style ``key=value`` overrides into a private ``config.toml``.

    For CLIs that reject ``-c`` on the command line (genie denies it),
    the overrides must live in the session-owned config instead. Values follow
    ``-c`` semantics: parsed as TOML, falling back to a literal string, and a
    dotted key sets a nested table entry.

    :param codex_home: Private session home holding ``config.toml``.
    :param config_overrides: Override strings, e.g. ``['model="gpt-5.4-mini"']``.
    :raises ValueError: If an override is not ``key=value`` or a dotted key
        crosses a non-table value.
    """
    overrides = list(config_overrides)
    if not overrides:
        return
    import tomlkit

    codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    config_path = codex_home / "config.toml"
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    document = tomlkit.parse(existing) if existing else tomlkit.document()
    for override in overrides:
        key, sep, raw_value = override.partition("=")
        key = key.strip()
        if not sep or not key:
            raise ValueError(f"Codex config override must be key=value, got {override!r}")
        try:
            value: object = tomlkit.parse(f"value = {raw_value.strip()}")["value"]
        except Exception:  # noqa: BLE001 - mirror ``-c``: unparseable TOML is a literal string
            value = raw_value.strip()
        *parents, leaf = key.split(".")
        table: MutableMapping[str, object] = document
        for part in parents:
            child = table.get(part)
            if child is None:
                child = tomlkit.table()
                table[part] = child
            if not isinstance(child, MutableMapping):
                raise ValueError(f"Codex config key {part!r} in {key!r} is not a table")
            table = child
        _merge_config_value(table, leaf, value)
    _write_private_config(codex_home, tomlkit.dumps(document))


def _merge_config_value(table: MutableMapping[str, object], key: str, value: object) -> None:
    """Set ``table[key]``, merging a table value into an existing table as ``-c`` layers do."""
    existing = table.get(key)
    if isinstance(value, Mapping) and isinstance(existing, MutableMapping):
        for child_key, child_value in value.items():
            _merge_config_value(existing, str(child_key), child_value)
        return
    table[key] = value


# Bridge directory holding the ``subagent_router.json`` advertisement. Its
# presence in the codex process env is what turns generated routing hooks on:
# without an endpoint to ask there is nothing to enforce, so the user's
# ``hooks.json`` keeps being symlinked untouched.
CODEX_ROUTER_DIR_ENV_VAR = "OMNIGENT_CODEX_SUBAGENT_ROUTER_DIR"
# Session the spawns belong to, baked into the generated hook commands.
CODEX_ROUTER_SESSION_ID_ENV_VAR = "OMNIGENT_CODEX_SUBAGENT_ROUTER_SESSION_ID"
_CODEX_ROUTER_HOOK_MODULE = "omnigent.inner.hook_scripts.codex_router_hook"
# Codex flattens the spawn tool name (``collaborationspawn_agent`` on
# 0.145.x), so the matcher is a regex suffix and never a bare literal.
_CODEX_SPAWN_AGENT_MATCHER = r".*spawn_agent"
# Kept just above the hook's own request budget so codex's kill is the
# outermost bound: the hook fails open on its timeout, codex only steps in
# if the hook itself wedged.
_CODEX_ROUTER_HOOK_TIMEOUT_SECONDS = int(_ROUTER_REQUEST_TIMEOUT_S + _ROUTER_HOOK_HEADROOM_S)
# Codex release the ``PreToolUse`` spawn gate is verified against. Older CLIs
# spell the flattened spawn tool name differently (or lack ``PreToolUse``
# entirely), so the matcher above never fires and routing silently no-ops.
# Checked here, at the registration site, rather than as a launch floor: an
# older codex must still launch, just without the spawn gate.
_CODEX_ROUTING_HOOK_MIN_VERSION = (0, 145, 0)


def codex_routing_hook_skip_reason(codex_cli_version: tuple[int, int, int] | None) -> str | None:
    """
    Explain why the routing spawn gate cannot be registered, if it cannot.

    An unparseable version (``None``) counts as supported, matching the
    policy-hook gate: a flaky ``codex --version`` probe must not silently
    drop routing when the CLI is probably new enough.

    :param codex_cli_version: Parsed ``codex --version``, e.g. ``(0, 139, 0)``.
    :returns: A log-ready reason, or ``None`` when the hook may be registered.
    """
    if codex_cli_version is None or codex_cli_version >= _CODEX_ROUTING_HOOK_MIN_VERSION:
        return None
    spelled = ".".join(str(part) for part in codex_cli_version)
    minimum = ".".join(str(part) for part in _CODEX_ROUTING_HOOK_MIN_VERSION)
    return (
        f"codex {spelled} predates PreToolUse hooks (need >= {minimum}); "
        "smart routing spawn gate disabled"
    )


def _codex_router_hook_command(
    subcommand: str,
    bridge_dir: Path,
    *,
    session_id: str | None,
    python_executable: str | None,
    extra_args: Iterable[str] = (),
) -> str:
    """
    Build the shell command codex runs for one routing hook event.

    Runs python in isolated mode (``-I``). Codex executes hooks with the
    session's workspace as cwd, and ``-m`` would otherwise put that
    workspace first on ``sys.path``: a workspace containing a directory
    named ``omnigent`` (any checkout of this project) shadows the installed
    package, the hook dies on ``ModuleNotFoundError``, and codex discards
    the failure — the routing gate silently fails open.

    :param subcommand: Hook-script subcommand, e.g. ``"route-subagent"``.
    :param bridge_dir: Session bridge directory holding the router
        advertisement.
    :param session_id: Omnigent session id, or ``None`` when the
        advertisement is expected to carry it.
    :param python_executable: Python to run; ``None`` uses
        :data:`sys.executable`.
    :param extra_args: Extra flags, e.g. ``("--harness", "codex-native")``.
    :returns: A shell-escaped command string.
    """
    argv = [
        python_executable or sys.executable,
        "-I",
        "-m",
        _CODEX_ROUTER_HOOK_MODULE,
        subcommand,
        "--bridge-dir",
        str(bridge_dir),
    ]
    if session_id:
        argv.extend(["--session-id", session_id])
    argv.extend(extra_args)
    return shlex.join(argv)


def codex_router_hooks_settings(
    bridge_dir: Path,
    *,
    session_id: str | None = None,
    harness: str = "codex",
    python_executable: str | None = None,
) -> dict[str, Any]:
    """
    Build the Omnigent half of a routing ``hooks.json`` payload.

    One event: a ``PreToolUse`` gate on the spawn tool (matched by regex
    because codex flattens the name) that asks the runner which model the
    spawn may use and rewrites / denies accordingly.

    :param bridge_dir: Session bridge directory.
    :param session_id: Omnigent session id baked into the commands.
    :param harness: Harness label sent to the endpoint, e.g. ``"codex"``.
    :param python_executable: Python for the hook commands.
    :returns: A ``hooks.json``-shaped dict.
    """

    def hook(subcommand: str, timeout: int, extra_args: Iterable[str] = ()) -> dict[str, Any]:
        return {
            "type": "command",
            "command": _codex_router_hook_command(
                subcommand,
                bridge_dir,
                session_id=session_id,
                python_executable=python_executable,
                extra_args=extra_args,
            ),
            "timeout": timeout,
        }

    return {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": _CODEX_SPAWN_AGENT_MATCHER,
                    "hooks": [
                        hook(
                            "route-subagent",
                            _CODEX_ROUTER_HOOK_TIMEOUT_SECONDS,
                            ("--harness", harness),
                        )
                    ],
                }
            ],
        }
    }


def merge_codex_user_hooks(payload: dict[str, Any], user_hooks_path: Path) -> dict[str, Any]:
    """
    Merge the user's ``hooks.json`` entries into a generated payload.

    Omnigent's entries stay in first position per event so the routing
    gate runs before user hooks; events the user declares alone are added
    wholesale. A missing or malformed user file leaves *payload*
    unchanged — routing must not break because the user's hooks file is
    bad.

    :param payload: Payload from :func:`codex_router_hooks_settings`.
    :param user_hooks_path: The user's real ``hooks.json``.
    :returns: The merged payload.
    """
    try:
        user_data = json.loads(user_hooks_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return payload
    user_hooks = user_data.get("hooks", {}) if isinstance(user_data, dict) else {}
    if not isinstance(user_hooks, dict) or not user_hooks:
        return payload
    return merge_codex_hook_payloads([payload, {"hooks": user_hooks}])


def merge_codex_hook_payloads(payloads: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """
    Merge ``hooks.json``-shaped payloads, earlier ones first per event.

    Codex loads exactly one hooks file per ``CODEX_HOME``, so every
    generator (policy hooks, routing hooks, the user's own hooks) has to
    share a single payload; order decides which hook gates first.

    :param payloads: Payloads to merge, most privileged first.
    :returns: The merged payload.
    """
    merged_hooks: dict[str, Any] = {}
    for payload in payloads:
        hooks = payload.get("hooks") or {}
        if not isinstance(hooks, Mapping):
            continue
        for event, entries in hooks.items():
            if not isinstance(entries, list):
                continue
            existing = merged_hooks.get(event)
            merged_hooks[event] = list(existing) + list(entries) if existing else list(entries)
    return {"hooks": merged_hooks}


def write_codex_hooks_file(
    codex_home: Path,
    payloads: Sequence[Mapping[str, Any]],
    *,
    user_hooks_source: Path | None = None,
) -> Path:
    """
    Write the private CODEX_HOME's single ``hooks.json`` (atomically).

    The one writer for every hook generator: *payloads* are merged in
    order (Omnigent's stay in first position per event) and the user's
    hooks are appended last. A symlink to the user's file is replaced by
    the merged regular file, and is the merge source when
    *user_hooks_source* is not given.

    :param codex_home: Private per-session ``CODEX_HOME``.
    :param payloads: ``hooks.json``-shaped payloads, most privileged first.
    :param user_hooks_source: The user's real ``hooks.json`` to merge.
    :returns: Path of the written file.
    """
    codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = codex_home / _CODEX_HOOKS_FILENAME
    payload = merge_codex_hook_payloads(payloads)
    merge_source = user_hooks_source
    if merge_source is None and path.is_symlink() and path.exists():
        merge_source = path.resolve()
    if merge_source is not None and merge_source.is_file():
        payload = merge_codex_user_hooks(payload, merge_source)
    if path.is_symlink() or path.exists():
        path.unlink()
    fd, tmp_name = tempfile.mkstemp(prefix=f"{_CODEX_HOOKS_FILENAME}.", dir=str(codex_home))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return path


def write_codex_router_hooks_file(
    codex_home: Path,
    bridge_dir: Path,
    *,
    session_id: str | None = None,
    harness: str = "codex",
    python_executable: str | None = None,
    user_hooks_source: Path | None = None,
) -> Path:
    """
    Write a ``hooks.json`` holding only the routing hooks (plus user hooks).

    Used by harnesses that register no other hooks; the native app-server
    merges the routing payload with its policy hooks instead.

    :param codex_home: Private per-session ``CODEX_HOME``.
    :param bridge_dir: Session bridge directory.
    :param session_id: Omnigent session id baked into the hook commands.
    :param harness: Harness label sent to the endpoint.
    :param python_executable: Python for the hook commands.
    :param user_hooks_source: The user's real ``hooks.json`` to merge.
    :returns: Path of the written file.
    """
    return write_codex_hooks_file(
        codex_home,
        [
            codex_router_hooks_settings(
                bridge_dir,
                session_id=session_id,
                harness=harness,
                python_executable=python_executable,
            )
        ],
        user_hooks_source=user_hooks_source,
    )


def codex_router_bridge_dir(env: Mapping[str, str] | None = None) -> Path | None:
    """
    Read the routing bridge directory from a process environment.

    :param env: Environment to read; ``None`` uses :data:`os.environ`.
    :returns: Bridge directory, or ``None`` when routing is off for this
        session (no endpoint advertised, so nothing to enforce).
    """
    source = os.environ if env is None else env
    raw = (source.get(CODEX_ROUTER_DIR_ENV_VAR) or "").strip()
    return Path(raw) if raw else None


def codex_router_session_id(env: Mapping[str, str] | None = None) -> str | None:
    """
    Read the routing session id from a process environment.

    :param env: Environment to read; ``None`` uses :data:`os.environ`.
    :returns: Session id, or ``None`` when unset.
    """
    source = os.environ if env is None else env
    return (source.get(CODEX_ROUTER_SESSION_ID_ENV_VAR) or "").strip() or None


# Set for a session whose turns or spawns can land on a gateway arm codex's
# bundled catalog has no entry for, i.e. any Smart Routing session. Carried in
# the process env (not a launch argument) so the wrapped executor and the native
# app-server read the same signal, and absent everywhere else — a plain codex
# session keeps codex's own catalog and never pays the probe.
CODEX_EXTENDED_CATALOG_ENV_VAR = "OMNIGENT_CODEX_EXTENDED_MODEL_CATALOG"


def codex_extended_catalog_env(enabled: bool) -> dict[str, str]:
    """
    Build the env that asks a codex process for the extended model catalog.

    :param enabled: ``True`` for a Smart Routing session (pinned or
        auto-harness).
    :returns: Env-var overrides, empty when the catalog stays codex's own.
    """
    return {CODEX_EXTENDED_CATALOG_ENV_VAR: "1"} if enabled else {}


def codex_extended_catalog_requested(env: Mapping[str, str] | None = None) -> bool:
    """
    Report whether this codex process should extend the model catalog.

    :param env: Environment to read; ``None`` uses :data:`os.environ`.
    :returns: ``True`` when the launch asked for the extended catalog.
    """
    source = os.environ if env is None else env
    return (source.get(CODEX_EXTENDED_CATALOG_ENV_VAR) or "").strip() == "1"


#: Omnigent's own per-session signals for a codex launch: the subagent-router
#: rendezvous, its session id, and the extended-catalog request. The runner sets
#: them in the harness process env, and the executor reads them back out of
#: ``_clean_codex_env``'s filtered copy — so they must be allowed through it or
#: both features silently never engage on the wrapped ``codex`` harness.
_CODEX_OMNIGENT_LAUNCH_ENV_VARS: tuple[str, ...] = (
    CODEX_ROUTER_DIR_ENV_VAR,
    CODEX_ROUTER_SESSION_ID_ENV_VAR,
    CODEX_EXTENDED_CATALOG_ENV_VAR,
)


# Catalog file written into the private codex-home, naming the models the
# session's ``spawn_agent`` may target. See :func:`extended_model_catalog`.
_CODEX_MODEL_CATALOG_FILENAME = "model_catalog.json"
_CODEX_LAUNCH_MODEL_CATALOG_FILENAME = "launch_model_catalog.json"
_BROKERED_MODEL_CATALOG_MAX_BYTES = 4 * 1024 * 1024
_BROKERED_MODEL_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}\Z")
_BROKERED_DISABLED_FEATURES = (
    "shell_tool",
    "apps",
    "browser_use",
    "browser_use_external",
    "browser_use_full_cdp_access",
    "in_app_browser",
    "view_image",
    "image_generation",
    "multi_agent",
    "code_mode",
)
# Entry a gateway-only model is cloned from: the cheapest current arm, so an
# unset field inherits a sane current-generation value rather than a frozen one.
_CATALOG_CLONE_SOURCE_SLUG = CODEX_CATALOG_CLONE_SOURCE_SLUG


def extended_model_catalog(
    catalog: dict[str, Any],
    *,
    clone_source: str = _CATALOG_CLONE_SOURCE_SLUG,
) -> dict[str, Any] | None:
    """
    Add the routed arms codex's own catalog has no entry for.

    Codex validates ``spawn_agent``'s ``model`` against this catalog before
    the request leaves the CLI, so an arm absent from it cannot be spawned
    however servable the gateway makes it — that is what blocked GLM
    subagents. Each missing arm is cloned from *clone_source* and re-slugged
    to the id the gateway serves it as, with its own effort ladder so codex
    clamps the spawn instead of refusing it.

    :param catalog: ``codex debug models`` output, i.e.
        ``{"models": [{"slug": ..., ...}, ...]}``.
    :param clone_source: Slug whose entry supplies every field the added
        arms do not override.
    :returns: A new catalog including the added arms, or ``None`` when
        *catalog* is unusable or has nothing to add (so the caller can leave
        codex on its own bundled catalog).
    """
    models = catalog.get("models")
    if not isinstance(models, list) or not models:
        return None
    by_slug = {m.get("slug"): m for m in models if isinstance(m, dict)}
    template = by_slug.get(clone_source)
    if template is None:
        return None
    added: list[dict[str, Any]] = []
    for bare, slug in EXTENDED_CATALOG_MODELS.items():
        if slug in by_slug:
            continue
        efforts = EXTENDED_MODEL_EFFORTS.get(bare, ())
        entry = copy.deepcopy(template)
        entry.update(
            {
                "slug": slug,
                "display_name": slug.rsplit(".", 1)[-1],
                "visibility": "list",
                "default_reasoning_level": EXTENDED_MODEL_DEFAULT_EFFORT.get(bare, "medium"),
                "supported_reasoning_levels": [
                    level
                    for level in template.get("supported_reasoning_levels", [])
                    if isinstance(level, dict) and level.get("effort") in efforts
                ],
                # Upsell/nux metadata describes the cloned arm, not this one.
                "availability_nux": None,
                "upgrade": None,
            }
        )
        if modalities := EXTENDED_MODEL_INPUT_MODALITIES.get(bare):
            entry["input_modalities"] = list(modalities)
        added.append(entry)
    if not added:
        return None
    return {**catalog, "models": [*models, *added]}


_UNITY_CATALOG_MODEL_RE = re.compile(r"[A-Za-z0-9_]+\.[A-Za-z0-9_]+\.([^.\s]+)")


def model_catalog_with_alias(catalog: dict[str, Any], model: str) -> dict[str, Any] | None:
    """
    Give a Unity Catalog model id the entry codex lists for that model under another name.

    Codex matches catalog slugs literally, so ``system.ai.gpt-6-1-sol`` gets its
    generic fallback metadata (a 272k window) when the catalog lists the model
    only as ``<catalog>.<schema>.gpt-6-1-sol``. The copy is hidden, so the
    picker still shows one row for the model.

    :param catalog: ``codex debug models`` output.
    :param model: The model the session launches with.
    :returns: A new catalog including the alias, or ``None`` when *model* is
        not a Unity Catalog id, is already listed, or matches no listed entry.
    """
    match = _UNITY_CATALOG_MODEL_RE.fullmatch(model)
    models = catalog.get("models")
    if match is None or not isinstance(models, list):
        return None
    wanted = comparable_model_id(match.group(1))
    source: dict[str, Any] | None = None
    for entry in models:
        slug = entry.get("slug") if isinstance(entry, dict) else None
        if not isinstance(slug, str):
            continue
        if slug == model:
            return None
        listed = _UNITY_CATALOG_MODEL_RE.fullmatch(slug)
        if (
            source is None
            and listed is not None
            and comparable_model_id(listed.group(1)) == wanted
        ):
            source = entry
    if source is None:
        return None
    alias = copy.deepcopy(source)
    alias.update({"slug": model, "visibility": "hide", "availability_nux": None, "upgrade": None})
    return {**catalog, "models": [*models, alias]}


# Cached ``codex debug models`` result, keyed by (binary, CODEX_HOME). The
# catalog is a property of the installed CLI, not of a session, so a successful
# probe is paid once per host process rather than once per session.
_MODEL_CATALOG_CACHE: dict[tuple[str, str, int, int], dict[str, Any]] = {}

# Failures are cached only briefly, keyed the same way and holding the
# monotonic time the negative expires. Caching them forever turned one
# transient 10s timeout — a loaded host, a cold binary — into "this host has no
# catalog" for the life of the process, silently dropping the gateway-only arms
# from every later session's ``spawn_agent``. Caching them not at all would pay
# the full timeout per session on a genuinely broken CLI.
_MODEL_CATALOG_FAILURE_TTL_S = 60.0
_MODEL_CATALOG_FAILURES: dict[tuple[str, str, int, int], float] = {}

# Both caches are host-process globals reached from worker threads (every
# caller populates a codex home through ``asyncio.to_thread``), and the probe
# they memoize is a ~10 s subprocess. Held across the probe so two sessions
# booting together pay it once: the loser waits for the winner's result instead
# of shelling out again, which is also what keeps the dict mutations atomic.
_MODEL_CATALOG_LOCK = threading.Lock()


def _model_catalog_cache_key(codex_path: str, source_home: Path) -> tuple[str, str, int, int]:
    """
    Key the catalog cache so an in-place codex upgrade re-probes.

    The catalog IS the installed binary's, and `npm i -g @openai/codex` (or a
    Homebrew upgrade) replaces it at the same path — so path plus home alone
    served the old codex's models for the rest of the host process. The
    binary's mtime and size are in the key too; an unreadable path degrades to
    a sentinel, which just means "cache as before".

    :param codex_path: The codex binary.
    :param source_home: ``CODEX_HOME`` the probe resolves config from.
    :returns: The cache key.
    """
    try:
        stat = os.stat(codex_path)
    except OSError:
        return (codex_path, str(source_home), -1, -1)
    return (codex_path, str(source_home), stat.st_mtime_ns, stat.st_size)


def _valid_model_catalog(catalog: object) -> bool:
    """
    Report whether a probe result is shaped like a codex model catalog.

    ``model_catalog_json`` REPLACES codex's bundled catalog, so a
    half-readable payload would not degrade the session — it would narrow or
    empty the set of models codex will accept. Validated before it is allowed
    to become that file: anything unexpected is treated as a probe failure and
    the session keeps codex's own catalog.

    :param catalog: Decoded ``codex debug models`` output.
    :returns: ``True`` when every entry carries a usable ``slug``.
    """
    if not isinstance(catalog, dict):
        return False
    models = catalog.get("models")
    if not isinstance(models, list) or not models:
        return False
    for entry in models:
        if not isinstance(entry, dict):
            return False
        slug = entry.get("slug")
        if not isinstance(slug, str) or not slug.strip():
            return False
    return True


def _valid_brokered_model_catalog(catalog: object) -> bool:
    if not _valid_model_catalog(catalog):
        return False
    assert isinstance(catalog, dict)
    models = catalog["models"]
    assert isinstance(models, list)
    return all(_BROKERED_MODEL_SLUG_RE.fullmatch(entry["slug"]) is not None for entry in models)


def read_codex_model_catalog(
    codex_path: str,
    source_home: Path,
    *,
    timeout: float = 10.0,
) -> dict[str, Any] | None:
    """
    Ask the codex CLI for its own model catalog, once per host process.

    Read from the CLI rather than pinned in this repo so the catalog tracks
    whatever codex version is installed: it is ~300 kB of vendor metadata
    (per-model prompts included) that a pinned copy would silently freeze.

    Blocking (it shells out with a timeout), so callers on the event loop must
    reach it through a thread — see :func:`write_codex_model_catalog`.

    :param codex_path: The codex binary.
    :param source_home: ``CODEX_HOME`` to resolve config from.
    :param timeout: Seconds to wait; a slow probe must not delay session boot.
    :returns: ``{"models": [...]}``, or ``None`` on any failure.
    """
    cache_key = _model_catalog_cache_key(codex_path, source_home)
    with _MODEL_CATALOG_LOCK:
        cached = _MODEL_CATALOG_CACHE.get(cache_key)
        if cached is not None:
            return cached
        failed_until = _MODEL_CATALOG_FAILURES.get(cache_key)
        if failed_until is not None:
            if time.monotonic() < failed_until:
                return None
            del _MODEL_CATALOG_FAILURES[cache_key]
        catalog = _probe_codex_model_catalog(codex_path, source_home, timeout=timeout)
        if catalog is None:
            _MODEL_CATALOG_FAILURES[cache_key] = time.monotonic() + _MODEL_CATALOG_FAILURE_TTL_S
            return None
        _MODEL_CATALOG_CACHE[cache_key] = catalog
        return catalog


def _probe_codex_model_catalog(
    codex_path: str,
    source_home: Path,
    *,
    timeout: float,
) -> dict[str, Any] | None:
    """Run ``codex debug models``, returning ``None`` on any failure."""
    return _run_codex_debug_models(
        [codex_path, "debug", "models"],
        env={**os.environ, "CODEX_HOME": str(source_home)},
        timeout=timeout,
    )


def _run_codex_debug_models(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout: float,
    cwd: Path | None = None,
) -> dict[str, Any] | None:
    """Run a ``codex debug models`` command, returning a valid catalog or ``None``."""
    try:
        completed = _proc.run_isolated(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=dict(env),
            cwd=cwd,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("could not read the codex model catalog (%s)", exc)
        return None
    if completed.returncode != 0:
        logger.warning(
            "codex debug models exited %s: %s", completed.returncode, completed.stderr[:200]
        )
        return None
    try:
        catalog = json.loads(completed.stdout)
    except ValueError as exc:
        logger.warning("could not parse the codex model catalog (%s)", exc)
        return None
    if not _valid_model_catalog(catalog):
        logger.warning(
            "codex debug models returned an unusable catalog; keeping codex's bundled one"
        )
        return None
    return cast(dict[str, Any], catalog)


def write_codex_model_catalog(
    target_dir: Path,
    *,
    codex_path: str | None,
    source_home: Path,
) -> Path | None:
    """
    Give the session a model catalog its ``spawn_agent`` can route across.

    ``model_catalog_json`` REPLACES codex's bundled catalog rather than
    merging into it (probed: a one-entry file leaves ``spawn_agent`` with
    exactly that one model), so the file is codex's own catalog plus the
    gateway-only arms — never a hand-written list.

    Every failure returns ``None`` and leaves the session on codex's bundled
    catalog: a spawn that cannot reach GLM beats a session that will not
    start.

    :param target_dir: The per-session private ``CODEX_HOME``.
    :param codex_path: The codex binary, or ``None`` when unresolved.
    :param source_home: ``CODEX_HOME`` the probe should resolve config from.
    :returns: The written catalog path, or ``None`` when nothing was written.
    """
    if codex_path is None:
        return None
    catalog = read_codex_model_catalog(codex_path, source_home)
    if catalog is None:
        return None
    extended = extended_model_catalog(catalog)
    if extended is None:
        return None
    path = target_dir / _CODEX_MODEL_CATALOG_FILENAME
    try:
        path.write_text(json.dumps(extended), encoding="utf-8")
    except OSError as exc:
        logger.warning("could not write %s (%s)", path, exc)
        return None
    return path


def write_launch_model_catalog(
    codex_home: Path,
    model: str,
    *,
    command: Sequence[str],
    env: Mapping[str, str],
    cwd: Path,
    timeout: float = 10.0,
) -> Path | None:
    """
    Write a catalog for one launch in which *model* has the metadata codex lists for it.

    Reads the catalog codex would use for this launch, provider-listed models
    included, then adds the alias from :func:`model_catalog_with_alias`. Every
    failure returns ``None`` and leaves codex on its own catalog.

    :param codex_home: The session's private ``CODEX_HOME``.
    :param model: The model the session launches with.
    :param command: The codex invocation before its subcommand: the binary or
        wrapper, its arguments and the launch's ``-c`` overrides.
    :param env: The launch environment.
    :param cwd: The launch working directory.
    :param timeout: Seconds to wait for codex.
    :returns: The written catalog path, or ``None`` when nothing was written.
    """
    if _UNITY_CATALOG_MODEL_RE.fullmatch(model) is None:
        return None
    catalog = _run_codex_debug_models(
        [*command, "debug", "models"],
        env={**env, "CODEX_HOME": str(codex_home)},
        timeout=timeout,
        cwd=cwd,
    )
    aliased = model_catalog_with_alias(catalog, model) if catalog is not None else None
    if aliased is None:
        return None
    path = codex_home / _CODEX_LAUNCH_MODEL_CATALOG_FILENAME
    try:
        path.write_text(json.dumps(aliased), encoding="utf-8")
    except OSError as exc:
        logger.warning("could not write %s (%s)", path, exc)
        return None
    return path


def set_codex_model_catalog_path(config_path: Path, catalog_path: Path) -> bool:
    """
    Point the session's private ``config.toml`` at *catalog_path*.

    :param config_path: The copied ``config.toml`` inside the private home.
    :param catalog_path: Catalog written by
        :func:`write_codex_model_catalog`.
    :returns: ``True`` when the key was written, ``False`` when the config
        already sets one (the user's choice wins) or the write failed.
    """
    import tomlkit

    try:
        existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
        document = tomlkit.parse(existing) if existing else tomlkit.document()
    except (OSError, ValueError) as exc:
        logger.warning("could not read %s (%s)", config_path, exc)
        return False
    if "model_catalog_json" in document:
        return False
    document["model_catalog_json"] = str(catalog_path)
    config_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="config.toml.", dir=str(config_path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(tomlkit.dumps(document))
        os.replace(tmp_name, config_path)
        os.chmod(config_path, 0o600)
    except OSError as exc:
        logger.warning("could not write %s (%s)", config_path, exc)
        return False
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp_name)
    return True


def write_required_brokered_model_catalog(
    target_dir: Path,
    *,
    codex_path: str,
    strip_native_tools: bool = False,
    timeout: float = 10.0,
) -> Path:
    """Write the bundled Codex catalog required by a brokered session."""
    env = {
        name: value
        for name in ("PATH", "LANG", "LC_ALL", "TZ")
        if (value := os.environ.get(name)) is not None
    }
    env.setdefault("PATH", os.defpath)
    env["HOME"] = str(target_dir)
    env["CODEX_HOME"] = str(target_dir)
    try:
        completed = subprocess.run(
            [codex_path, "debug", "models", "--bundled"],
            capture_output=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("signer-backed Codex requires a valid bundled model catalog") from exc
    if completed.returncode != 0 or len(completed.stdout) > _BROKERED_MODEL_CATALOG_MAX_BYTES:
        raise RuntimeError("signer-backed Codex requires a valid bundled model catalog")
    try:
        catalog = json.loads(completed.stdout)
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError("signer-backed Codex requires a valid bundled model catalog") from exc
    if not _valid_brokered_model_catalog(catalog):
        raise RuntimeError("signer-backed Codex requires a valid bundled model catalog")
    if strip_native_tools:
        for entry in catalog["models"]:
            entry["shell_type"] = "disabled"
            entry["apply_patch_tool_type"] = None
            entry["experimental_supported_tools"] = []

    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(target_dir, 0o700)
    catalog_path = target_dir / _CODEX_MODEL_CATALOG_FILENAME
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{_CODEX_MODEL_CATALOG_FILENAME}.",
        dir=str(target_dir),
    )
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(catalog, handle, separators=(",", ":"))
        os.replace(tmp_name, catalog_path)
        os.chmod(catalog_path, 0o600)
    except OSError as exc:
        with suppress(OSError):
            catalog_path.unlink()
        raise RuntimeError("signer-backed Codex requires a valid bundled model catalog") from exc
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp_name)
    if not set_codex_model_catalog_path(target_dir / "config.toml", catalog_path):
        with suppress(OSError):
            catalog_path.unlink()
        raise RuntimeError("signer-backed Codex requires a valid bundled model catalog")
    return catalog_path


def verify_brokered_codex_native_tools_disabled(codex_path: str, codex_home: Path) -> None:
    """Require the installed CLI to honor locked sessions' native-tool switches."""
    env = {
        name: value
        for name in ("PATH", "LANG", "LC_ALL", "TZ")
        if (value := os.environ.get(name)) is not None
    }
    env.setdefault("PATH", os.defpath)
    env["HOME"] = str(codex_home)
    env["CODEX_HOME"] = str(codex_home)
    try:
        completed = subprocess.run(
            [
                codex_path,
                *(
                    arg
                    for name in _BROKERED_DISABLED_FEATURES
                    for arg in ("-c", f"features.{name}=false")
                ),
                "-c",
                "web_search=disabled",
                "features",
                "list",
            ],
            capture_output=True,
            timeout=10,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("brokered Codex requires a CLI that disables native tools") from None
    if completed.returncode != 0 or any(
        re.search(
            rb"^" + name.encode() + rb"\s+.+\s+false\s*$",
            completed.stdout,
            re.MULTILINE,
        )
        is None
        for name in _BROKERED_DISABLED_FEATURES
    ):
        raise RuntimeError("brokered Codex requires a CLI that disables native tools")


# Top-level ``model_reasoning_effort = "<value>"`` assignment, tolerating
# leading whitespace and a trailing comment. Only applied to lines *before*
# the first table header so keys inside ``[profiles.*]`` etc. are never
# rewritten (they may target other providers with different ladders).
_EFFORT_KEY_RE = re.compile(r'^(\s*model_reasoning_effort\s*=\s*")([^"]*)("\s*(?:#.*)?)$')


def _normalize_copied_codex_effort(
    config_path: Path,
    *,
    supported_efforts: frozenset[str] = CODEX_EFFORTS,
) -> None:
    """Rewrite a deprecated top-level ``model_reasoning_effort`` in the
    session's private copy of ``config.toml``.

    The ChatGPT desktop app manages ``~/.codex/config.toml`` on machines
    where it is installed and writes ``model_reasoning_effort = "ultra"`` —
    a value the codex CLI maps to the retired ``max`` wire value, which the
    OpenAI Responses API rejects with ``invalid_value: 'max'`` (its ladder
    tops out at ``xhigh``). Because this executor copies the user's config
    verbatim into every per-session ``CODEX_HOME``, that one app-written key
    fails **every** codex turn on such machines.

    Values already in *supported_efforts* (defaults to :data:`CODEX_EFFORTS`,
    or :data:`CODEX_NATIVE_EFFORTS` for native CLI runs) are left untouched,
    as are values with no known alias (codex surfaces its own error for those)
    and anything below the first table header. Only the session's private copy
    is modified — never the user's real ``~/.codex/config.toml``.

    :param config_path: The copied ``config.toml`` inside the per-session
        ``CODEX_HOME``. Unreadable/unwritable files are skipped (best
        effort — the copy already succeeded, so this only degrades back to
        the pre-normalization behavior).
    :param supported_efforts: Set of effort values considered supported for
        this session runtime (e.g. :data:`CODEX_EFFORTS` or
        :data:`CODEX_NATIVE_EFFORTS`).
    """
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError:
        return
    lines = text.splitlines(keepends=True)
    changed = False
    array_depth = 0  # net unclosed '[' from a top-level multiline array value
    for index, line in enumerate(lines):
        content = line.rstrip("\r\n")
        if array_depth == 0:
            # At top-level statement position a leading '[' is a real table
            # header ([table] / [[array-of-tables]]) -- top-level keys end here.
            if content.lstrip().startswith("["):
                break
            match = _EFFORT_KEY_RE.match(content)
            if match is not None:
                value = match.group(2)
                if value not in supported_efforts:
                    replacement = EFFORT_ALIASES.get(value)
                    if replacement is not None:
                        line_ending = line[len(content) :]
                        lines[index] = (
                            f"{match.group(1)}{replacement}{match.group(3)}{line_ending}"
                        )
                        changed = True
                continue  # an effort-key line never opens an array
        # Track array nesting (this is a bracket-counting heuristic, not a
        # full TOML parser, but sufficient for this narrow config shape) so
        # bracketed *array content* (which may start with '[') is not
        # mistaken for a table header.
        array_depth += content.count("[") - content.count("]")
        if array_depth < 0:
            array_depth = 0
    if changed:
        try:
            config_path.write_text("".join(lines), encoding="utf-8")
        except OSError:
            logger.warning("could not normalize model_reasoning_effort in %s", config_path)


def _databricks_codex_base_url(host: str) -> str:
    """Return the Unity Gateway Codex Responses base URL for *host*."""
    return f"{host.rstrip('/')}/ai-gateway/codex/v1"


def _databricks_codex_auth_command(host: str, profile: str | None = None) -> str:
    """Return the Databricks CLI ``auth.command`` for Codex.

    :param host: Databricks workspace host, e.g.
        ``"https://example.databricks.com"``.
    :param profile: Optional ``~/.databrickscfg`` profile name, e.g. ``"oss"``.
        Preferred over ``--host`` when known; see
        :func:`~omnigent.inner.databricks_executor.databricks_bearer_token_command`,
        which owns the command's shape for every harness.
    :returns: Shell command that prints a bearer token.
    """
    from .databricks_executor import databricks_bearer_token_command

    return databricks_bearer_token_command(host, profile)


def _databricks_codex_config_overrides(
    *,
    model: str,
    base_url: str,
    auth_command: str,
    auth_refresh_interval_ms: int | None = None,
    auth_config: Mapping[str, object] | None = None,
) -> list[str]:
    """Return TOML-fragment overrides for the Codex per-conversation config.

    :param model: Model id to pin, e.g. ``"databricks-gpt-5-5"``.
    :param base_url: Provider base URL from ucode state or the legacy profile
        path, e.g. ``"https://example.databricks.com/ai-gateway/codex/v1"``.
    :param auth_command: Shell command from ucode state or the legacy profile
        path that prints
        a bearer token, e.g. ``"databricks auth token --host ..."``.
    :param auth_refresh_interval_ms: Refresh cadence in milliseconds,
        e.g. ``900000``.
    :param auth_config: ucode's structured auth command, args and timeout.
        Invalid or missing values retain the legacy shell helper and defaults.
    :returns: Codex TOML-fragment override strings.
    """
    provider_name = _GATEWAY_CODEX_PROVIDER_NAME
    command = "sh"
    args = ["-c", auth_command]
    timeout_ms = _GATEWAY_AUTH_TIMEOUT_MS
    if auth_config is not None:
        configured_command = auth_config.get("command")
        configured_args = auth_config.get("args", [])
        if (
            isinstance(configured_command, str)
            and configured_command.strip()
            and isinstance(configured_args, list)
            and all(isinstance(arg, str) for arg in configured_args)
        ):
            command = configured_command
            args = configured_args
        configured_timeout = auth_config.get("timeout_ms")
        if type(configured_timeout) is int and configured_timeout > 0:
            timeout_ms = configured_timeout
    return [
        f"model={json.dumps(model)}",
        f'model_provider="{provider_name}"',
        (
            f"model_providers.{provider_name}="
            '{name="Omnigent Databricks",'
            f"base_url={json.dumps(base_url)},"
            f"auth={{command={json.dumps(command)},"
            f"args={json.dumps(args)},"
            f"timeout_ms={timeout_ms},"
            f"refresh_interval_ms={auth_refresh_interval_ms or _GATEWAY_AUTH_REFRESH_MS}"
            "},"
            'wire_api="responses"}'
        ),
    ]


def _provider_codex_config_overrides(
    *,
    model: str | None,
    base_url: str,
    auth_command: str,
    wire_api: str,
) -> list[str]:
    """Return Codex config overrides routing through a generic provider.

    The OSS counterpart to :func:`_databricks_codex_config_overrides`: it
    points Codex at a ``configure harnesses`` provider (key / gateway / local
    serving the ``openai`` surface) by registering an ``omnigent_provider``
    ``model_provider`` with the provider's base URL, a bearer-token auth
    command (``printf`` for a static key, or the provider's ``auth_command``),
    and the provider's wire protocol — so a native Codex terminal routes
    exactly like the in-process codex harness.

    :param model: Model id to pin, e.g. ``"qwen/qwen3.7-plus"``. ``None``
        omits the ``model`` override (Codex keeps its own default model name
        while still routing through the provider).
    :param base_url: The provider's openai-family base URL, e.g.
        ``"https://openrouter.ai/api/v1"``.
    :param wire_api: The provider's configured wire protocol —
        ``"responses"`` (OpenAI / LiteLLM) or ``"chat"`` (OpenRouter and
        most OSS-model gateways). codex >= 0.137 no longer accepts ``"chat"``
        in its config (it hard-fails config load with ``wire_api = "chat" is
        no longer supported``), so a ``"chat"`` value is coerced to
        ``"responses"`` — the only wire codex still speaks — before being
        emitted. See the inline note for the OpenRouter caveat.
    :returns: Codex TOML-fragment override strings.
    """
    provider_name = "omnigent_provider"
    auth_command_json = json.dumps(auth_command)
    # codex >= 0.137 removed the chat/completions wire from its config schema:
    # any provider block carrying wire_api="chat" makes codex hard-fail config
    # load ("wire_api = \"chat\" is no longer supported"), which broke OSS /
    # OpenRouter provider routing outright. "responses" is the only value codex
    # still accepts (matching _databricks_codex_config_overrides above), so
    # coerce here rather than emit a value codex rejects. Providers that genuinely
    # only serve chat/completions (e.g. OpenRouter) will surface that mismatch at
    # request time against a config codex can at least load, instead of failing
    # to start at all.
    effective_wire_api = "responses" if wire_api == "chat" else wire_api
    overrides: list[str] = []
    if model:
        overrides.append(f"model={json.dumps(model)}")
    overrides.append(f'model_provider="{provider_name}"')
    overrides.append(
        f"model_providers.{provider_name}="
        '{name="Omnigent Provider",'
        f"base_url={json.dumps(base_url)},"
        'auth={command="sh",'
        f'args=["-c",{auth_command_json}],'
        f"timeout_ms={_GATEWAY_AUTH_TIMEOUT_MS},"
        f"refresh_interval_ms={_GATEWAY_AUTH_REFRESH_MS}"
        "},"
        f'wire_api="{effective_wire_api}"}}'
    )
    return overrides


def _brokered_codex_config_overrides(
    *,
    model: str,
    base_url: str,
) -> list[str]:
    """Pin Codex to the signer relay placeholder without a host auth command."""
    provider_name = _BROKERED_CODEX_PROVIDER_NAME
    return [
        f"model={json.dumps(model)}",
        f'model_provider="{provider_name}"',
        (
            f"model_providers.{provider_name}="
            '{name="Omnigent Brokered",'
            f"base_url={json.dumps(base_url)},"
            'env_key="OPENAI_API_KEY",'
            'wire_api="responses"}'
        ),
        'web_search="disabled"',
    ]


def _parse_optional_int(value: str | None) -> int | None:
    """Parse an optional integer env-var value.

    :param value: Raw env-var value, e.g. ``"900000"``.
    :returns: Parsed integer, or ``None`` when unset or invalid.
    """
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        logger.warning("Ignoring invalid integer value %r", value)
        return None


def _tool_signature(tools: list[ToolSpec]) -> str:
    normalized = [
        {
            # Signature is used only as a cache key; missing fields
            # are normalised to ``None`` so tool specs that differ
            # only by absent keys still produce distinct signatures
            # from ones that explicitly set empty strings.
            "name": tool.get("name"),
            "description": tool.get("description"),
            "parameters": tool.get("parameters", {"type": "object", "properties": {}}),
        }
        for tool in tools
    ]
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"))


def _session_key(messages: list[Message]) -> str:
    if messages:
        last = messages[-1]
        if last.get("session_id"):
            return str(last["session_id"])
        metadata = last.get("metadata", {})
        if isinstance(metadata, dict) and metadata.get("session_id"):
            return str(metadata["session_id"])
    return "default"


def _extract_latest_user_content(
    messages: list[Message],
) -> str | list[CodexParams]:
    """
    Extract the latest user message content.

    Returns a plain string for text-only messages. When the
    message carries multimodal content blocks, returns the
    block list so the caller can pass structured input to the
    Codex app-server.

    :param messages: Conversation history.
    :returns: A string prompt or a list of content block dicts.
    """
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content")
            if content is None:
                return ""
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return content
            return json.dumps(content)
    return ""


def _build_initial_prompt(
    messages: list[Message],
    *,
    inline_images_only: bool = False,
) -> str | list[CodexParams]:
    """
    Build the initial prompt for a fresh Codex thread.

    Replays prior turns with role labels, keeping attachments as native
    content blocks. Text-only history retains its plain-string format.

    :param messages: Conversation history.
    :param inline_images_only: ``True`` for a signer-backed session, whose
        signer refuses remote image URLs: those history images are replaced
        with a placeholder so the rest of the conversation still replays.
    :returns: A string prompt or a list of content block dicts.
    """
    user_messages = [msg for msg in messages if msg.get("role") == "user"]
    if len(messages) <= 1 or len(user_messages) <= 1:
        return _extract_latest_user_content(messages)

    has_attachments = any(
        isinstance(msg.get("content"), list)
        and any(
            isinstance(block, dict) and block.get("type") in ("input_image", "input_file")
            for block in msg["content"]
        )
        for msg in messages
    )
    if has_attachments:
        blocks: list[CodexParams] = [{"type": "input_text", "text": "Conversation so far:"}]
        for msg in messages:
            role = str(msg.get("role", "user")).replace("_", " ")
            blocks.append({"type": "input_text", "text": f"{role}:"})
            content = msg.get("content")
            if isinstance(content, str):
                blocks.append({"type": "input_text", "text": content})
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    kind = block.get("type")
                    if kind in ("input_text", "output_text", "text"):
                        text = block.get("text")
                        if isinstance(text, str):
                            blocks.append({"type": "input_text", "text": text})
                    elif kind == "input_image" and isinstance(block.get("image_url"), str):
                        if inline_images_only and not block["image_url"].startswith("data:"):
                            # The model signer refuses remote image URLs; dropping one keeps the
                            # rest of the conversation in the replay.
                            blocks.append(
                                {
                                    "type": "input_text",
                                    "text": "[Unavailable history content: remote input_image]",
                                }
                            )
                        else:
                            blocks.append({"type": "input_image", "image_url": block["image_url"]})
                    elif kind == "input_file" and isinstance(block.get("file_data"), str):
                        blocks.append(block)
                    else:
                        blocks.append(
                            {
                                "type": "input_text",
                                "text": f"[Unavailable history content: {kind}]",
                            }
                        )
        blocks.append(
            {
                "type": "input_text",
                "text": (
                    "Respond to the latest user message, using the conversation above as context."
                ),
            }
        )
        return blocks

    lines = ["Conversation so far:"]
    for msg in messages:
        role = str(msg.get("role", "user")).replace("_", " ")
        raw_content = msg.get("content")
        if raw_content is None:
            content = ""
        elif isinstance(raw_content, str):
            content = raw_content
        else:
            content = json.dumps(raw_content, ensure_ascii=True)
        lines.append(f"{role}: {content}")
    lines.append("")
    lines.append("Respond to the latest user message, using the conversation above as context.")
    return "\n".join(lines)


def _refuse_remote_latest_image(messages: list[Message]) -> None:
    """Refuse a latest user message whose ``input_image`` is a URL rather than a data URI.

    :param messages: Conversation history.
    :raises ValueError: When the latest user message carries a remote image URL.
    """
    content = _extract_latest_user_content(messages)
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "input_image":
            continue
        url = block.get("image_url")
        if isinstance(url, str) and url and not url.startswith("data:"):
            raise ValueError(
                "input_image block has a URL instead of a data URI. "
                "Upload the image via the session files API and reference "
                "it by file_id instead."
            )


def _prompt_for_turn(
    messages: list[Message],
    *,
    is_new_thread: bool,
    after_interrupt: bool = False,
    inline_images_only: bool = False,
) -> str | list[CodexParams]:
    """
    Choose the prompt payload for a Codex turn.

    A fresh Codex thread must receive the full replayable
    transcript so the harness can preserve parent history on
    sub-agent calls. Resumed threads should only receive the
    latest user message, preceded by the runner's interruption
    marker when the thread's previous turn was interrupted.

    :param messages: Conversation history.
    :param is_new_thread: ``True`` when starting a fresh Codex
        thread.
    :param after_interrupt: ``True`` when the resumed thread's
        previous turn was interrupted and no input has followed.
    :param inline_images_only: Passed to :func:`_build_initial_prompt`.
    :returns: A string prompt or a list of content block dicts.
    """
    if is_new_thread:
        return _build_initial_prompt(messages, inline_images_only=inline_images_only)
    latest_user_content = _extract_latest_user_content(messages)
    marker = pending_interruption_marker(messages) if after_interrupt else None
    if marker is None:
        return latest_user_content
    if isinstance(latest_user_content, list):
        return [{"type": "input_text", "text": marker}, *latest_user_content]
    return f"{marker}\n\n{latest_user_content}"


def _to_codex_input_items(
    blocks: list[CodexParams],
) -> list[CodexParams]:
    """
    Convert Responses API content blocks to Codex app-server
    ``turn/start`` input items.

    The Codex app-server accepts ``{"type": "text", ...}`` for
    text and ``{"type": "image", "image_url": "..."}`` for
    images. This maps the Responses API ``input_image`` /
    ``input_text`` block types to the Codex wire format.

    :param blocks: Responses API content block dicts (may include
        ``input_text``, ``input_image``, ``input_file``).
    :returns: Codex input item dicts.
    """
    items: list[CodexParams] = []
    for block in blocks:
        block_type = block.get("type")
        if block_type in ("input_text", "output_text", "text"):
            text = block.get("text")
            if isinstance(text, str) and text:
                items.append({"type": "text", "text": text})
        elif block_type == "input_image":
            url = block.get("image_url")
            if isinstance(url, str) and url:
                items.append({"type": "image", "url": url})
        elif block_type == "input_file":
            # The Codex CLI does not support ``input_file`` blocks; it only
            # accepts ``text``, ``image``, ``localImage``, ``skill``, and
            # ``mention``.  Fall back to inline text: decode the base64
            # payload from the ``file_data`` data URI so the model can still
            # reason about the file content.
            file_data: str = block.get("file_data", "")
            if file_data.startswith("data:"):
                try:
                    meta, b64 = file_data.split(",", 1)
                    mime = meta.split(";")[0].replace("data:", "")
                    if not mime.startswith("text/"):
                        continue  # binary files (PDF, etc.) can't be inlined as text
                    text = base64.b64decode(b64).decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    text = ""
            else:
                text = file_data
            if text:
                items.append({"type": "text", "text": text})
    return items


def _completed_agent_message_text(
    item: CodexParams,
    message_buffers: dict[str, str],
) -> tuple[str | None, str]:
    """Return the phase + final text for a completed Codex agent message.

    :param item: The ``params["item"]`` dict from ``item/completed``.
    :param message_buffers: Per-item accumulated delta text keyed by item id.
    :returns: ``(phase, text)`` where ``phase`` may be ``None``.
    """
    raw_completed_id = item.get("id")
    if not isinstance(raw_completed_id, str):
        return None, ""
    completed_item_id = raw_completed_id
    raw_completed_text = item.get("text")
    completed_text: str = raw_completed_text if isinstance(raw_completed_text, str) else ""
    phase = item.get("phase") if isinstance(item.get("phase"), str) else None
    return phase, message_buffers.get(completed_item_id, completed_text)


def _latest_buffered_agent_message(message_buffers: dict[str, str]) -> str:
    """Return the most recent buffered assistant text from Codex deltas.

    ``turn/completed`` can arrive without a terminal ``item/completed``. In
    that case the best available response is the last accumulated delta text.

    :param message_buffers: Per-item accumulated delta text keyed by item id.
    :returns: The most recent buffered assistant text, or ``""`` when absent.
    """
    if not message_buffers:
        return ""
    return next(reversed(message_buffers.values()))


def _sandbox_mode(spec: OSEnvSpec | None) -> str:
    if spec is None:
        return "read-only"
    sandbox = spec.sandbox or OSEnvSandboxSpec()
    if sandbox.type == "none":
        return "danger-full-access"
    if sandbox.write_paths:
        return "workspace-write"
    return "read-only"


def _dynamic_tool_specs(tools: list[ToolSpec]) -> list[CodexParams]:
    specs: list[CodexParams] = []
    for tool in tools:
        raw_name = tool.get("name")
        # Codex App Server's ``dynamicTools`` protocol requires a
        # non-empty ``name``; skip tool specs missing one rather
        # than registering a tool the server will reject.
        if not isinstance(raw_name, str) or not raw_name:
            continue
        raw_desc = tool.get("description")
        # Description is optional to the server; pass ``""`` only at
        # this JSON-RPC boundary where the wire format expects ``str``.
        desc: str = raw_desc if isinstance(raw_desc, str) else ""
        specs.append(
            {
                "name": raw_name,
                "description": desc,
                "inputSchema": tool.get("parameters", {"type": "object", "properties": {}}),
            }
        )
    return specs


def _result_text(result: CodexToolResult) -> str:
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False)
    except TypeError:
        return str(result)


# Codex multi-agent items: the parent's agent-control tool calls (``spawnAgent``,
# ``sendInput``, ``wait``, ``closeAgent``...) and the child-thread announcement.
_CODEX_COLLAB_ITEM_TYPE = "collabAgentToolCall"
_CODEX_SUBAGENT_ACTIVITY_ITEM_TYPE = "subAgentActivity"
_CODEX_COLLAB_FAILED_STATUSES = frozenset({"errored", "notFound"})
_CODEX_COLLAB_FINISHED_STATUSES = frozenset({"completed", "interrupted", "shutdown"})
# Row label when Codex exposes no nickname for a helper thread.
_CODEX_HELPER_TITLE_FALLBACK = "Codex helper"
_CODEX_CHILD_THREAD_READ_TIMEOUT_S = 5.0
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _event_thread_id(params: CodexParams) -> str | None:
    """Return the Codex thread id a notification is scoped to, if any."""

    thread_id = params.get("threadId")
    if isinstance(thread_id, str) and thread_id:
        return thread_id
    thread = params.get("thread")
    if isinstance(thread, dict):
        nested_thread_id = thread.get("id")
        if isinstance(nested_thread_id, str) and nested_thread_id:
            return nested_thread_id
    return None


def _collab_tool_name(tool: str) -> str:
    """Spell a Codex agent-control tool the way the model calls it (``spawn_agent``)."""

    return _CAMEL_BOUNDARY_RE.sub("_", tool).lower()


def _collab_child_thread_ids(item: CodexParams) -> list[str]:
    """Return the helper thread ids a ``collabAgentToolCall`` item addresses."""

    raw = item.get("receiverThreadIds")
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    thread_ids: list[str] = []
    for value in raw:
        if isinstance(value, str) and value and value not in seen:
            seen.add(value)
            thread_ids.append(value)
    return thread_ids


def _collab_agent_states(item: CodexParams) -> dict[str, CodexParams]:
    """Return the per-helper state snapshot of a ``collabAgentToolCall`` item."""

    states = item.get("agentsStates")
    if not isinstance(states, dict):
        return {}
    return {
        thread_id: state
        for thread_id, state in states.items()
        if isinstance(thread_id, str) and thread_id and isinstance(state, dict)
    }


def _spawned_child_tasks(item: object) -> dict[str, str]:
    """Map helper thread ids a spawn item names to the task prompt it carries.

    Mirrors the registration sources in :meth:`_observe_parent_item`: the
    ``collabAgentToolCall`` receivers and a ``subAgentActivity`` start.
    """

    if not isinstance(item, dict):
        return {}
    item_type = item.get("type")
    if item_type == _CODEX_COLLAB_ITEM_TYPE:
        prompt = item.get("prompt")
        task = prompt if isinstance(prompt, str) else ""
        return dict.fromkeys(_collab_child_thread_ids(item), task)
    if item_type == _CODEX_SUBAGENT_ACTIVITY_ITEM_TYPE and item.get("kind") == "started":
        thread_id = item.get("agentThreadId")
        if isinstance(thread_id, str) and thread_id:
            return {thread_id: ""}
    return {}


def _codex_builtin_tool_request(
    item: CodexParams,
    *,
    completed: bool = False,
) -> ToolCallRequest | None:
    """Translate a structured Codex built-in item into an observed tool request.

    Codex executes these tools itself, so the request is observational: the
    adapter must display and persist it without dispatching it back to Codex.
    ``completed`` distinguishes the live start from the durable lifecycle
    update emitted alongside the result. Malformed items return ``None``.

    :param item: Codex ``commandExecution``, ``fileChange`` or
        ``collabAgentToolCall`` item.
    :param completed: Whether Codex has completed the item.
    :returns: A correlated observed request, or ``None`` for an invalid item.
    """

    call_id = item.get("id")
    item_type = item.get("type")
    if not isinstance(call_id, str) or not call_id:
        return None
    if item_type == _CODEX_COLLAB_ITEM_TYPE:
        tool = item.get("tool")
        if not isinstance(tool, str) or not tool:
            return None
        collab_args: ToolArgs = {}
        prompt = item.get("prompt")
        if isinstance(prompt, str) and prompt:
            collab_args["prompt"] = prompt
        collab_model = item.get("model")
        if isinstance(collab_model, str) and collab_model:
            collab_args["model"] = collab_model
        thread_ids = _collab_child_thread_ids(item)
        if thread_ids:
            collab_args["agent_thread_ids"] = thread_ids
        return ToolCallRequest(
            name=_collab_tool_name(tool),
            args=collab_args,
            metadata={
                "call_id": call_id,
                "internally_executed": True,
                "observed_call_completed": completed,
            },
        )
    if item_type == "commandExecution":
        command = item.get("command")
        if not isinstance(command, str) or not command:
            return None
        args: ToolArgs = {"command": command}
        cwd = item.get("cwd")
        if isinstance(cwd, str) and cwd:
            args["cwd"] = cwd
        return ToolCallRequest(
            name="shell",
            args=args,
            metadata={
                "call_id": call_id,
                "internally_executed": True,
                "observed_call_completed": completed,
            },
        )
    if item_type == "fileChange":
        changes = item.get("changes")
        if not isinstance(changes, list) or not changes:
            return None
        paths = [
            change.get("path")
            for change in changes
            if isinstance(change, dict) and isinstance(change.get("path"), str)
        ]
        if not paths:
            return None
        return ToolCallRequest(
            name="apply_patch",
            # Match codex-native: retain every structured change, including
            # diffs, so consumers can render more than the first changed path.
            args={"changes": changes},
            metadata={
                "call_id": call_id,
                "internally_executed": True,
                "observed_call_completed": completed,
            },
        )
    return None


def _codex_builtin_tool_completion(item: CodexParams) -> ToolCallComplete | None:
    """Translate a completed Codex built-in item into a correlated result.

    :param item: Completed Codex ``commandExecution``, ``fileChange`` or
        ``collabAgentToolCall`` item.
    :returns: The observed result, or ``None`` for an invalid item.
    """

    request = _codex_builtin_tool_request(item, completed=True)
    if request is None:
        return None
    status = ToolCallStatus.SUCCESS
    error: str | None = None
    result = ""
    if item.get("type") == "commandExecution":
        output = item.get("aggregatedOutput")
        result = output if isinstance(output, str) else ""
        exit_code = item.get("exitCode")
        if isinstance(exit_code, int) and exit_code != 0:
            status = ToolCallStatus.ERROR
            error = f"Command exited with status {exit_code}."
            suffix = f"[exit code: {exit_code}]"
            result = f"{result}\n{suffix}" if result else suffix
    elif item.get("type") == _CODEX_COLLAB_ITEM_TYPE:
        lines: list[str] = []
        for thread_id, state in _collab_agent_states(item).items():
            agent_status = state.get("status")
            line = f"{thread_id}: {agent_status}" if isinstance(agent_status, str) else thread_id
            message = state.get("message")
            if isinstance(message, str) and message:
                line = f"{line}\n{message}"
            lines.append(line)
        result = "\n".join(lines)
        if item.get("status") == "failed":
            status = ToolCallStatus.ERROR
            error = f"{request.name} failed."
    else:
        changes = item.get("changes")
        assert isinstance(changes, list)
        summaries: list[str] = []
        for change in changes:
            if not isinstance(change, dict):
                continue
            path = change.get("path")
            kind = change.get("kind")
            kind_type = kind.get("type") if isinstance(kind, dict) else None
            if isinstance(path, str):
                label = kind_type if isinstance(kind_type, str) and kind_type else "change"
                summaries.append(f"{label} {path}")
        result = "\n".join(summaries)
        if item.get("status") in {"failed", "declined"}:
            status = ToolCallStatus.ERROR
            error = f"File change ended with status {item['status']}."
    duration = item.get("durationMs")
    return ToolCallComplete(
        name=request.name,
        status=status,
        result=result,
        error=error,
        duration_ms=float(duration) if isinstance(duration, (int, float)) else 0.0,
        metadata=request.metadata,
    )


def _dynamic_tool_result_payload(result: CodexToolResult) -> CodexParams:
    classification = classify_tool_result(result)
    image_result = decode_mcp_image_result(result)
    if image_result is not None:
        items: list[CodexParams] = []
        for block in image_result.native_content():
            if block["type"] == "image":
                items.append(
                    {
                        "type": "inputImage",
                        "imageUrl": f"data:{block['mimeType']};base64,{block['data']}",
                    }
                )
            else:
                items.append({"type": "inputText", "text": block["text"]})
        return {"success": not image_result.is_error, "contentItems": items}
    return {
        "success": classification.status == ToolCallStatus.SUCCESS,
        "contentItems": [
            {
                "type": "inputText",
                "text": _result_text(result),
            }
        ],
    }


@dataclass
class _CodexChildThread:
    """A helper thread Codex spawned for this session's ``spawn_agent`` calls.

    The helper runs as its own thread inside the same app-server process, so
    its notifications interleave with the parent turn's on one connection.
    Tracked for the whole app-server session because a helper can outlive the
    turn that spawned it. The event queue is only serviced while a parent turn
    runs, so a helper event or blocking tool request that arrives between turns
    stays queued and is delivered (and answered) when the next parent turn runs.
    Closing the session tears down the app-server process and its in-process
    helpers together, so a deferred request no later turn delivers strands no one.

    :param thread_id: Codex thread id of the helper; doubles as the child key.
    :param title: Row label (the Codex nickname when readable).
    :param task: The prompt the helper was spawned with, if known.
    :param announced: Whether a :class:`SubAgentStarted` has ever been emitted.
    :param finished: Whether the helper's latest turn has been closed out.
    :param last_message: The helper's latest completed assistant text.
    :param tool_call_ids: Built-in tool items already surfaced for the helper.
    """

    thread_id: str
    title: str
    task: str = ""
    announced: bool = False
    finished: bool = False
    last_message: str = ""
    tool_call_ids: set[str] = field(default_factory=set)


@dataclass
class _PendingToolResult:
    """Tracks a dynamic tool invocation pending a Codex result event.

    :param name: The tool name Codex asked Omnigent to run.
    :param result: The raw tool result payload, or ``None`` if the tool
        hasn't completed yet.
    :param status: Classification of ``result`` (success / error / blocked).
    :param error: Human-readable error message from the tool, or ``None``
        when the call succeeded.
    :param duration_ms: Wall-clock time spent running the tool, in ms.
    """

    name: str
    result: CodexToolResult | None = None
    status: ToolCallStatus = ToolCallStatus.SUCCESS
    error: str | None = None
    duration_ms: float = 0.0


class _CodexAppServerSession:
    def __init__(
        self,
        *,
        codex_path: str,
        cwd: str | None,
        env: dict[str, str],
        tool_executor: CodexToolExecutor | None,
        codex_config_overrides: list[str] | None = None,
        active_harnesses: Collection[str] | None = None,
        retry_policy: RetryPolicy | None = None,
        disable_native_tools: bool = False,
        bundle_dir: Path | None = None,
        skills_filter: str | list[str] = "all",
        skills_dir: Path | None = None,
        os_env: OSEnvSpec | None = None,
        signer_factory: Callable[[], ModelSignerSession] | None = None,
        provider_auth_authority: tuple[str, str] | None = None,
        thread_model_provider: str | None = None,
        home_env_var: str = _DEFAULT_HOME_ENV_VAR,
        home_dir_name: str = _DEFAULT_HOME_DIR_NAME,
        cli_owns_config: bool = False,
    ) -> None:
        self._codex_path = codex_path
        self._cwd = cwd
        self._env = env
        self._tool_executor = tool_executor
        # None leaves app-server approval requests unanswered, as before.
        self.elicitation_handler: CodexElicitationHandler | None = None
        # Extra ``thread/start`` params, e.g. Genie's picked permission mode. Awaited
        # at thread start (the app server is up by then), so it can ask the server.
        # A ``None`` value unsets that param, leaving it to the app server's own config.
        self.thread_start_settings: (
            Callable[[_CodexAppServerSession], Awaitable[dict[str, str | None]]] | None
        ) = None
        # The sandbox policy of the running turn, which a thread's mode can narrow but not widen.
        self.policy_sandbox: str | None = None
        # Called when the session closes; Genie drops its reviewer check here.
        self.on_close: Callable[[_CodexAppServerSession], object] | None = None
        # Genie's reviewer check, started once per app server and shared by its threads.
        self.auto_review_check: asyncio.Task[bool] | None = None
        self._base_codex_config_overrides = tuple(codex_config_overrides or ())
        self._codex_config_overrides = list(self._base_codex_config_overrides)
        self._mcp_active_harnesses = active_harnesses
        self._retry_policy = retry_policy if retry_policy is not None else RetryPolicy()
        self._disable_native_tools = disable_native_tools
        self._bundle_dir = bundle_dir
        self._skills_filter = skills_filter
        self._skills_dir = skills_dir
        self._owned_skills_dir: tempfile.TemporaryDirectory[str] | None = None
        self._os_env_spec = os_env
        self._signer_factory = signer_factory
        self._provider_auth_authority = provider_auth_authority
        self._thread_model_provider = thread_model_provider
        self._signer: ModelSignerSession | None = None
        self._signer_readiness: SignerReadiness | None = None
        self._signer_watch_task: asyncio.Task[None] | None = None
        self._signer_exited = False
        self._closing = False
        self._cleaned = True
        self._cleanup_task: asyncio.Task[None] | None = None
        # Home-dir spelling for the wrapped CLI. Codex reads ``CODEX_HOME`` /
        # ``~/.codex``; genie reads ``GENIE_HOME`` / ``~/.genie``.
        self._home_env_var = home_env_var
        self._home_dir_name = home_dir_name
        # For a CLI that denies ``-c`` and owns its provider and model config
        # (genie): overrides go into the private config.toml, and the provider
        # tables copied from the user's home are left as they are.
        self._cli_owns_config = cli_owns_config
        self._cli_config_baseline = ""
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._worker_census_task: asyncio.Task[None] | None = None
        self._pending_requests: dict[int, asyncio.Future[CodexMessage]] = {}
        self._events: asyncio.Queue[CodexMessage | HarnessTransportClosedError] = asyncio.Queue()
        self._transport_error: HarnessTransportClosedError | None = None
        self._closing = False
        self._native_progress_observed = False
        self._reader_started_turn: str | None = None
        self._reader_completed_turn: str | None = None
        self._interrupted_turn_id: str | None = None
        # Whether the next turn's input must carry the runner's interruption marker.
        self._interruption_marker_pending = False
        self._next_id = 1
        self._started = False
        self._starting = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self.thread_id: str | None = None
        self.active_turn_id: str | None = None
        self._child_threads: dict[str, _CodexChildThread] = {}
        # Last requested override on this thread; None means its original default.
        self._applied_effort: str | None = None
        self._default_effort: str | None = None
        self._thread_model: str | None = None
        self._recent_stderr: list[str] = []
        # Auth-class gateway rejection tracking, read off the CLI's stderr so a
        # turn that emits no events fails fast with the real cause instead of
        # stalling to the idle watchdog. ``_pending`` holds a parsed fatal
        # (401/403) rejection; ``_saw_retries_exhausted`` records a final
        # ``Reconnecting N/N``. Fast-fail arms (``_fatal_gateway_error``) only
        # when BOTH are seen, so a blip the CLI recovers from can't kill a
        # healthy turn. All three reset at turn start.
        self._pending_fatal_gateway_error: _CodexGatewayError | None = None
        self._saw_retries_exhausted = False
        self._fatal_gateway_error: _CodexGatewayError | None = None
        # A TLS certificate failure the codex launcher printed to stderr. The
        # launcher prints it once at start, so it stays until a turn reaches
        # the model and proves the egress works.
        self._certificate_failure: CertificateFailure | None = None
        # Whether this turn saw Codex retry a request that got no HTTP response.
        self._saw_connection_retry = False
        self._recent_events: list[CodexMessage] = []
        self._process_cwd: Path | None = None
        self._worker_launch: CodexWorkerLaunch | None = None
        self._worker_prepare_task: asyncio.Task[CodexWorkerLaunch] | None = None
        self._worker_spawn_task: asyncio.Task[asyncio.subprocess.Process] | None = None
        self._worker_launch_close_task: asyncio.Task[None] | None = None
        self._containment_confirmed = False
        # Private CODEX_HOME so the subprocess never writes to the user's ~/.codex/.
        self._codex_home_dir: Path | None = None
        self._codex_home_identity: tuple[int, int] | None = None
        self._worker_liveness_fd: int | None = None
        # In-flight turn's usage, mapped to the wire shape: billing figures
        # are the delta of the thread's cumulative ``tokenUsage.total``
        # counters since the last turn boundary (``last`` covers only the
        # latest model request, so a multi-request turn would under-report),
        # plus a ``context_tokens`` window-fill snapshot from ``last``.
        # Consumed (and cleared) on the next ``turn/completed``.
        self._last_turn_usage: dict[str, object] | None = None
        # Raw cumulative ``tokenUsage.total`` counters: the newest observed
        # values, and the snapshot consumed at the last turn boundary.
        self._thread_usage_total_raw: dict[str, int] | None = None
        self._thread_usage_baseline_raw: dict[str, int] | None = None
        # Serialize concurrent writes to the subprocess stdin so that parallel
        # tool-call responses don't interleave bytes on the pipe.
        self._stdin_lock = asyncio.Lock()
        self._supports_direct_tool_namespaces = False

    async def start(self) -> None:
        """Start signer and worker transactionally."""
        self._starting = True
        try:
            await self._start_unchecked()
        except BaseException:
            await self.close()
            raise
        finally:
            self._starting = False
            # Startup owns the signer across worker replacement. Hand EOF cleanup
            # back to the reader, including EOF that arrived during initialize.
            if not self._closing and self._reader_task is not None and self._reader_task.done():
                await self._close_signer()

    async def _start_unchecked(self) -> None:
        if self._started:
            return
        self._codex_config_overrides = list(self._base_codex_config_overrides)
        cleanup_task = self._cleanup_task
        if cleanup_task is not None and not cleanup_task.done():
            await asyncio.shield(cleanup_task)
        self._closing = False
        self._transport_error = None
        self._native_progress_observed = False
        self._reader_started_turn = None
        self._reader_completed_turn = None
        self._events = asyncio.Queue()
        self._cleaned = False
        self._loop = asyncio.get_running_loop()
        if self._signer_factory is not None:
            signer = self._signer_factory()
            self._signer = signer
            try:
                self._signer_readiness = await signer.start()
            except BaseException:
                with suppress(Exception):
                    await signer.close()
                self._signer = None
                self._signer_readiness = None
                raise
            self._signer_exited = False
            self._signer_watch_task = asyncio.create_task(self._watch_signer())
        codex_home_root = Path(tempfile.gettempdir())
        if self._signer is not None:
            root_stat = codex_home_root.lstat()
            unsafe_writable = bool(root_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH))
            if (
                not stat.S_ISDIR(root_stat.st_mode)
                or codex_home_root.is_symlink()
                or (unsafe_writable and not root_stat.st_mode & stat.S_ISVTX)
            ):
                raise OSError("unsafe signer session temp root")
        # Stage outside the workspace, falling back to a private temp home
        # when the shared staging root is unavailable.
        with suppress(OSError):
            codex_home_root = codex_home_staging_root()
        self._codex_home_dir = Path(
            tempfile.mkdtemp(prefix=CODEX_HOME_PREFIX, dir=str(codex_home_root))
        )
        home_stat = self._codex_home_dir.lstat()
        self._codex_home_identity = (home_stat.st_dev, home_stat.st_ino)
        os.chmod(self._codex_home_dir, 0o700)
        home_stat = self._codex_home_dir.lstat()
        # Windows chmod cannot set POSIX modes; unsigned homes rely on per-user temp ACLs.
        require_private_mode = hasattr(os, "getuid") or self._signer is not None
        if not stat.S_ISDIR(home_stat.st_mode) or (
            require_private_mode and stat.S_IMODE(home_stat.st_mode) != 0o700
        ):
            raise OSError("unsafe signer CODEX_HOME")
        # The runner grants only this session's skills directory to its tools.
        # Keep its inode stable so cached sandbox mounts survive worker restarts.
        if self._skills_dir is None:
            self._owned_skills_dir = tempfile.TemporaryDirectory(prefix=CODEX_SKILLS_PREFIX)
            self._skills_dir = Path(self._owned_skills_dir.name)
        self._skills_dir = prepare_codex_skills_dir(self._skills_dir)
        try:
            link_codex_skills_dir(self._codex_home_dir / "skills", self._skills_dir)
        except OSError as exc:
            # Skills are then copied into the home itself: still discoverable,
            # but outside the session's grant, so restricted reads can't open them.
            logger.warning(
                "could not link %s to the session skills directory (%s); sandboxed "
                "tools with restricted reads cannot open this session's skills",
                self._codex_home_dir / "skills",
                exc,
            )
        brokered_gateway = self._env.get(BROKERED_CODEX_ENV) == "1"
        # Subscription sessions bridge host auth and provider config into the
        # temp home. Brokered sessions use only generated provider config.
        config_source = _codex_home_config_source_from_env(self._home_env_var, self._home_dir_name)
        populate_codex_skills_from_bundle(
            self._codex_home_dir,
            self._bundle_dir,
            self._skills_filter,
            copy_skills=True,
            # A CLI with its own home (genie) loads skills from it, not ~/.codex.
            source_codex_home=(
                config_source if self._home_env_var != _DEFAULT_HOME_ENV_VAR else None
            ),
            include_host_skills=not brokered_gateway,
        )
        # When the runner advertises a subagent-routing endpoint, the user's
        # hooks.json is merged into a generated file registering the routing
        # hooks instead of being symlinked in untouched. Only an auto-harness
        # Smart Routing session gets that endpoint, so a plain or pinned session
        # keeps the symlink — and with it mid-session edits to the user's file.
        router_bridge_dir = None if brokered_gateway else codex_router_bridge_dir(self._env)
        if router_bridge_dir is not None:
            # Probed only on the routing path so a plain session never pays the
            # subprocess. A CLI too old for the spawn gate drops the hooks and
            # keeps the symlinked home, so routing no-ops instead of blocking.
            skip_reason = codex_routing_hook_skip_reason(
                await _codex_cli_version(self._codex_path)
            )
            if skip_reason is not None:
                logger.warning("%s", skip_reason)
                router_bridge_dir = None
        sandbox_requested = self._os_env_spec is not None and (
            self._os_env_spec.sandbox is None or self._os_env_spec.sandbox.type != "none"
        )
        with harness_sandbox_preparation() if sandbox_requested else nullcontext():
            process_cwd = Path(self._cwd or os.getcwd()).resolve(strict=False)
        # Off the loop: this copies/symlinks a home AND (on the routing path)
        # shells out to ``codex debug models`` with a 10s timeout. Run inline it
        # stalled every other session sharing this event loop for that long.
        await asyncio.to_thread(
            _populate_codex_home_config,
            self._codex_home_dir,
            config_source,
            minimal_config=True if self._signer is not None or brokered_gateway else None,
            keep_model_selection=self._cli_owns_config,
            inject_hooks=router_bridge_dir is not None,
            extend_model_catalog=(
                not brokered_gateway and codex_extended_catalog_requested(self._env)
            ),
            include_credentials=self._signer is None and not brokered_gateway,
            require_native_tools_disabled=brokered_gateway,
            required_brokered_probe=(
                (
                    self._codex_path,
                    process_cwd,
                    self._os_env_spec,
                )
                if (self._signer is not None or brokered_gateway) and self._os_env_spec is not None
                else None
            ),
        )
        if self._signer is not None or brokered_gateway:
            # The signer replaces gateway attribution from its own launch metadata.
            self._codex_config_overrides = materialize_codex_provider_config(
                self._codex_home_dir,
                self._codex_config_overrides,
                retry_policy=self._retry_policy,
            )
            self._codex_config_overrides.extend(
                [
                    f"sqlite_home={json.dumps(str(self._codex_home_dir))}",
                    "features.memories=false",
                ]
            )
        if self._cli_owns_config:
            config_path = self._codex_home_dir / "config.toml"
            self._cli_config_baseline = (
                config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
            )
        if router_bridge_dir is not None:
            write_codex_router_hooks_file(
                self._codex_home_dir,
                router_bridge_dir,
                session_id=codex_router_session_id(self._env),
                user_hooks_source=config_source / _CODEX_HOOKS_FILENAME,
            )
        # Override the CLI's home (CODEX_HOME, or GENIE_HOME for genie) so it
        # stores its data (including conversation history) in a private temp
        # directory rather than the user's own home. This prevents subagent
        # sessions from polluting the user's history.
        proc_env = {**self._env, self._home_env_var: str(self._codex_home_dir)}
        if self._signer is not None or brokered_gateway:
            # Newer Codex builds keep some SQLite stores relative to HOME even
            # when CODEX_HOME is set. Keep those stores inside the same private,
            # sandbox-writable session directory and away from host ~/.codex.
            proc_env["HOME"] = str(self._codex_home_dir)
            proc_env["CFFIXED_USER_HOME"] = str(self._codex_home_dir)
            proc_env["CODEX_SQLITE_HOME"] = str(self._codex_home_dir)
        if brokered_gateway:
            for name in ("TMPDIR", "TMP", "TEMP"):
                proc_env[name] = str(self._codex_home_dir)
        try:
            # Active egress rules start a parent-side proxy and wait for its
            # thread readiness. Keep that bounded synchronous setup off the
            # shared executor loop, just like CODEX_HOME population above.
            prepare_task = asyncio.create_task(
                asyncio.to_thread(
                    prepare_codex_worker,
                    codex_path=self._codex_path,
                    cwd=process_cwd,
                    codex_home=self._codex_home_dir,
                    skills_dir=self._skills_dir,
                    os_env=self._os_env_spec,
                    spawn_env_names=list(proc_env),
                    signer_readiness=self._signer_readiness,
                    worker_env=proc_env,
                )
            )
            self._worker_prepare_task = prepare_task
            worker_launch = await asyncio.shield(prepare_task)
            if self._worker_prepare_task is prepare_task:
                self._worker_prepare_task = None
            if self._closing:
                await asyncio.to_thread(worker_launch.close)
                raise RuntimeError("Codex session closed during worker preparation")
            self._worker_launch = worker_launch
            if self._signer is None and not brokered_gateway and not self._cli_owns_config:
                from omnigent.harnesses.codex_native.app_server import (
                    prepare_codex_provider_config,
                )

                self._codex_config_overrides = await prepare_codex_provider_config(
                    self._codex_home_dir,
                    self._codex_config_overrides,
                    codex_path=worker_launch.launch_path,
                    cwd=process_cwd,
                    env=proc_env,
                    retry_policy=self._retry_policy,
                    client_surface=harness_client_surface(),
                    allow_discovery=worker_launch.allow_network,
                )
            from omnigent.mcp_disabled_servers import (
                RELAUNCH_WITHOUT_OVERRIDES_EVENT,
                plan_codex_launch,
            )

            mcp_plan = plan_codex_launch(
                self._codex_config_overrides,
                executor="codex",
                active_harnesses=self._mcp_active_harnesses,
                codex_home=self._codex_home_dir,
                cwd=process_cwd,
            )
            try:
                initialized = await self._spawn_and_initialize(mcp_plan.config_overrides, proc_env)
            except Exception:
                fallback = mcp_plan.overrides_after_early_exit()
                if (
                    fallback is None
                    or self._proc is None
                    or not await subprocess_exited(self._proc)
                ):
                    raise
                logger.warning(RELAUNCH_WITHOUT_OVERRIDES_EVENT)
                await self._discard_early_exit_worker()
                initialized = await self._spawn_and_initialize(fallback, proc_env)
            user_agent = initialized.get("result", {}).get("userAgent")
            version = (
                re.match(r"^[^/\s]+/(\d+)\.(\d+)\.(\d+)", user_agent)
                if isinstance(user_agent, str)
                else None
            )
            self._supports_direct_tool_namespaces = version is not None and tuple(
                int(part) for part in version.groups()
            ) >= (0, 142, 0)
            self._containment_confirmed = self._worker_launch.sandboxed
            self._started = True
            if router_bridge_dir is not None:
                # App-server threads run persisted-trusted hooks only, so the
                # routing hooks need the trust handshake to be enforced.
                # Imported here: the app-server module imports this one.
                from omnigent.harnesses.codex_native.app_server import trust_codex_router_hooks

                try:
                    await trust_codex_router_hooks(self._request, cwd=self._cwd or os.getcwd())
                except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
                    logger.warning(
                        "codex subagent-routing hook trust failed; "
                        "routing will not be enforced for this session",
                        exc_info=True,
                    )
        except BaseException:
            await self.close()
            raise

    async def _spawn_and_initialize(
        self, overrides: Sequence[str], proc_env: dict[str, str]
    ) -> CodexMessage:
        """Spawn the prepared worker and complete its initialize handshake."""
        assert self._worker_launch is not None
        self._recent_stderr.clear()
        self._certificate_failure = None
        self._saw_connection_retry = False
        self._pending_fatal_gateway_error = None
        self._saw_retries_exhausted = False
        self._fatal_gateway_error = None
        if self._cli_owns_config:
            assert self._codex_home_dir is not None
            # Rewritten per spawn so an early-exit relaunch drops the first try's overrides.
            _write_private_config(self._codex_home_dir, self._cli_config_baseline)
            write_codex_config_overrides(self._codex_home_dir, overrides)
            overrides = ()
        argv = [self._worker_launch.launch_path, "app-server"]
        for override in overrides:
            argv.extend(["-c", override])
        spawn_argv = argv
        pass_fds: tuple[int, ...] = ()
        liveness_read_fd: int | None = None
        await self._require_live_signer()
        if self._worker_launch.sandboxed and os.name == "posix":
            liveness_read_fd, self._worker_liveness_fd = os.pipe()
            os.set_inheritable(liveness_read_fd, True)
            spawn_argv = [
                sys.executable,
                str(Path(__file__).with_name("_liveness_exec.py")),
                "--liveness-fd",
                str(liveness_read_fd),
                *argv,
            ]
            pass_fds = (liveness_read_fd,)
        try:
            spawn_task = asyncio.create_task(
                _create_subprocess_exec(
                    *spawn_argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=proc_env,
                    pass_fds=pass_fds,
                    **_proc.spawn_kwargs(),
                    cwd=self._cwd or os.getcwd(),
                )
            )
            self._worker_spawn_task = spawn_task
            proc = await asyncio.shield(spawn_task)
            self._proc = proc
            if self._worker_spawn_task is spawn_task:
                self._worker_spawn_task = None
            _proc.remember_process_group(self._proc)
            _proc.refresh_process_tree(self._proc)
            if self._closing:
                raise RuntimeError("Codex session closed during worker spawn")
            await self._require_live_signer()
        finally:
            if liveness_read_fd is not None:
                os.close(liveness_read_fd)
        self._reader_task = asyncio.create_task(self._reader_loop())
        self._stderr_task = asyncio.create_task(self._stderr_loop())
        self._worker_census_task = asyncio.create_task(self._refresh_worker_census())
        return await self._request(
            "initialize",
            {
                "clientInfo": {
                    "name": "omnigent",
                    "version": "0.1",
                },
                "capabilities": {
                    "experimentalApi": True,
                },
            },
        )

    async def _discard_early_exit_worker(self) -> None:
        """Reap a pre-initialize worker while retaining its prepared sandbox and signer."""
        self._close_worker_liveness()
        proc = self._proc
        if proc is not None:
            reaped = await terminate_subprocess(
                proc,
                terminate_timeout=_WORKER_SHUTDOWN_TIMEOUT_SECONDS,
                kill_timeout=1,
                label="Codex app-server",
                terminate_tree=_terminate_process_tree,
                kill_tree=_kill_process_tree,
            )
            if not reaped:
                raise RuntimeError("Codex early-exit worker could not be reaped")
        tasks = [
            task
            for task in (self._reader_task, self._stderr_task, self._worker_census_task)
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for future in self._pending_requests.values():
            if not future.done():
                future.cancel()
        self._pending_requests.clear()
        if proc is not None:
            close_subprocess_transport(proc)
        self._proc = None
        self._transport_error = None
        self._events = asyncio.Queue()

    async def close(self) -> None:
        self._closing = True
        if self.on_close is not None:
            self.on_close(self)
        current_loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not current_loop:
            self._close_cross_loop()
            return

        task = self._cleanup_task
        if task is None or task.done():
            task = asyncio.create_task(self._close_same_loop())
            self._cleanup_task = task
        cancelled = False
        while True:
            try:
                await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                # Mandatory cleanup owns bounded awaits. Preserve cancellation,
                # but only deliver it after the worker and signer are contained.
                cancelled = True
                if task.done():
                    break
        if task.done():
            # Propagate a cleanup bug to the caller; resource-specific expected
            # failures are handled inside _close_same_loop so siblings still run.
            task.result()
        if cancelled:
            raise asyncio.CancelledError

    @property
    def cleaned(self) -> bool:
        """Whether all session-owned resources completed bounded cleanup."""
        return self._cleaned

    async def _close_same_loop(self) -> None:
        self._closing = True
        self._cleaned = False
        cleanup_complete = True
        proc = self._proc
        worker_reaped = proc is None
        readers_done = True
        signer_close_task = asyncio.create_task(self._close_signer())
        try:
            # Closing this descriptor first also activates the independent
            # parent-death wrapper while direct process teardown proceeds.
            self._close_worker_liveness()

            prepare_task = self._worker_prepare_task
            if prepare_task is not None:
                done, _pending = await asyncio.wait(
                    {prepare_task},
                    timeout=_WORKER_PREPARE_CLEANUP_TIMEOUT_SECONDS,
                )
                if done:
                    self._worker_prepare_task = None
                    try:
                        prepared_launch = prepare_task.result()
                    except BaseException:  # noqa: BLE001 - start owns task failure
                        prepared_launch = None
                    if prepared_launch is not None and self._worker_launch is None:
                        self._worker_launch = prepared_launch
                else:
                    cleanup_complete = False

            spawn_task = self._worker_spawn_task
            if spawn_task is not None:
                done, _pending = await asyncio.wait(
                    {spawn_task},
                    timeout=_WORKER_SPAWN_CLEANUP_TIMEOUT_SECONDS,
                )
                if done:
                    self._worker_spawn_task = None
                    try:
                        spawned_proc = spawn_task.result()
                    except BaseException:  # noqa: BLE001 - start owns task failure
                        spawned_proc = None
                    if spawned_proc is not None and self._proc is None:
                        self._proc = spawned_proc
                        _proc.remember_process_group(spawned_proc)
                else:
                    cleanup_complete = False

            proc = self._proc
            if proc is not None:
                try:
                    reaped = await terminate_subprocess(
                        proc,
                        terminate_timeout=_WORKER_SHUTDOWN_TIMEOUT_SECONDS,
                        kill_timeout=1,
                        label="Codex app-server",
                        terminate_tree=_terminate_process_tree,
                        kill_tree=_kill_process_tree,
                    )
                except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
                    logger.warning("Codex worker cleanup failed", exc_info=True)
                    reaped = False
                if not reaped:
                    cleanup_complete = False
                worker_reaped = reaped

            stdin = proc.stdin if proc is not None else None
            if stdin is not None:
                with suppress(Exception):
                    stdin.close()
                with suppress(Exception):
                    await asyncio.wait_for(stdin.wait_closed(), timeout=1)

            _proc.refresh_process_tree(proc)
            tasks = [
                task
                for task in (
                    self._reader_task,
                    self._stderr_task,
                    self._worker_census_task,
                )
                if task is not None and task is not asyncio.current_task()
            ]
            for task in tasks:
                task.cancel()
            pending: set[asyncio.Task[None]] = set()
            if tasks:
                _done, pending = await asyncio.wait(tasks, timeout=1)
                for task in pending:
                    task.cancel()
                if pending:
                    cleanup_complete = False
                    readers_done = False

            for future in self._pending_requests.values():
                if not future.done():
                    future.cancel()
            self._pending_requests.clear()
            if proc is not None:
                close_subprocess_transport(proc)

            # Signer invalidation runs concurrently with worker teardown so a
            # slow graceful signer shutdown cannot delay worker containment.
            with suppress(Exception):
                await asyncio.wait_for(
                    asyncio.shield(signer_close_task),
                    timeout=_SIGNER_CLOSE_TIMEOUT_SECONDS,
                )
            if not signer_close_task.done() or self._signer is not None:
                cleanup_complete = False

            launch = self._worker_launch
            self._containment_confirmed = False
            if launch is not None:
                launch_close_task = self._worker_launch_close_task
                if launch_close_task is None:
                    launch_close_task = asyncio.create_task(asyncio.to_thread(launch.close))
                    self._worker_launch_close_task = launch_close_task
                done, _pending = await asyncio.wait(
                    {launch_close_task},
                    timeout=_WORKER_LAUNCH_CLEANUP_TIMEOUT_SECONDS,
                )
                if done:
                    self._worker_launch_close_task = None
                    try:
                        launch_close_task.result()
                    except (
                        OSError,
                        RuntimeError,
                        ValueError,
                        TypeError,
                        subprocess.SubprocessError,
                    ):
                        logger.warning("Codex worker launch cleanup failed", exc_info=True)
                        cleanup_complete = False
                    else:
                        self._worker_launch = None
                else:
                    cleanup_complete = False
        finally:
            if not signer_close_task.done():
                signer_close_task.cancel()
                done, _pending = await asyncio.wait({signer_close_task}, timeout=1)
                if not done:
                    cleanup_complete = False
            if proc is not None:
                _kill_process_tree(proc)
                close_subprocess_transport(proc)
            self._started = False
            self.thread_id = None
            self.active_turn_id = None
            self._child_threads.clear()
            self._recent_events.clear()
            if worker_reaped:
                self._proc = None
            if readers_done:
                self._reader_task = None
                self._stderr_task = None
                self._worker_census_task = None
            if cleanup_complete:
                self._loop = None
                self._cleanup_process_cwd()
                self._closing = False
                self._cleaned = True
            else:
                # Retain ownership so close_session does not evict this state
                # and a later close can retry the bounded cleanup.
                self._closing = True
                self._cleaned = False

    def _close_cross_loop(self) -> None:
        """Synchronous safety path used after the owning loop changed/died."""
        self._closing = True
        self._close_worker_liveness()
        proc = self._proc
        if proc is not None:
            _terminate_process_tree(proc)
            _kill_process_tree(proc)
            close_subprocess_transport(proc)
        signer = self._signer
        signer_proc = getattr(signer, "_proc", None)
        if signer_proc is not None:
            _kill_process_tree(signer_proc)
            close_subprocess_transport(signer_proc)
        owner_loop = self._loop
        tasks = [self._signer_watch_task, self._worker_census_task]
        self._signer_watch_task = None
        for task in tasks:
            if task is not None:
                if owner_loop is not None and owner_loop.is_running():
                    owner_loop.call_soon_threadsafe(task.cancel)
                else:
                    task.cancel()
        for future in self._pending_requests.values():
            if not future.done():
                future.cancel()
        self._pending_requests.clear()
        self._started = False
        self.thread_id = None
        self.active_turn_id = None
        self._child_threads.clear()
        self._recent_events.clear()
        self._cleanup_worker_launch()
        self._cleanup_process_cwd()
        async_work_pending = any(
            task is not None and not task.done()
            for task in (
                self._cleanup_task,
                self._worker_prepare_task,
                self._worker_spawn_task,
                self._worker_launch_close_task,
            )
        )
        # Signals and transport closure are the only safe operations after an
        # event-loop handoff. Do not claim that wait/reap completed.
        self._cleaned = proc is None and signer is None and not async_work_pending
        self._closing = not self._cleaned
        if self._cleaned:
            self._reader_task = None
            self._stderr_task = None
            self._worker_census_task = None
            self._loop = None
            self._signer_readiness = None
            self._signer_exited = False

    async def _refresh_worker_census(self) -> None:
        """Continuously pin descendants so a crashed wrapper cannot orphan them."""
        proc = self._proc
        if proc is None:
            return
        while self._proc is proc and proc.returncode is None:
            _proc.refresh_process_tree(proc)
            await asyncio.sleep(0.1)

    async def _watch_signer(self) -> None:
        signer = self._signer
        if signer is None:
            return
        try:
            await signer.wait()
        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
            logger.debug("model signer watcher failed", exc_info=True)
        self._signer_exited = True
        if not self._closing and self._proc is not None:
            # Single-owner cleanup: do not race close() with a second
            # terminate/wait/kill sequence over mutable self._proc.
            self._closing = True
            task = self._cleanup_task
            if task is None or task.done():
                task = asyncio.create_task(self._close_same_loop())
                self._cleanup_task = task
            await asyncio.shield(task)

    async def _require_live_signer(self) -> None:
        """Fail startup if the signer exited before or during worker spawn."""
        if self._signer is None:
            return
        # Give a signer wait task whose process has already exited a chance to
        # publish that state before crossing the worker-spawn boundary.
        await asyncio.sleep(0)
        task = self._signer_watch_task
        if self._signer_exited or (task is not None and task.done()):
            raise SignerStartError("model signer exited during worker startup")

    async def _close_signer(self) -> None:
        signer = self._signer
        if signer is not None:
            try:
                await signer.close()
            except asyncio.CancelledError:
                raise
            except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
                logger.warning("model signer close failed", exc_info=True)
            else:
                if self._signer is signer:
                    self._signer = None
        task = self._signer_watch_task
        self._signer_watch_task = None
        if task is not None and task is not asyncio.current_task() and not self._signer_exited:
            task.cancel()
            await asyncio.wait({task}, timeout=1)
        self._signer_readiness = None
        self._signer_exited = False

    def _cleanup_worker_launch(self) -> None:
        launch = self._worker_launch
        self._worker_launch = None
        self._containment_confirmed = False
        if launch is not None:
            launch.close()

    def _cleanup_process_cwd(self) -> None:
        if self._codex_home_dir is not None:
            try:
                current = self._codex_home_dir.lstat()
                identity = (current.st_dev, current.st_ino)
                if stat.S_ISDIR(current.st_mode) and identity == self._codex_home_identity:
                    shutil.rmtree(self._codex_home_dir, ignore_errors=True)
            except OSError:
                pass
            self._codex_home_dir = None
            self._codex_home_identity = None
        if self._owned_skills_dir is not None:
            self._owned_skills_dir.cleanup()
            self._owned_skills_dir = None
            self._skills_dir = None

    def _close_worker_liveness(self) -> None:
        fd = self._worker_liveness_fd
        self._worker_liveness_fd = None
        if fd is not None:
            with suppress(OSError):
                os.close(fd)

    def _record_event(self, message: CodexMessage) -> None:
        self._recent_events.append(message)
        if len(self._recent_events) > 20:
            self._recent_events.pop(0)

    def _consume_turn_usage(self) -> dict[str, object] | None:
        """Return the finished turn's usage and advance the thread baseline
        so the next turn's delta excludes everything reported so far."""
        usage = self._last_turn_usage
        self._last_turn_usage = None
        if self._thread_usage_total_raw is not None:
            self._thread_usage_baseline_raw = self._thread_usage_total_raw
        return usage

    def _format_recent_events(self) -> list[CodexParams]:
        formatted: list[CodexParams] = []
        for message in self._recent_events[-8:]:
            params = message.get("params")
            item = params.get("item") if isinstance(params, dict) else None
            item_payload: CodexParams = item if isinstance(item, dict) else {}
            formatted.append(
                {
                    "method": message.get("method"),
                    "turnId": params.get("turnId") if isinstance(params, dict) else None,
                    "itemType": item_payload.get("type"),
                    "itemPhase": item_payload.get("phase"),
                    "itemId": item_payload.get("id"),
                    "callId": params.get("callId") if isinstance(params, dict) else None,
                    "tool": params.get("tool") if isinstance(params, dict) else None,
                }
            )
        return formatted

    async def _drain_turn_completed_tail(
        self,
        *,
        active_turn_id: str,
        message_buffers: dict[str, str],
        final_response: str,
    ) -> str:
        """Collect a trailing final-answer item that arrives after ``turn/completed``.

        Some Codex app-server turns emit ``turn/completed`` slightly before the
        terminal ``item/completed`` with ``phase="final_answer"``. Drain a
        short tail window so we don't lock in ``response=""`` when the final
        assistant item is still in flight.

        :param active_turn_id: The current turn id.
        :param message_buffers: Accumulated delta text keyed by item id.
        :param final_response: The response text accumulated so far.
        :returns: The best final response observed during the drain window.
        """
        deadline = time.monotonic() + _TURN_COMPLETED_DRAIN_SECONDS
        # A helper can outlive its spawning turn; defer its notifications and
        # blocking requests to the next turn (answering here would strand it).
        # Spawn items register their helper so that helper's events defer too.
        deferred: list[CodexMessage | HarnessTransportClosedError] = []
        spawned_in_drain: dict[str, str] = {}
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return final_response
                try:
                    message = await asyncio.wait_for(self._events.get(), timeout=remaining)
                except TimeoutError:
                    return final_response
                if isinstance(message, HarnessTransportClosedError):
                    # A completed turn remains successful when its process exits.
                    return final_response
                params = message.get("params", {})
                if not isinstance(params, dict):
                    self._record_event(message)
                    continue
                event_thread_id = _event_thread_id(params)
                if (
                    event_thread_id is not None
                    and event_thread_id != self.thread_id
                    and (
                        event_thread_id in self._child_threads
                        or event_thread_id in spawned_in_drain
                    )
                ):
                    deferred.append(message)
                    continue
                for child_thread_id, child_task in _spawned_child_tasks(
                    params.get("item")
                ).items():
                    if (
                        child_thread_id != self.thread_id
                        and child_thread_id not in self._child_threads
                    ):
                        spawned_in_drain.setdefault(child_thread_id, child_task)
                self._record_event(message)
                event_turn_id = params.get("turnId")
                if (
                    isinstance(event_turn_id, str)
                    and event_turn_id
                    and event_turn_id != active_turn_id
                ):
                    continue
                if message.get("method") == "item/agentMessage/delta":
                    item_id = params.get("itemId")
                    delta = params.get("delta")
                    if isinstance(item_id, str) and isinstance(delta, str) and delta:
                        prior = message_buffers.get(item_id, "")
                        message_buffers[item_id] = f"{prior}{delta}"
                        if not final_response:
                            final_response = message_buffers[item_id]
                    continue
                if message.get("method") != "item/completed":
                    continue
                item = params.get("item", {})
                if not isinstance(item, dict) or item.get("type") != "agentMessage":
                    continue
                phase, completed_text = _completed_agent_message_text(item, message_buffers)
                if phase == "commentary":
                    item_id = item.get("id")
                    if isinstance(item_id, str):
                        message_buffers.pop(item_id, None)
                    continue
                if phase == "final_answer" or phase is None:
                    final_response = completed_text
                if phase == "final_answer":
                    return final_response
        finally:
            # Requeue first so deferred helper events survive even if a
            # registration below raises.
            self._requeue_deferred_events(deferred)
            for child_thread_id, child_task in spawned_in_drain.items():
                if child_thread_id not in self._child_threads:
                    await self._register_child_thread(child_thread_id, task=child_task)

    def _requeue_deferred_events(
        self, deferred: list[CodexMessage | HarnessTransportClosedError]
    ) -> None:
        """Put drained helper events back ahead of later arrivals, in order.

        The tail drain reads from the shared queue, so helper messages it set
        aside must return before any that arrived afterwards; the next turn then
        delivers them in their original order.
        """
        if not deferred:
            return
        tail: list[CodexMessage | HarnessTransportClosedError] = []
        while not self._events.empty():
            tail.append(self._events.get_nowait())
        for message in deferred:
            self._events.put_nowait(message)
        for message in tail:
            self._events.put_nowait(message)

    async def _resolve_default_effort(self) -> str:
        """Resolve the thread's original configured or model-default effort."""
        if self._default_effort is not None:
            return self._default_effort
        # Null is a no-op for both settings/update and legacy turn/start.
        # Resolve an explicit value without replacing the thread or its history.
        if self._thread_model is not None:
            params: CodexParams = {"includeHidden": True}
            seen_cursors: set[str] = set()
            while True:
                response = await self._request("model/list", params.copy())
                result = response.get("result", {})
                for entry in result.get("data", []):
                    if entry.get("model") == self._thread_model:
                        effort = entry.get("defaultReasoningEffort")
                        if isinstance(effort, str) and effort:
                            self._default_effort = effort
                            return effort
                cursor = result.get("nextCursor")
                if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                    break
                seen_cursors.add(cursor)
                params["cursor"] = cursor
        raise RuntimeError(
            f"Cannot restore Codex default reasoning effort for {self._thread_model!r}: "
            "the app-server did not provide a default. Select an explicit effort or "
            "start a new session."
        )

    async def _child_thread_title(self, thread_id: str) -> str:
        """Read a helper's Codex nickname for its row label; cosmetic, so best-effort."""

        try:
            response = await asyncio.wait_for(
                self._request("thread/read", {"threadId": thread_id, "includeTurns": False}),
                timeout=_CODEX_CHILD_THREAD_READ_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 — a missing label must never fail the turn
            logger.info("Codex helper thread %s nickname unavailable: %s", thread_id, exc)
            return _CODEX_HELPER_TITLE_FALLBACK
        result = response.get("result")
        thread = result.get("thread") if isinstance(result, dict) else None
        nickname = thread.get("agentNickname") if isinstance(thread, dict) else None
        if isinstance(nickname, str) and nickname:
            return nickname
        return _CODEX_HELPER_TITLE_FALLBACK

    async def _register_child_thread(self, thread_id: str, *, task: str) -> _CodexChildThread:
        child = _CodexChildThread(
            thread_id=thread_id, title=await self._child_thread_title(thread_id), task=task
        )
        self._child_threads[thread_id] = child
        logger.info(
            "Codex helper thread %s spawned from thread %s (title=%r)",
            thread_id,
            self.thread_id,
            child.title,
        )
        return child

    async def _announce_child(
        self, child: _CodexChildThread, announced: set[str]
    ) -> AsyncIterator[ExecutorEvent]:
        """Emit the child's start marker once per turn.

        The runner mints the child session idempotently on the thread id but
        tracks children per turn, so a helper that outlives its spawning turn is
        re-announced in each later turn that carries its events. Only the first
        announcement carries the task, which seeds the child's transcript.
        """

        if child.thread_id in announced:
            return
        announced.add(child.thread_id)
        task = "" if child.announced else child.task
        child.announced = True
        yield SubAgentStarted(child_key=child.thread_id, title=child.title, task=task)

    async def _finish_child(
        self,
        child: _CodexChildThread,
        announced: set[str],
        *,
        ok: bool,
        summary: str,
    ) -> AsyncIterator[ExecutorEvent]:
        # A helper finishes once per turn. A terminal collab snapshot and the
        # helper's own ``turn/completed`` can both arrive; ``turn/started``
        # clears this flag to reopen the child for its next turn.
        if child.finished:
            return
        async for event in self._announce_child(child, announced):
            yield event
        child.finished = True
        logger.info(
            "Codex helper thread %s finished (ok=%s) while thread %s turn %s was active",
            child.thread_id,
            ok,
            self.thread_id,
            self.active_turn_id,
        )
        yield SubAgentCompleted(child_key=child.thread_id, ok=ok, summary=summary)

    async def _observe_parent_item(
        self, item: CodexParams, announced: set[str]
    ) -> AsyncIterator[ExecutorEvent]:
        """Register helpers a spawn item names and close out ones its snapshot ends."""

        item_type = item.get("type")
        if item_type == _CODEX_COLLAB_ITEM_TYPE:
            prompt = item.get("prompt")
            task = prompt if isinstance(prompt, str) else ""
            for thread_id in _collab_child_thread_ids(item):
                if thread_id == self.thread_id:
                    continue
                child = self._child_threads.get(thread_id)
                if child is None:
                    child = await self._register_child_thread(thread_id, task=task)
                async for event in self._announce_child(child, announced):
                    yield event
            for thread_id, state in _collab_agent_states(item).items():
                child = self._child_threads.get(thread_id)
                if child is None or child.finished:
                    continue
                agent_status = state.get("status")
                failed = agent_status in _CODEX_COLLAB_FAILED_STATUSES
                if not failed and agent_status not in _CODEX_COLLAB_FINISHED_STATUSES:
                    continue
                message = state.get("message")
                summary = message if isinstance(message, str) and message else child.last_message
                async for event in self._finish_child(
                    child, announced, ok=not failed, summary=summary
                ):
                    yield event
            return
        if item_type == _CODEX_SUBAGENT_ACTIVITY_ITEM_TYPE and item.get("kind") == "started":
            thread_id = item.get("agentThreadId")
            if not isinstance(thread_id, str) or not thread_id or thread_id == self.thread_id:
                return
            child = self._child_threads.get(thread_id)
            if child is None:
                child = await self._register_child_thread(thread_id, task="")
            async for event in self._announce_child(child, announced):
                yield event

    async def _route_child_event(
        self,
        method: str | None,
        params: CodexParams,
        child: _CodexChildThread,
        announced: set[str],
    ) -> AsyncIterator[ExecutorEvent]:
        """Translate a helper thread's notification into child-directed events.

        Only the helper's tool items and its turn outcome are surfaced; its text
        deltas, reasoning and token usage stay out of the parent's stream and
        accounting.
        """

        if method == "turn/started":
            # A new helper turn (e.g. after ``send_input``) reopens the child.
            child.finished = False
            child.last_message = ""
            async for event in self._announce_child(child, announced):
                yield event
            return
        if method in ("item/started", "item/completed"):
            item = params.get("item")
            if not isinstance(item, dict):
                return
            # A helper spawning helpers of its own attaches them to this session.
            async for event in self._observe_parent_item(item, announced):
                yield event
            request = _codex_builtin_tool_request(item)
            if request is not None:
                call_id = request.metadata["call_id"]
                if isinstance(call_id, str) and call_id not in child.tool_call_ids:
                    child.tool_call_ids.add(call_id)
                    async for event in self._announce_child(child, announced):
                        yield event
                    yield SubAgentToolCall(
                        child_key=child.thread_id,
                        call_id=call_id,
                        name=request.name,
                        args=request.args,
                    )
            if method == "item/completed" and item.get("type") == "agentMessage":
                text = item.get("text")
                if isinstance(text, str) and text and item.get("phase") != "commentary":
                    child.last_message = text
            return
        if method == "turn/completed":
            turn = params.get("turn")
            turn_status = _codex_turn_status(turn)
            summary = child.last_message
            if turn_status == "failed":
                error = turn.get("error") if isinstance(turn, dict) else None
                summary = str(error) if error else summary
            async for event in self._finish_child(
                child, announced, ok=turn_status != "failed", summary=summary
            ):
                yield event
            return
        if method == "turn/failed":
            if params.get("willRetry") is True:
                return
            turn = params.get("turn")
            error_text = str(
                params.get("message")
                or (turn.get("error") if isinstance(turn, dict) else None)
                or "Codex helper turn failed"
            )
            async for event in self._finish_child(child, announced, ok=False, summary=error_text):
                yield event

    async def _answer_child_request(
        self,
        message: CodexMessage,
        method: str | None,
        params: CodexParams,
        child: _CodexChildThread,
        announced: set[str],
    ) -> AsyncIterator[ExecutorEvent]:
        """Answer a helper thread's server-initiated request.

        A request carries an ``id`` and blocks the helper (and any parent
        ``wait`` on it) until it is answered, so it must never be dropped the
        way a notification can. A dynamic tool call runs the Omnigent tool and
        shows a child tool card; any other request is refused so the helper
        fails fast instead of hanging.
        """

        result: CodexToolResult
        if method == "item/tool/call":
            raw_call_id = params.get("callId")
            raw_tool_name = params.get("tool")
            if not isinstance(raw_call_id, str) or not isinstance(raw_tool_name, str):
                result = {"error": "Codex helper tool call missing callId or tool"}
            else:
                tool_args = params.get("arguments", {})
                if not isinstance(tool_args, dict):
                    tool_args = {}
                if raw_call_id not in child.tool_call_ids:
                    child.tool_call_ids.add(raw_call_id)
                    async for event in self._announce_child(child, announced):
                        yield event
                    yield SubAgentToolCall(
                        child_key=child.thread_id,
                        call_id=raw_call_id,
                        name=raw_tool_name,
                        args=tool_args,
                    )
                result = await self._execute_dynamic_tool(raw_tool_name, tool_args)
        else:
            await self._send_error_response(
                int(message["id"]), f"Codex helper request {method!r} is not supported"
            )
            return
        await self._send_response(int(message["id"]), _dynamic_tool_result_payload(result))

    async def run_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        model: str | None,
        cwd: str,
        sandbox: str,
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        await self.start()
        assert self._proc is not None
        if self._containment_confirmed:
            sandbox = "danger-full-access"
        self.policy_sandbox = sandbox

        self._native_progress_observed = self._reader_started_turn != self._reader_completed_turn

        # Fresh turn: forget any prior turn's gateway-error signals and clear
        # the shared watchdog slot so a resolved earlier failure can't be
        # misattributed to this turn.
        self._pending_fatal_gateway_error = None
        self._saw_retries_exhausted = False
        self._fatal_gateway_error = None
        self._saw_connection_retry = False
        native_forwarder_health.note_post_success()

        if self._signer is not None:
            # Before thread/start: the model signer refuses remote image URLs, and a thread
            # started for a turn that then fails would be resumed empty.
            _refuse_remote_latest_image(messages)
        is_new_thread = self.thread_id is None
        if is_new_thread:
            params: CodexParams = {
                "approvalPolicy": "never",
                "cwd": cwd,
                "model": model,
                "sandbox": sandbox,
            }
            if self._thread_model_provider is not None:
                params["modelProvider"] = self._thread_model_provider
            if system_prompt:
                params["developerInstructions"] = system_prompt
            if tools:
                params["dynamicTools"] = _dynamic_tool_specs(tools)
            if tools or self._disable_native_tools:
                tool_config: CodexParams = {
                    "features.unified_exec": False,
                }
                if self._supports_direct_tool_namespaces:
                    # Code Mode flattens dynamic image results into strings.
                    tool_config["features.code_mode.direct_only_tool_namespaces"] = ["functions"]
                if self._disable_native_tools:
                    tool_config["features.shell_tool"] = False
                params["config"] = tool_config
            if self.thread_start_settings is not None:
                params.update(await self.thread_start_settings(self))
            response = await self._request("thread/start", params)
            thread = response.get("result", {}).get("thread", {})
            raw_thread_id = thread.get("id")
            # The Codex App Server is required to return a thread id
            # on ``thread/start``. Propagate ``None`` so the assert
            # below fails loud for a protocol violation instead of
            # silently carrying an empty-string thread id.
            self.thread_id = raw_thread_id if isinstance(raw_thread_id, str) else None
            # Fresh thread: forget the prior thread's applied effort so the
            # settings update below re-sends it for this thread.
            self._applied_effort = None
            raw_default_effort = response.get("result", {}).get("reasoningEffort")
            self._default_effort = (
                raw_default_effort
                if isinstance(raw_default_effort, str) and raw_default_effort
                else None
            )
            raw_model = response.get("result", {}).get("model")
            self._thread_model = raw_model if isinstance(raw_model, str) and raw_model else model
            # Fresh thread: cumulative usage counters restart at zero.
            self._thread_usage_total_raw = None
            self._thread_usage_baseline_raw = None
            self._last_turn_usage = None

        assert self.thread_id is not None
        latest_user_content = _extract_latest_user_content(messages)
        goal_objective = _goal_objective_from_content(latest_user_content)
        if goal_objective is not None:
            # Reject over-long objectives here so the app-server's raw
            # JSON-RPC -32600 error never reaches the user.
            length_error = _goal_objective_length_error(goal_objective)
            if length_error is not None:
                yield ExecutorError(message=length_error)
                return
        prompt_messages = messages
        if goal_objective is not None:
            await self._request(
                "thread/goal/set",
                {
                    "threadId": self.thread_id,
                    "objective": goal_objective,
                },
            )
            # A reset thread still needs prior history, with the command
            # replaced by the clean objective sent to Codex.
            prompt_messages = [message.copy() for message in messages]
            for message in reversed(prompt_messages):
                if message.get("role") == "user":
                    message["content"] = goal_objective
                    break
        after_interrupt = self._interruption_marker_pending
        prompt = _prompt_for_turn(
            prompt_messages,
            is_new_thread=is_new_thread,
            after_interrupt=after_interrupt,
            inline_images_only=self._signer is not None,
        )
        if isinstance(prompt, list):
            turn_input = _to_codex_input_items(prompt)
        else:
            turn_input = [{"type": "text", "text": prompt}]
        # Newer Codex app-server builds apply reasoning effort through
        # ``thread/settings/update``. Older supported builds reject that RPC but
        # accept the same ``effort`` / ``summary`` fields on ``turn/start``.
        # Prefer the persistent thread setting and fall back only for that
        # explicit protocol-version mismatch.
        effort_via_turn_start = False
        effort = reasoning_effort
        if reasoning_effort != self._applied_effort:
            if effort is None:
                effort = await self._resolve_default_effort()
            try:
                await self._request(
                    "thread/settings/update",
                    {
                        "threadId": self.thread_id,
                        "effort": effort,
                        "summary": "detailed",
                    },
                )
            except RuntimeError as exc:
                error_text = str(exc)
                unsupported_settings_update = (
                    "thread/settings/update" in error_text and "unknown variant" in error_text
                )
                if not unsupported_settings_update:
                    raise
                logger.info(
                    "Codex app-server does not support thread/settings/update; "
                    "falling back to turn/start effort."
                )
                effort_via_turn_start = True
            else:
                self._applied_effort = reasoning_effort
        turn_params: CodexParams = {
            "threadId": self.thread_id,
            "input": turn_input,
        }
        if effort_via_turn_start:
            turn_params["effort"] = effort
            turn_params["summary"] = "detailed"
        start_response = await self._request(
            "turn/start",
            turn_params,
        )
        if after_interrupt:
            self._interruption_marker_pending = False
        if effort_via_turn_start:
            self._applied_effort = reasoning_effort
        raw_active_turn_id = start_response.get("result", {}).get("turn", {}).get("id")
        if not isinstance(raw_active_turn_id, str) or not raw_active_turn_id:
            yield ExecutorError(message="Codex App Server did not return a turn id")
            return
        active_turn_id: str = raw_active_turn_id
        self.active_turn_id = active_turn_id

        retained_events: list[CodexMessage | HarnessTransportClosedError] = []
        retaining_current_turn = False
        while not self._events.empty():
            queued_message = self._events.get_nowait()
            if isinstance(queued_message, HarnessTransportClosedError):
                retained_events.append(queued_message)
                continue
            queued_turn_id: str | None = None
            queued_params = queued_message.get("params")
            if isinstance(queued_params, dict):
                # A helper's events are never a stale tail of the prior turn.
                queued_thread_id = _event_thread_id(queued_params)
                if (
                    queued_thread_id is not None
                    and queued_thread_id != self.thread_id
                    and queued_thread_id in self._child_threads
                ):
                    retained_events.append(queued_message)
                    continue
                raw_queued_turn_id = queued_params.get("turnId")
                if raw_queued_turn_id is None:
                    queued_turn = queued_params.get("turn")
                    if isinstance(queued_turn, dict):
                        raw_queued_turn_id = queued_turn.get("id")
                if isinstance(raw_queued_turn_id, str):
                    queued_turn_id = raw_queued_turn_id
            if queued_turn_id is not None and queued_turn_id == active_turn_id:
                retaining_current_turn = True
            if retaining_current_turn:
                retained_events.append(queued_message)
        for queued_message in retained_events:
            self._events.put_nowait(queued_message)

        message_buffers: dict[str, str] = {}
        last_reasoning_item_id: str | None = None
        pending_tool_results: dict[str, _PendingToolResult] = {}
        observed_builtin_tool_ids: set[str] = set()
        completed_builtin_tool_ids: set[str] = set()
        active_builtin_tools: dict[str, str] = {}
        final_response = ""
        observed_turn_id: str | None = None
        announced_children: set[str] = set()
        last_progress_at = time.monotonic()
        last_event_at = last_progress_at
        last_warning_at = last_progress_at

        def _warn_if_idle() -> None:
            nonlocal last_warning_at
            now = time.monotonic()
            if now - max(last_progress_at, last_warning_at) < _TURN_EVENT_WARN_SECONDS:
                return
            last_warning_at = now
            pending_tools = [
                {"call_id": call_id, "name": pending.name, "status": pending.status.value}
                for call_id, pending in pending_tool_results.items()
            ]
            logger.warning(
                "Codex turn %s has been idle for %ds without model/tool progress "
                "(thread_id=%s last_event_age_s=%d active_builtin_tools=%s "
                "pending_tool_results=%s); still waiting.",
                active_turn_id,
                int(now - last_progress_at),
                self.thread_id,
                int(now - last_event_at),
                active_builtin_tools,
                pending_tools,
            )

        def _event_turn_matches(params: CodexParams) -> bool:
            nonlocal active_turn_id, observed_turn_id
            raw_event_turn_id = params.get("turnId")
            # Missing turnId means the event is not scoped to a turn
            # (e.g. global notifications); treat it as matching the
            # current turn.
            if not isinstance(raw_event_turn_id, str) or not raw_event_turn_id:
                return True
            event_turn_id: str = raw_event_turn_id
            if event_turn_id == active_turn_id:
                observed_turn_id = event_turn_id
                return True
            if observed_turn_id is None:
                # Only the parent thread may rewrite the active turn id; an
                # event from an unregistered helper thread must not be adopted.
                event_thread_id = _event_thread_id(params)
                if event_thread_id is not None and event_thread_id != self.thread_id:
                    return False
                # A first event that *terminates* the turn (final-answer
                # item) is almost certainly a stale tail from the prior
                # turn, not a Codex-quirk rewrite. Drop it instead of
                # adopting it as the new turn's response.
                item = params.get("item")
                if isinstance(item, dict) and item.get("phase") == "final_answer":
                    logger.info(
                        "Codex dropping stale final-answer event (turn_id=%s, active_turn_id=%s).",
                        event_turn_id,
                        active_turn_id,
                    )
                    return False
                # Diagnostic: dump recent events alongside adopt so
                # CI logs surface the full event sequence.
                logger.info(
                    "Codex turn/start returned turn_id=%s but first event used "
                    "turn_id=%s; adopting observed id. recent_events=%s",
                    active_turn_id,
                    event_turn_id,
                    self._format_recent_events(),
                )
                active_turn_id = event_turn_id
                self.active_turn_id = event_turn_id
                observed_turn_id = event_turn_id
                return True
            return False

        try:
            while True:
                _warn_if_idle()
                event_task = asyncio.ensure_future(self._events.get())
                fatal_gateway_error: _CodexGatewayError | None = None
                # Poll on the shorter of the two intervals so a fatal gateway
                # error set mid-wait is acted on promptly; when a test shrinks
                # the warn window below the poll interval, poll at the warn
                # window so the warning cadence is preserved.
                poll_interval = min(_TURN_EVENT_POLL_SECONDS, _TURN_EVENT_WARN_SECONDS)
                try:
                    while True:
                        done, _ = await asyncio.wait({event_task}, timeout=poll_interval)
                        if event_task in done:
                            break
                        # The stderr loop sets this once the CLI has exhausted
                        # its retries on an auth-class gateway rejection. Fail
                        # fast with the real cause rather than stalling to the
                        # idle watchdog on a turn that will never emit events.
                        if self._fatal_gateway_error is not None:
                            fatal_gateway_error = self._fatal_gateway_error
                            break
                        _warn_if_idle()
                except BaseException:
                    event_task.cancel()
                    with suppress(BaseException):
                        await event_task
                    raise
                if fatal_gateway_error is not None:
                    event_task.cancel()
                    with suppress(BaseException):
                        await event_task
                    await self._interrupt_failed_turn("auth-failure")
                    if (
                        fatal_gateway_error.code == 401
                        and self._provider_auth_authority is not None
                    ):
                        host, profile = self._provider_auth_authority
                        raise ProviderAuthRequired.for_authority(host, profile)
                    yield ExecutorError(
                        message=fatal_gateway_error.detail(model=model), retryable=False
                    )
                    return
                message = event_task.result()
                if isinstance(message, HarnessTransportClosedError):
                    raise message

                last_event_at = time.monotonic()
                self._record_event(message)
                raw_method = message.get("method")
                method: str | None = raw_method if isinstance(raw_method, str) else None
                params = message.get("params", {})

                if isinstance(params, dict):
                    event_thread_id = _event_thread_id(params)
                    child_thread = (
                        self._child_threads.get(event_thread_id)
                        if event_thread_id is not None and event_thread_id != self.thread_id
                        else None
                    )
                    if child_thread is not None:
                        if message.get("id") is None:
                            # Notifications translate into the helper's row events.
                            async for child_event in self._route_child_event(
                                method, params, child_thread, announced_children
                            ):
                                yield child_event
                            continue
                        # A helper's server->client request must be answered, or
                        # the helper (and any parent waiting on it) blocks forever.
                        async for child_event in self._answer_child_request(
                            message, method, params, child_thread, announced_children
                        ):
                            yield child_event
                        continue

                if method == "item/started":
                    if not _event_turn_matches(params):
                        continue
                    item = params.get("item", {})
                    if not isinstance(item, dict):
                        continue
                    async for child_event in self._observe_parent_item(item, announced_children):
                        yield child_event
                    if item.get("type") in ("reasoning", "agentMessage"):
                        last_progress_at = time.monotonic()
                    request = _codex_builtin_tool_request(item)
                    if request is not None:
                        call_id = request.metadata["call_id"]
                        if isinstance(call_id, str) and call_id not in observed_builtin_tool_ids:
                            observed_builtin_tool_ids.add(call_id)
                            active_builtin_tools[call_id] = request.name
                            last_progress_at = time.monotonic()
                            yield request
                    continue

                if method == "item/commandExecution/outputDelta":
                    # Late output from a previous command must never adopt its turn ID.
                    if params.get("turnId") == active_turn_id and params.get("delta"):
                        last_progress_at = time.monotonic()
                    continue

                if (
                    self.elicitation_handler is not None
                    and "id" in message
                    and method in _relayable_elicitation_methods()
                ):
                    await self._relay_elicitation_request(message)
                    last_progress_at = time.monotonic()
                    continue

                if method == "item/tool/call":
                    if not _event_turn_matches(params):
                        continue
                    raw_call_id = params.get("callId")
                    raw_tool_name = params.get("tool")
                    # ``item/tool/call`` without a callId/tool is a
                    # protocol violation from the Codex App Server;
                    # skip rather than registering a pending result
                    # under an empty key.
                    if not isinstance(raw_call_id, str) or not isinstance(raw_tool_name, str):
                        continue
                    last_progress_at = time.monotonic()
                    call_id: str = raw_call_id
                    tool_name: str = raw_tool_name
                    tool_args = params.get("arguments", {})
                    if not isinstance(tool_args, dict):
                        tool_args = {}
                    started = time.monotonic()
                    yield ToolCallRequest(
                        name=tool_name,
                        args=tool_args,
                        metadata={"call_id": call_id},
                    )
                    result = await self._execute_dynamic_tool(tool_name, tool_args)
                    classification = classify_tool_result(result)
                    duration_ms = (time.monotonic() - started) * 1000
                    pending_tool_results[call_id] = _PendingToolResult(
                        name=tool_name,
                        result=result,
                        status=classification.status,
                        error=classification.error,
                        duration_ms=duration_ms,
                    )
                    logger.info(
                        "Codex dynamic tool result: turn_id=%s call_id=%s "
                        "tool=%s status=%s result=%s",
                        active_turn_id,
                        call_id,
                        tool_name,
                        classification.status.value,
                        _result_text(result),
                    )
                    await self._send_response(
                        int(message["id"]),
                        _dynamic_tool_result_payload(result),
                    )
                    last_progress_at = time.monotonic()
                    yield ToolCallComplete(
                        name=tool_name,
                        status=classification.status,
                        result=result,
                        error=classification.error,
                        duration_ms=duration_ms,
                        metadata={"call_id": call_id},
                    )
                    continue

                if method == "item/agentMessage/delta":
                    if not _event_turn_matches(params):
                        continue
                    raw_item_id = params.get("itemId")
                    raw_delta = params.get("delta")
                    if not isinstance(raw_item_id, str) or not isinstance(raw_delta, str):
                        continue
                    if not raw_delta:
                        continue
                    last_progress_at = time.monotonic()
                    item_id: str = raw_item_id
                    delta: str = raw_delta
                    prior = message_buffers.get(item_id)
                    message_buffers[item_id] = (prior if prior is not None else "") + delta
                    yield TextChunk(text=delta)
                    continue

                if method in ("item/reasoning/textDelta", "item/reasoning/summaryTextDelta"):
                    if not _event_turn_matches(params):
                        continue
                    raw_reasoning_delta = params.get("delta")
                    if not isinstance(raw_reasoning_delta, str) or not raw_reasoning_delta:
                        continue
                    last_progress_at = time.monotonic()
                    # Each reasoning paragraph streams as its own item, so a
                    # new itemId marks a paragraph boundary. Surface it as a
                    # reasoning_started marker: downstream reducers flush the
                    # prior paragraph's held tail and insert a separator.
                    raw_reasoning_item_id = params.get("itemId")
                    if isinstance(raw_reasoning_item_id, str) and raw_reasoning_item_id:
                        if (
                            last_reasoning_item_id is not None
                            and raw_reasoning_item_id != last_reasoning_item_id
                        ):
                            yield ReasoningChunk(delta="", event_type="reasoning_started")
                        last_reasoning_item_id = raw_reasoning_item_id
                    yield ReasoningChunk(delta=raw_reasoning_delta, event_type="reasoning_text")
                    continue

                if method == "item/completed":
                    if not _event_turn_matches(params):
                        continue
                    item = params.get("item", {})
                    if not isinstance(item, dict):
                        continue
                    async for child_event in self._observe_parent_item(item, announced_children):
                        yield child_event
                    raw_item_type = item.get("type")
                    item_type: str | None = (
                        raw_item_type if isinstance(raw_item_type, str) else None
                    )
                    if item_type in ("reasoning", "agentMessage"):
                        last_progress_at = time.monotonic()
                    builtin_completion = _codex_builtin_tool_completion(item)
                    if builtin_completion is not None:
                        call_id = builtin_completion.metadata["call_id"]
                        if not isinstance(call_id, str) or call_id in completed_builtin_tool_ids:
                            continue
                        completed_builtin_tool_ids.add(call_id)
                        active_builtin_tools.pop(call_id, None)
                        last_progress_at = time.monotonic()
                        # The start remains a live in-progress observation. Re-emit
                        # its completed form here because the relay deliberately
                        # persists only completed function calls.
                        request = _codex_builtin_tool_request(item, completed=True)
                        if request is not None:
                            observed_builtin_tool_ids.add(call_id)
                            yield request
                        yield builtin_completion
                        continue
                    if item_type == "agentMessage":
                        raw_completed_id = item.get("id")
                        if not isinstance(raw_completed_id, str):
                            continue
                        completed_item_id: str = raw_completed_id
                        raw_completed_text = item.get("text")
                        completed_text: str = (
                            raw_completed_text if isinstance(raw_completed_text, str) else ""
                        )
                        if completed_item_id not in message_buffers and completed_text:
                            message_buffers[completed_item_id] = completed_text
                            yield TextChunk(text=completed_text)
                        phase, completed_text = _completed_agent_message_text(
                            item, message_buffers
                        )
                        if phase == "commentary":
                            message_buffers.pop(completed_item_id, None)
                            continue
                        if phase == "final_answer" or phase is None:
                            final_response = completed_text
                        if phase == "final_answer":
                            # Diagnostic: log response head + turn id so
                            # ghost-events surface in CI logs.
                            logger.info(
                                "Codex TurnComplete: turn_id=%s response_head=%r",
                                active_turn_id,
                                final_response[:120],
                            )
                            turn_usage = self._consume_turn_usage()
                            _notify_usage_from_dict(model=model, usage=turn_usage)
                            yield TurnComplete(response=final_response, usage=turn_usage)
                            return
                        continue
                    if item_type == "dynamicToolCall":
                        raw_dyn_call_id = item.get("id")
                        if not isinstance(raw_dyn_call_id, str):
                            continue
                        pending_tool_results.pop(raw_dyn_call_id, None)
                        last_progress_at = time.monotonic()
                        continue

                if method == "thread/tokenUsage/updated":
                    total_raw = _extract_codex_thread_total_usage(params)
                    if total_raw is not None:
                        self._thread_usage_total_raw = total_raw
                        self._last_turn_usage = _codex_turn_usage_from_totals(
                            total_raw, self._thread_usage_baseline_raw, model
                        )
                    else:
                        # No cumulative breakdown — fall back to the newest
                        # request's ``last`` (under-reports multi-request turns).
                        self._last_turn_usage = _extract_codex_last_turn_usage(params, model)
                    # context_tokens is window fill: a snapshot of the latest
                    # request from ``last``, carried alongside the billing
                    # figures so the occupancy meter reads it rather than the
                    # summable ``total_tokens``.
                    if self._last_turn_usage is not None:
                        context_tokens = _extract_codex_context_tokens(params)
                        if context_tokens is not None:
                            self._last_turn_usage["context_tokens"] = context_tokens
                    continue

                if method == "turn/completed":
                    turn = params.get("turn", {})
                    raw_completed_turn_id = turn.get("id")
                    completed_turn_id: str | None = (
                        raw_completed_turn_id
                        if isinstance(raw_completed_turn_id, str) and raw_completed_turn_id
                        else None
                    )
                    if completed_turn_id is not None and completed_turn_id != active_turn_id:
                        logger.warning(
                            "Codex emitted turn/completed for unexpected "
                            "turn_id=%s while active_turn_id=%s",
                            completed_turn_id,
                            active_turn_id,
                        )
                        continue
                    if _codex_turn_status(turn) in (None, "completed"):
                        # The model answered, so a certificate failure printed at
                        # launch no longer describes this process's egress.
                        self._certificate_failure = None
                    if not final_response:
                        final_response = _latest_buffered_agent_message(message_buffers)
                    if not final_response and _codex_turn_status(turn) != "interrupted":
                        final_response = await self._drain_turn_completed_tail(
                            active_turn_id=active_turn_id,
                            message_buffers=message_buffers,
                            final_response=final_response,
                        )
                    turn_usage = self._consume_turn_usage()
                    _notify_usage_from_dict(model=model, usage=turn_usage)
                    yield TurnComplete(response=final_response, usage=turn_usage)
                    return

                if method == "turn/failed":
                    if isinstance(params, dict) and params.get("willRetry") is True:
                        continue
                    turn = params.get("turn", {}) if isinstance(params, dict) else {}
                    raw_failed_turn_id = turn.get("id")
                    failed_turn_id: str | None = (
                        raw_failed_turn_id
                        if isinstance(raw_failed_turn_id, str) and raw_failed_turn_id
                        else None
                    )
                    if failed_turn_id is not None and failed_turn_id != active_turn_id:
                        continue
                    error_text = str(
                        params.get("message")
                        or turn.get("error")
                        or "Codex App Server turn failed"
                    )
                    # Only a connection-level failure is the certificate's doing;
                    # a tool or provider error keeps its own retryable text.
                    if self._certificate_failure is not None and (
                        self._saw_connection_retry or is_connection_failure_text(error_text)
                    ):
                        yield self._certificate_error(model, codex_error=error_text)
                        return
                    # turn/failed is a provider/runtime-level turn error
                    # (e.g. tool exit code, transient provider issue) —
                    # mark retryable so the workflow's retry policy
                    # reissues instead of surfacing as permanent.
                    yield ExecutorError(message=error_text, retryable=True)
                    return

                if method == "error":
                    if isinstance(params, dict) and params.get("willRetry") is True:
                        if is_connection_retry(params):
                            # Codex retries a connection failure indefinitely:
                            # name it for the idle watchdog, and fail fast once
                            # the launcher has already reported the certificate.
                            self._saw_connection_retry = True
                            native_forwarder_health.record_transport_failure(
                                connection_retry_detail(params)
                            )
                            if self._certificate_failure is not None:
                                await self._interrupt_failed_turn("certificate-failure")
                                yield self._certificate_error(model)
                                return
                        continue
                    # JSON-RPC-shaped error frames from the app server
                    # carry ``code`` / ``message`` / ``data``. Some error
                    # paths populate only ``code``+``data`` and leave
                    # ``message`` empty, which used to surface as the
                    # bare fallback ``"Codex App Server error"`` —
                    # giving the user no indication of WHY codex failed.
                    # Always emit every populated field so a config
                    # mismatch (e.g. a Claude model name passed to a
                    # codex harness, an invalid profile) gets a full
                    # diagnostic trail.
                    detail = _format_codex_error_params(params)
                    if self._recent_stderr:
                        detail = f"{detail}; stderr: {' | '.join(self._recent_stderr[-5:])}"
                    # method==error from the app server is a runtime
                    # failure (often a tool-execution or provider issue,
                    # e.g. a bash printf failure); treat as retryable.
                    yield ExecutorError(message=detail, retryable=True)
                    return
        finally:
            if self.active_turn_id == active_turn_id:
                self.active_turn_id = None

    async def enqueue_message(self, content: CodexEnqueuedContent) -> bool:
        if self.thread_id is None or self.active_turn_id is None:
            return False
        if isinstance(content, str):
            text = content
        else:
            text = json.dumps(content, ensure_ascii=True)
        try:
            response = await self._request(
                "turn/steer",
                {
                    "threadId": self.thread_id,
                    "expectedTurnId": self.active_turn_id,
                    "input": [
                        {
                            "type": "text",
                            "text": text,
                        }
                    ],
                },
            )
        except Exception as exc:  # noqa: BLE001 — steer is best-effort; any failure surfaces as False
            logger.debug("Codex turn/steer failed: %s", exc)
            return False

        turn_id = str(response.get("result", {}).get("turnId") or self.active_turn_id)
        if turn_id:
            self.active_turn_id = turn_id
        return True

    async def interrupt_turn(self) -> bool:
        turn_id = self.active_turn_id
        if self.thread_id is None:
            return False
        # Arming without an active turn is harmless: the marker is sent only if history holds it.
        self._interruption_marker_pending = True
        if turn_id is None:
            return False
        if turn_id in (self._interrupted_turn_id, self._reader_completed_turn):
            return True
        self._interrupted_turn_id = turn_id
        try:
            await self._request(
                "turn/interrupt",
                {
                    "threadId": self.thread_id,
                    "turnId": turn_id,
                },
            )
        except BaseException:
            if self._interrupted_turn_id == turn_id:
                self._interrupted_turn_id = None
            raise
        return True

    async def _interrupt_failed_turn(self, cause: str) -> None:
        """Best-effort interrupt of a turn the head is about to fail on *cause*."""
        try:
            await asyncio.wait_for(self.interrupt_turn(), timeout=0.5)
        except Exception as exc:  # noqa: BLE001 — interrupt is best-effort
            logger.debug("Codex %s turn interrupt failed: %s", cause, exc)

    def _certificate_error(
        self, model: str | None, *, codex_error: str | None = None
    ) -> ExecutorError:
        """The terminal error for a turn blocked by the launcher-reported certificate failure."""
        assert self._certificate_failure is not None
        return ExecutorError(
            message=certificate_failure_message(
                self._certificate_failure, model=model, codex_error=codex_error
            ),
            retryable=False,
            code=CERTIFICATE_FAILURE_CODE,
            title=CERTIFICATE_FAILURE_TITLE,
            remediation=CERTIFICATE_REMEDIATION,
        )

    async def _relay_elicitation_request(self, message: CodexMessage) -> None:
        """Answer one app-server approval/elicitation request via :attr:`elicitation_handler`."""
        from omnigent.server.routes._codex_elicitation import parse_codex_elicitation_request

        assert self.elicitation_handler is not None
        try:
            request = parse_codex_elicitation_request(message)
        except OmnigentError as exc:
            await self._send_message(
                {"id": message["id"], "error": {"code": -32602, "message": str(exc)}}
            )
            return
        if not request.is_blocking:
            # Waiting on an optional question's card would stop this loop reading the turn.
            body = request.build_response(ElicitationResult(action="decline"))
            await self._send_message({"id": request.request_id, "result": body})
            return
        result = await self.elicitation_handler(f"elicit_{secrets.token_hex(16)}", request.params)
        try:
            body = request.build_response(result)
        except OmnigentError as exc:
            logger.warning("Declining %s: unusable approval reply (%s)", request.method, exc)
            result = ElicitationResult(action="decline")
            body = request.build_response(result)
        await self._send_message({"id": request.request_id, "result": body})
        if result.action == "decline" and request.interrupts_on_decline:
            # A rejected approval stops the turn, as it does for codex-native.
            await self._interrupt_failed_turn("approval-declined")

    async def _execute_dynamic_tool(
        self,
        tool_name: str,
        tool_args: ToolArgs,
    ) -> CodexToolResult:
        if self._tool_executor is None:
            return {"error": f"No tool executor available for '{tool_name}'"}
        try:
            raw = self._tool_executor(tool_name, tool_args)
            resolved: CodexToolResult = await raw if isinstance(raw, Awaitable) else raw
            if isinstance(resolved, dict):
                return resolved
            return {"result": resolved}
        except Exception as exc:  # noqa: BLE001 — tool errors are surfaced to Codex via the JSON response envelope
            return {"error": str(exc)}

    async def _request(self, method: str, params: CodexParams) -> CodexMessage:
        if self._transport_error is not None:
            raise self._transport_error
        request_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        future: asyncio.Future[CodexMessage] = loop.create_future()
        self._pending_requests[request_id] = future
        try:
            try:
                await self._send_message(
                    {
                        "id": request_id,
                        "method": method,
                        "params": params,
                    }
                )
            except Exception as exc:
                if self._transport_error is not None:
                    raise self._transport_error from exc
                raise
            response = await future
        finally:
            self._pending_requests.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()
        error = response.get("error")
        if error:
            raise RuntimeError(str(error))
        return response

    async def _send_response(self, request_id: int, result: CodexParams) -> None:
        await self._send_message(
            {
                "id": request_id,
                "result": result,
            }
        )

    async def _send_error_response(self, request_id: int, message: str) -> None:
        """Refuse a server-initiated request with a JSON-RPC error.

        A tool-result payload can read as a successful result for a non-tool
        request, so an unsupported request gets an explicit refusal instead.
        """
        # -32601 is the JSON-RPC "method not found" code.
        await self._send_message({"id": request_id, "error": {"code": -32601, "message": message}})

    async def _send_message(self, payload: CodexMessage) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        async with self._stdin_lock:
            self._proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            await self._proc.stdin.drain()

    @staticmethod
    async def _iter_stream_chunks(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
        while True:
            chunk = await stream.read(_STREAM_READ_CHUNK_SIZE)
            if not chunk:
                break
            yield chunk

    @staticmethod
    async def _iter_stream_lines(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
        buffer = bytearray()
        async for chunk in _CodexAppServerSession._iter_stream_chunks(stream):
            buffer.extend(chunk)
            while True:
                newline_index = buffer.find(b"\n")
                if newline_index < 0:
                    break
                line = bytes(buffer[: newline_index + 1])
                del buffer[: newline_index + 1]
                yield line
        if buffer:
            yield bytes(buffer)

    def _note_native_activity(self, message: CodexMessage) -> None:
        """Retain replay hazards even when an RPC reply has not arrived yet."""
        method = message.get("method")
        params = message.get("params", {})
        if not isinstance(params, dict):
            self._native_progress_observed = True
            return
        if method == "turn/started":
            turn = params.get("turn", {})
            if isinstance(turn, dict) and isinstance(turn.get("id"), str):
                self._reader_started_turn = turn["id"]
            else:
                self._native_progress_observed = True
            return
        if method == "turn/completed":
            turn = params.get("turn", {})
            if isinstance(turn, dict) and isinstance(turn.get("id"), str):
                self._reader_completed_turn = turn["id"]
            self._native_progress_observed = True
            return
        if method in {
            "thread/started",
            "thread/status/changed",
            "remoteControl/status/changed",
            "mcpServer/startupStatus/updated",
            "account/rateLimits/updated",
        }:
            return
        if method in {"item/started", "item/completed"}:
            item = params.get("item", {})
            if isinstance(item, dict) and item.get("type") == "userMessage":
                return
        self._native_progress_observed = True

    def _note_transport_closed(self, detail: str, *, clean_eof: bool) -> None:
        if self._closing or self._transport_error is not None:
            return
        error = HarnessTransportClosedError(
            detail, replay_safe=clean_eof and not self._native_progress_observed
        )
        self._transport_error = error
        for future in self._pending_requests.values():
            if not future.done():
                future.set_exception(error)
        # Buffered terminal/output events must be consumed before EOF.
        self._events.put_nowait(error)

    async def _reader_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            async for line in self._iter_stream_lines(self._proc.stdout):
                raw = line.decode("utf-8", errors="replace").strip()
                if not raw:
                    continue
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise ValueError("Codex app-server frame is not an object")
                if (
                    "id" in message
                    and "method" not in message
                    and ("result" in message or "error" in message)
                ):
                    future = self._pending_requests.pop(int(message["id"]), None)
                    if future is not None and not future.done():
                        future.set_result(message)
                    continue
                self._note_native_activity(message)
                await self._events.put(message)
            self._note_transport_closed("Codex app-server closed stdout", clean_eof=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — reader loop logs and exits on any unexpected error  # pragma: no cover - defensive
            logger.debug("Codex App Server reader loop ended: %s", exc)
            self._note_transport_closed(f"Codex app-server reader failed: {exc}", clean_eof=False)
        finally:
            if not self._closing and not self._starting:
                await self._close_signer()

    async def _stderr_loop(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            async for line in self._iter_stream_lines(self._proc.stderr):
                text = line.decode("utf-8", errors="replace").rstrip()
                if not text:
                    continue
                if len(text) >= _STDERR_CHUNK_LIMIT:
                    text = text[:_STDERR_CHUNK_LIMIT] + "...[truncated]"
                self._recent_stderr.append(text)
                if len(self._recent_stderr) > 20:
                    self._recent_stderr.pop(0)
                logger.debug("codex app-server stderr: %s", text)
                self._note_stderr_gateway_error(text)
        except asyncio.CancelledError:
            raise

    def _note_stderr_gateway_error(self, text: str) -> None:
        """Attribute (and, when fatal, arm fast-fail for) a gateway rejection.

        The gateway cause is recorded into the shared watchdog slot the moment
        it is seen, so a stalled turn surfaces the real error. An auth-class
        (401/403) rejection arms fast-fail only once the CLI has also exhausted
        its own retry budget (a final ``Reconnecting N/N``); the two signals can
        arrive in either order, so both are tracked and fast-fail arms when both
        hold — a single blip the CLI recovers from never kills a healthy turn.

        A TLS certificate failure printed by the codex launcher is kept
        separately; it arms fast-fail once Codex reports a connection retry.
        """
        if self._certificate_failure is None:
            failure = detect_certificate_failure(text)
            if failure is not None:
                self._certificate_failure = failure
                logger.warning(
                    "codex launcher reported a TLS certificate failure: %s", failure.evidence
                )
        retry = _CODEX_STDERR_RETRY_EXHAUSTED_RE.search(text)
        if retry is not None and retry.group("n") == retry.group("total"):
            self._saw_retries_exhausted = True
        error = _parse_codex_gateway_error(text)
        if error is not None:
            native_forwarder_health.record_transport_failure(error.detail())
            if error.fatal:
                self._pending_fatal_gateway_error = error
        if self._pending_fatal_gateway_error is not None and self._saw_retries_exhausted:
            self._fatal_gateway_error = self._pending_fatal_gateway_error


@dataclass
class _CodexSessionState:
    app_session: _CodexAppServerSession | None = None
    signature: tuple[str | None, str, str, str] | None = None
    closing: bool = False
    close_task: asyncio.Task[None] | None = None


class _AppSessionFactory(Protocol):
    """Constructor signature shared by ``_CodexAppServerSession`` and test fakes.

    Tests inject this via ``CodexExecutor(app_session_factory=...)`` to
    substitute a stub session (see ``tests/test_codex_executor.py``). The
    Protocol spells out the exact kwargs the factory receives.
    """

    def __call__(
        self,
        *,
        codex_path: str,
        cwd: str | None,
        env: dict[str, str],
        tool_executor: CodexToolExecutor | None,
        codex_config_overrides: list[str] | None,
        retry_policy: RetryPolicy,
        disable_native_tools: bool,
        bundle_dir: Path | None,
        skills_filter: str | list[str],
        skills_dir: Path | None,
        os_env: OSEnvSpec | None,
        home_env_var: str,
        home_dir_name: str,
        cli_owns_config: bool,
    ) -> _CodexAppServerSession: ...


def _default_app_session_factory(
    *,
    codex_path: str,
    cwd: str | None,
    env: dict[str, str],
    tool_executor: CodexToolExecutor | None,
    codex_config_overrides: list[str] | None,
    retry_policy: RetryPolicy,
    disable_native_tools: bool,
    bundle_dir: Path | None,
    skills_filter: str | list[str],
    skills_dir: Path | None = None,
    os_env: OSEnvSpec | None,
    signer_launch_config: SignerLaunchConfig | None = None,
    active_harnesses: Collection[str] | None = None,
    home_env_var: str = _DEFAULT_HOME_ENV_VAR,
    home_dir_name: str = _DEFAULT_HOME_DIR_NAME,
    cli_owns_config: bool = False,
) -> _CodexAppServerSession:
    thread_provider = None
    if signer_launch_config is not None:
        thread_provider = _BROKERED_CODEX_PROVIDER_NAME
    elif env.get(BROKERED_CODEX_ENV) == "1":
        thread_provider = _GATEWAY_CODEX_PROVIDER_NAME
    return _CodexAppServerSession(
        codex_path=codex_path,
        active_harnesses=active_harnesses,
        cwd=cwd,
        env=env,
        tool_executor=tool_executor,
        codex_config_overrides=codex_config_overrides,
        retry_policy=retry_policy,
        disable_native_tools=disable_native_tools,
        bundle_dir=bundle_dir,
        skills_filter=skills_filter,
        skills_dir=skills_dir,
        os_env=os_env,
        signer_factory=(
            (lambda: SubprocessModelSigner(signer_launch_config))
            if signer_launch_config is not None
            else None
        ),
        provider_auth_authority=(
            (f"https://{signer_launch_config.routes[0].host}", signer_launch_config.auth_profile)
            if signer_launch_config is not None and signer_launch_config.auth_profile is not None
            else None
        ),
        thread_model_provider=thread_provider,
        home_env_var=home_env_var,
        home_dir_name=home_dir_name,
        cli_owns_config=cli_owns_config,
    )


class CodexExecutor(Executor):
    def __init__(
        self,
        *,
        cwd: str | None = None,
        os_env: OSEnvSpec | None = None,
        model: str | None = None,
        codex_path: str | None = None,
        app_session_factory: _AppSessionFactory | None = None,
        gateway: bool = False,
        brokered_gateway: bool = False,
        databricks_profile: str | None = None,
        model_provider_override: str | None = None,
        gateway_host: str | None = None,
        base_url_override: str | None = None,
        gateway_auth_command: str | None = None,
        gateway_auth_refresh_interval_ms: str | None = None,
        gateway_auth_config: Mapping[str, object] | None = None,
        gateway_profile_config_file: str | None = None,
        enable_web_search: bool = True,
        disable_native_tools: bool = False,
        retry_policy: RetryPolicy | None = None,
        bundle_dir: Path | None = None,
        agent_name: str | None = None,
        skills_filter: str | list[str] = "all",
        skills_dir: Path | None = None,
        signer_launch_config: SignerLaunchConfig | None = None,
        active_harnesses: Collection[str] | None = None,
        home_env_var: str = _DEFAULT_HOME_ENV_VAR,
        home_dir_name: str = _DEFAULT_HOME_DIR_NAME,
        cli_owns_config: bool = False,
    ) -> None:
        """Create a CodexExecutor.

        :param cwd: Working directory for the Codex subprocess.
        :param os_env: Optional OS environment / sandbox spec.
        :param model: Override the model name, e.g. ``"databricks-gpt-5-4-mini"``.
        :param codex_path: Absolute path to a ``codex`` CLI binary.  When
            ``None`` the executor searches ``PATH``.
        :param app_session_factory: Test hook for injecting a stub session.
        :param gateway: When ``True``, route through a vendor-neutral gateway
            (base URL + bearer-token command + model). The Databricks AI
            gateway (Codex Responses API at ``/ai-gateway/codex/v1``) is one
            producer of this transport; generic providers are another.
        :param databricks_profile: Databricks-specific config profile from
            ``~/.databrickscfg``, e.g. ``"<your-profile>"``.  Only used on the
            Databricks producer path (deriving base URL / auth command from
            the profile when not supplied directly, and for token refresh).
            ``None`` falls back to ``DATABRICKS_CONFIG_PROFILE`` then the
            first valid profile.
        :param model_provider_override: A codex ``model_provider`` id to pin
            via a ``-c`` override, e.g. ``"openai"`` (force the built-in
            provider so a custom default in the user's ``~/.codex/config.toml``
            cannot shadow a subscription) or ``"Databricks"`` (a custom
            ``[model_providers.X]`` table from that same file, which this
            executor bridges into the per-session ``CODEX_HOME``). Set from
            ``HARNESS_CODEX_MODEL_PROVIDER``. Mutually exclusive with
            *gateway* — the gateway path pins its own generated provider.
        :param gateway_host: Gateway workspace host origin, e.g.
            ``"https://example.databricks.com"``.  Set from
            ``HARNESS_CODEX_GATEWAY_HOST`` (written by the Omnigent workflow
            layer). When set, skips profile host lookup and requires the
            gateway base URL and auth command values.
        :param base_url_override: Override the Codex gateway base URL instead
            of deriving it from the profile host.  Set from
            ``HARNESS_CODEX_GATEWAY_BASE_URL`` (written by the Omnigent workflow
            layer). Required whenever ``gateway_host`` is set.
        :param gateway_auth_command: Shell command that prints a bearer token,
            e.g.
            ``"databricks auth token --host https://example.databricks.com ..."``
            or ``"printf %s sk-or-..."``. Set from
            ``HARNESS_CODEX_GATEWAY_AUTH_COMMAND``.
        :param gateway_auth_refresh_interval_ms: Refresh cadence as a string,
            e.g. ``"900000"``. Set from
            ``HARNESS_CODEX_GATEWAY_AUTH_REFRESH_INTERVAL_MS``.
        :param gateway_auth_config: Structured gateway auth command and timeout, when present.
        :param gateway_profile_config_file: Selected profile file for direct gateway auth.
        :param enable_web_search: Leave Codex's built-in ``web_search`` tool
            enabled.  Set ``False`` to force the model to use only
            Omnigent-bridged tools.
        :param disable_native_tools: When True, disable supported native
            Codex tools for the turn.
        :param retry_policy: The spec's ``llm.retry`` budget. Threads
            ``policy.codex_cli.env()`` (e.g. ``OPENAI_MAX_RETRIES``,
            ``OPENAI_TIMEOUT``) into the Codex CLI subprocess
            environment so transient gateway failures are retried with
            spec-controlled backoff. ``None`` resolves to
            ``RetryPolicy()`` defaults — see Phase 1f of
            ``designs/RETRY_ACROSS_HARNESSES.md``.
        :param bundle_dir: The agent bundle's extracted on-disk path.
            When set, ``<bundle_dir>/skills/<dir>/SKILL.md`` files are
            symlinked into the per-conversation ``$CODEX_HOME/skills/``
            so Codex auto-discovers them. ``None`` skips bundle-skill
            wiring (host-installed ``~/.codex/skills/`` only, subject to
            ``skills_filter``).
        :param agent_name: Optional agent display name. Reserved for
            future use (e.g. namespacing bundled skills with an
            agent-specific prefix); currently unused by codex.
        :param skills_filter: Host-skill filter (``"all"`` / ``"none"``
            / ``list[str]``). ``"all"`` (default) symlinks every skill
            from sources (bundle skills + ``~/.codex/skills/``) into
            ``$CODEX_HOME/skills/``; ``"none"`` leaves the directory
            empty so Codex sees no skills; a list exposes only the
            named skills (looked up across all sources, bundle wins
            on name conflict).
        :param signer_launch_config: Trusted, non-secret signer authority.
            When set, the default session factory creates a fresh signer for
            each session and Codex is pinned to its endpoint and placeholder.
        :param skills_dir: Runtime-owned skills directory granted only to this session.
        """
        self._cwd = cwd
        self._os_env_spec = os_env
        self._model_override = model
        self._model_provider_override = model_provider_override
        self._gateway = gateway
        self._databricks_profile = databricks_profile
        self._gateway_host = gateway_host.rstrip("/") if gateway_host else None
        self._base_url_override = base_url_override
        self._gateway_auth_command = gateway_auth_command
        self._gateway_auth_refresh_interval_ms = _parse_optional_int(
            gateway_auth_refresh_interval_ms
        )
        self._enable_web_search = enable_web_search
        self._disable_native_tools = disable_native_tools
        self._bundle_dir = bundle_dir
        self._agent_name = agent_name
        self._skills_filter = skills_filter
        self._skills_dir = skills_dir
        self._signer_backed = signer_launch_config is not None
        self._brokered_version_identity: tuple[int, int, int, int] | None = None
        # Home-dir spelling for the wrapped CLI (codex: ``CODEX_HOME`` /
        # ``~/.codex``; genie: ``GENIE_HOME`` / ``~/.genie``), threaded
        # into each per-session app-server so the private temp home uses the
        # right env var. See :class:`~omnigent.inner.genie_executor.GenieExecutor`.
        self._home_env_var = home_env_var
        self._home_dir_name = home_dir_name
        self._cli_owns_config = cli_owns_config
        if gateway_auth_config is not None and (
            not gateway
            or brokered_gateway
            or signer_launch_config is not None
            or gateway_auth_command == BROKERED_CODEX_AUTH_COMMAND
        ):
            raise ValueError(
                "structured Codex auth requires an unbrokered gateway with non-placeholder auth"
            )
        if gateway_profile_config_file is not None and (
            not gateway
            or not gateway_host
            or brokered_gateway
            or signer_launch_config is not None
            or gateway_auth_command == BROKERED_CODEX_AUTH_COMMAND
            or os_env is None
            or os_env.sandbox is None
            or os_env.sandbox.type != "none"
            or not Path(gateway_profile_config_file).is_absolute()
        ):
            raise ValueError(
                "Codex profile file forwarding requires an absolute path "
                "on an unsandboxed direct gateway"
            )
        resolved_codex = codex_path or self._find_cli()
        if not resolved_codex:
            raise ImportError(self._cli_missing_message())
        self._codex_path = resolved_codex
        if brokered_gateway and (
            not gateway or gateway_auth_command != BROKERED_CODEX_AUTH_COMMAND
        ):
            raise ValueError("brokered Codex requires gateway routing and placeholder auth")
        self._brokered_gateway = brokered_gateway
        self._env = _clean_codex_env(
            () if brokered_gateway else declared_passthrough(self._os_env_spec)
        )
        if gateway_profile_config_file is not None:
            self._env["DATABRICKS_CONFIG_FILE"] = gateway_profile_config_file
        if self._brokered_gateway:
            if os_env is None or os_env.sandbox is None or os_env.sandbox.type == "none":
                raise ValueError("brokered Codex gateway requires an active sandbox")
            if enable_web_search or not disable_native_tools:
                raise ValueError(
                    "brokered Codex gateway requires disabled web search and native tools"
                )
            self._env = {
                key: value for key, value in self._env.items() if key in BROKERED_CODEX_ALLOWED_ENV
            }
            self._env[BROKERED_CODEX_ENV] = "1"
        # Retry policy → OpenAI SDK env vars (Codex uses the OpenAI
        # SDK internally). Speculative — empirical audit pending.
        self._retry_policy = retry_policy if retry_policy is not None else RetryPolicy()
        self._env.update(self._retry_policy.codex_cli.env())
        self._codex_config_overrides: list[str] = []
        if self._brokered_gateway:
            self._codex_config_overrides.extend(
                [f"features.{name}=false" for name in _BROKERED_DISABLED_FEATURES]
            )
        if signer_launch_config is not None:
            if os_env is None or os_env.sandbox is None or os_env.sandbox.type == "none":
                raise OSError("signer-backed Codex worker requires an active sandbox")
            if os_env.sandbox.egress_rules:
                raise ValueError(
                    "signer-backed Codex does not support os_env.sandbox.egress_rules; "
                    "brokered sessions are model-only"
                )
            if model is None:
                raise ValueError("signer-backed Codex requires an explicit model")
            if (
                any(
                    value is not None
                    for value in (
                        model_provider_override,
                        gateway_host,
                        base_url_override,
                        gateway_auth_command,
                    )
                )
                or gateway
            ):
                raise ValueError(
                    "signer-backed Codex uses only its trusted endpoint and cannot "
                    "combine with gateway or provider overrides"
                )
            self._codex_config_overrides.extend(
                _brokered_codex_config_overrides(
                    model=model,
                    base_url=signer_launch_config.endpoint,
                )
            )
        if model_provider_override is not None and gateway:
            # Both would fight over model_provider in the -c overrides; the
            # AP producer must emit exactly one routing mechanism.
            raise OSError(
                "CodexExecutor received both gateway=True and "
                "model_provider_override; these routing mechanisms are "
                "mutually exclusive."
            )
        if model_provider_override is not None:
            # Pin the provider by name. json.dumps yields a valid TOML basic
            # string (proper quoting/escaping) for the -c override value.
            self._codex_config_overrides.append(
                f"model_provider={json.dumps(model_provider_override)}"
            )
        # True when the gateway transport was derived from a ~/.databrickscfg
        # profile (no gateway base URL supplied directly). Gates the
        # Databricks-specific default model in :meth:`run_turn`; the neutral
        # generic-provider gateway path leaves this False so it never selects
        # a ``databricks-*`` model.
        self._gateway_uses_databricks_profile = False
        if gateway:
            host = self._gateway_host
            # ``effective_model`` resolves to a concrete model for the codex
            # config. On the Databricks-profile-derivation branch (no gateway
            # host or base URL supplied directly) a ``databricks-*`` default is
            # legitimate Databricks behavior; on the directly-supplied neutral
            # gateway path the Omnigent producer must have resolved a model, and the
            # path never falls back to a ``databricks-*`` model.
            effective_model: str
            if host is None:
                # No gateway host supplied directly: derive the transport from
                # a Databricks profile (the Databricks producer's fallback).
                # Use the profile's own host so the base URL matches the token
                # the profile-pinned auth command mints (not a DATABRICKS_HOST
                # override that would point the base URL at another workspace).
                host = _databricks_gateway_host(databricks_profile)
                if not host:
                    raise OSError(
                        "CodexExecutor(gateway=True) requires gateway credentials via "
                        "the gateway base URL / auth command or a valid "
                        "~/.databrickscfg profile."
                    )
                host = host.rstrip("/")
                base_url = (
                    base_url_override
                    if base_url_override is not None
                    else _databricks_codex_base_url(host)
                )
                auth_command = (
                    gateway_auth_command
                    if gateway_auth_command is not None
                    else _databricks_codex_auth_command(host, databricks_profile)
                )
                # Databricks-profile path: select a gateway endpoint from the
                # catalog when no caller supplied one.
                self._gateway_uses_databricks_profile = True
                effective_model = (
                    model
                    or model_catalog.resolve_catalog_model("databricks", family="openai").model_id
                )
            else:
                if base_url_override is None:
                    raise OSError(
                        "CodexExecutor(gateway=True) with a gateway workspace host "
                        "requires HARNESS_CODEX_GATEWAY_BASE_URL."
                    )
                if gateway_auth_command is None:
                    raise OSError(
                        "CodexExecutor(gateway=True) with a gateway workspace host "
                        "requires HARNESS_CODEX_GATEWAY_AUTH_COMMAND."
                    )
                base_url = base_url_override
                auth_command = gateway_auth_command
                if model is None:
                    # Directly-supplied neutral gateway: the Omnigent producer always
                    # resolves a concrete model (spec > provider default >
                    # catalog default) before spawning. Fail loud rather than
                    # silently selecting a ``databricks-*`` default.
                    raise OSError(
                        "CodexExecutor(gateway=True) with a gateway base URL requires a "
                        "model: the Omnigent producer must resolve one before spawning."
                    )
                effective_model = model
            # ``DATABRICKS_HOST`` is read by the Databricks ``databricks auth
            # token`` fallback auth command; harmless for a generic gateway
            # whose auth command is a static ``printf %s <key>``.
            if not self._brokered_gateway:
                self._env["DATABRICKS_HOST"] = host
            self._codex_config_overrides.extend(
                _databricks_codex_config_overrides(
                    model=effective_model,
                    base_url=base_url,
                    auth_command=auth_command,
                    auth_refresh_interval_ms=self._gateway_auth_refresh_interval_ms,
                    auth_config=gateway_auth_config,
                )
            )
        if not enable_web_search and signer_launch_config is None:
            # Disable Codex's built-in web_search tool so the model can only reach
            # tools exposed by Omnigent as dynamicTools. The top-level web_search
            # key accepts "live", "cached", or "disabled".
            self._codex_config_overrides.append('web_search="disabled"')
        self._tool_executor: CodexToolExecutor | None = None
        self._session_states: dict[str, _CodexSessionState] = {}
        self._app_session_factory: _AppSessionFactory
        if app_session_factory is not None:
            self._app_session_factory = app_session_factory
        else:
            self._app_session_factory = cast(
                _AppSessionFactory,
                partial(
                    _default_app_session_factory,
                    active_harnesses=active_harnesses,
                    signer_launch_config=signer_launch_config,
                ),
            )

    def _find_cli(self) -> str | None:
        """Resolve the wrapped CLI binary when no explicit path was given.

        Overridden by :class:`~omnigent.inner.genie_executor.GenieExecutor` to
        search for ``genie`` instead of ``codex``.
        """
        return _find_codex_cli()

    def _cli_missing_message(self) -> str:
        """Error text when the wrapped CLI cannot be resolved.

        Overridden by :class:`~omnigent.inner.genie_executor.GenieExecutor`.
        """
        return (
            "CodexExecutor requires the 'codex' CLI on PATH. If codex is "
            "installed on a PATH the host daemon didn't inherit (e.g. an "
            f"nvm-managed bin dir), set {_CODEX_PATH_ENV}=/path/to/codex."
        )

    def supports_streaming(self) -> bool:
        return True

    def supports_tool_calling(self) -> bool:
        return True

    def handles_tools_internally(self) -> bool:
        return True

    def supports_live_message_queue(self) -> bool:
        return True

    def resumes_after_interrupt(self) -> bool:
        return True

    async def interrupt_session(self, session_key: str) -> bool:
        state = self._session_states.get(session_key)
        if state is None or state.app_session is None:
            return False
        try:
            return await asyncio.wait_for(
                state.app_session.interrupt_turn(),
                timeout=_TURN_INTERRUPT_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 — interrupt is best-effort
            logger.warning(
                "Codex turn interrupt failed for session %s: %s",
                session_key,
                exc,
            )
        # The turn may still be running, so drop the thread; the next turn starts
        # a fresh one and replays history, including the interruption marker.
        try:
            await self.close_session(session_key)
            return True
        except Exception as exc:  # noqa: BLE001 — close failures surface via False return
            logger.warning(
                "Codex session close after interrupt failed for session %s: %s",
                session_key,
                exc,
            )
            return False

    async def enqueue_session_message(
        self, session_key: str, content: CodexEnqueuedContent
    ) -> bool:
        state = self._session_states.get(session_key)
        if state is None or state.app_session is None:
            return False
        return await state.app_session.enqueue_message(content)

    async def close_session(self, session_key: str) -> None:
        state = self._session_states.get(session_key)
        app_session = state.app_session if state is not None else None
        closed_session: _CodexAppServerSession | None = None
        try:
            if state is not None and app_session is not None:
                closed_session = await self._close_state_app_session(state)
        finally:
            if (
                state is not None
                and self._session_states.get(session_key) is state
                and state.app_session is app_session
                and (
                    app_session is None
                    or getattr(app_session, "cleaned", closed_session is app_session)
                )
            ):
                del self._session_states[session_key]

    async def close(self) -> None:
        keys = list(self._session_states.keys())
        for key in keys:
            await self.close_session(key)

    async def _close_state_app_session(
        self, state: _CodexSessionState
    ) -> _CodexAppServerSession | None:
        app_session = state.app_session
        if app_session is None:
            return None
        if state.close_task is None:
            state.closing = True
            state.close_task = asyncio.create_task(app_session.close())
        close_task = state.close_task
        try:
            await close_task
        except BaseException:
            if state.close_task is close_task:
                state.close_task = None
            raise
        if state.close_task is close_task:
            state.close_task = None
        return app_session

    async def _ensure_app_session(
        self,
        session_key: str,
        state: _CodexSessionState,
        *,
        signature: tuple[str | None, str, str, str],
        effective_cwd: str,
    ) -> _CodexAppServerSession:
        while True:
            if (
                state.signature == signature
                and state.app_session is not None
                and not state.closing
                and getattr(state.app_session, "_transport_error", None) is None
                and not getattr(state.app_session, "_closing", False)
            ):
                return state.app_session
            if state.app_session is None:
                break
            closed_session = await self._close_state_app_session(state)
            if closed_session is not None and not getattr(closed_session, "cleaned", True):
                raise RuntimeError("previous Codex session cleanup is incomplete")
            if (
                self._session_states.get(session_key) is state
                and state.app_session is closed_session
            ):
                state.app_session = None
                state.signature = None
                state.closing = False
            # Another waiter may have registered a replacement during cleanup.
            state = self._session_states.setdefault(session_key, _CodexSessionState())
        app_session = self._app_session_factory(
            codex_path=self._codex_path,
            cwd=effective_cwd,
            env=self._env,
            tool_executor=self._tool_executor,
            codex_config_overrides=self._codex_config_overrides,
            retry_policy=self._retry_policy,
            disable_native_tools=self._disable_native_tools,
            bundle_dir=self._bundle_dir,
            skills_filter=self._skills_filter,
            skills_dir=self._skills_dir,
            os_env=self._os_env_spec,
            home_env_var=self._home_env_var,
            home_dir_name=self._home_dir_name,
            cli_owns_config=self._cli_owns_config,
        )
        app_session.elicitation_handler = self._app_server_elicitation_handler()
        state.app_session = app_session
        state.signature = signature
        return app_session

    def _app_server_elicitation_handler(self) -> CodexElicitationHandler | None:
        """Return the app-server approval handler; codex runs with ``approvalPolicy: never``."""
        return None

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        cfg = config or ExecutorConfig()
        binary_identity = _codex_binary_identity(self._codex_path)
        if self._signer_backed and (
            binary_identity is None or binary_identity != self._brokered_version_identity
        ):
            # This probe must precede app-session construction: the latter
            # creates and preflights the signer before launching the worker.
            await _require_brokered_codex_version(self._codex_path)
            validated_identity = _codex_binary_identity(self._codex_path)
            if binary_identity is not None and validated_identity != binary_identity:
                raise RuntimeError("Codex executable changed during brokered version validation")
            self._brokered_version_identity = validated_identity
        session_key = _session_key(messages)
        state = self._session_states.setdefault(session_key, _CodexSessionState())
        # Per-request selection wins over the spec default. Native aliases on
        # CLI-config providers still defer to the CLI's configured model.
        model = cfg.model or self._model_override
        if self._model_provider_override is not None:
            if not (
                model is not None
                and is_databricks_model_id(model)
                and codex_config_uses_databricks_gateway(
                    _codex_home_config_source_from_env() / "config.toml",
                    self._model_provider_override,
                )
            ):
                model = None
        elif model is None and self._gateway_uses_databricks_profile:
            resolution = await run_sync_on_thread(
                model_catalog.resolve_catalog_model,
                "databricks",
                family="openai",
            )
            model = resolution.model_id
        effective_cwd = (
            self._cwd or (self._os_env_spec.cwd if self._os_env_spec else None) or os.getcwd()
        )
        signature = (
            model,
            system_prompt,
            effective_cwd,
            _tool_signature(tools),
        )
        try:
            reasoning_effort = validate_effort(
                cfg.extra.get("reasoning_effort"), "codex", CODEX_EFFORTS
            )
        except ValueError as exc:
            yield ExecutorError(message=describe_exception(exc), retryable=False)
            return

        app_session = await self._ensure_app_session(
            session_key,
            state,
            signature=signature,
            effective_cwd=effective_cwd,
        )
        sandbox_mode = _sandbox_mode(self._os_env_spec)

        try:
            async for event in app_session.run_turn(
                messages=messages,
                tools=tools,
                system_prompt=system_prompt,
                model=model,
                cwd=effective_cwd,
                sandbox=sandbox_mode,
                reasoning_effort=reasoning_effort,
            ):
                yield event
        except (
            HarnessTransportClosedError,
            ProviderAuthRequired,
            HarnessSandboxPreparationError,
            HarnessSandboxValidationError,
        ):
            raise
        except Exception as exc:  # noqa: BLE001 — executor boundary converts any error into an ExecutorError event
            yield ExecutorError(message=f"Codex executor error: {exc}")

"""CopilotExecutor: run agents through the Microsoft Copilot SDK (``microsoft-copilot-sdk``).

Drives GitHub Copilot via :mod:`copilot` (the ``microsoft-copilot-sdk`` package) —
one persistent :class:`copilot.CopilotClient` + :class:`copilot.CopilotSession`
per Omnigent conversation, created once and reused turn to turn. Each
``run_turn`` issues one ``session.send_and_wait`` and translates the session's
streamed :class:`copilot.SessionEvent` objects into ExecutorEvents:
assistant text deltas → :class:`TextChunk`, reasoning deltas →
:class:`ReasoningChunk`, tool execution → :class:`ToolCallRequest` /
:class:`ToolCallComplete`, completing on ``ASSISTANT_TURN_END`` /
``SESSION_IDLE`` (when ``send_and_wait`` returns).

Crucially, Omnigent's spec-declared tools (``sys_session_send`` et al.) are
bridged into Copilot **in-process** via the SDK's ``tools``: each
:class:`~omnigent.inner.executor.ToolSpec` becomes a :class:`copilot.Tool`
whose async ``handler`` routes back to the executor's ``_tool_executor`` — the
same pattern the claude-sdk / cursor harnesses use. So a Copilot agent can call
``sys_*`` and orchestrate sub-agents through Omnigent's policy checks.
Unlike cursor's daemon-thread bridge, the Copilot SDK awaits tool
handlers *in its own event loop* (``CopilotSession._execute_tool_and_respond``),
so the bridged handler is a plain coroutine that ``await``\\s ``_tool_executor``
directly — no ``run_coroutine_threadsafe`` hop.

Native tools — Copilot's built-in ``create`` / ``view`` / ``edit`` / ``bash`` run
*inside* the SDK rather than through Omnigent's bridged-tool dispatch. Permission
requests surfaced by the runtime pass through ``permissions.on_request``
(:meth:`CopilotExecutor._on_permission_request`, parity with the cursor harness):

1. **Policy hard-deny**: if the policy evaluator returns ``POLICY_ACTION_DENY``
   the call is rejected immediately (the model sees the denial and continues,
   rather than aborting the whole turn).
2. **User elicitation**: for any other outcome (ALLOW, ASK, or no evaluator
   wired), ``_elicitation_handler`` is invoked so the user can approve or
   reject from the web-UI approval card. If no handler is wired (single-process
   / pre-turn paths) the call is approved, unless managed settings require
   human approval.

Native tool calls still leave no ``function_call`` item in the persisted
transcript — only the streamed narration is recorded — so an ``on:[tool_call]``
guardrail won't *see* them as items, but the policy IS evaluated for them at
permission time. Runtime-auto-approved calls do not reach this handler.
Bridged ``sys_*`` tools are gated + recorded server-side via
``_tool_executor`` (and registered ``skip_permission=True``, so they never reach
the permission handler).

Auth: a **GitHub token** that carries Copilot access — a fine-grained PAT with
the "Copilot Requests" permission, or an OAuth token from the GitHub CLI (``gh``)
/ Copilot CLI app. Resolved from a spec ``api_key`` or the ambient
``COPILOT_GITHUB_TOKEN`` / ``GH_TOKEN`` / ``GITHUB_TOKEN`` (the same precedence
the Copilot CLI uses). Classic ``ghp_`` tokens are not accepted by Copilot.

With a :class:`CopilotGatewayConfig`, the session instead uses the SDK's
bring-your-own-provider mode against the Databricks Unity Gateway: each model is
sent to the gateway surface its family speaks, authenticated by a bearer token
minted from the configured shell command and re-minted on its refresh interval.
A :class:`CopilotProviderConfig` does the same for any Anthropic- or
OpenAI-compatible endpoint (a LiteLLM proxy, OpenRouter, a local server).

Requirements:
    The ``microsoft-copilot-sdk`` package must be installed. It provides (or
    downloads on first use) the Copilot CLI runtime, spawned here over stdio.
    Installed via the ``copilot`` extra; imported lazily so a missing install
    surfaces as a request-time error, not an app-boot crash.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import re
import secrets
import signal
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeAlias

from omnigent.llms._usage_observer import notify_from_dict as _notify_usage_from_dict
from omnigent.runtime.mcp_tool_result import decode_mcp_image_result
from omnigent.util.reasoning_effort import COPILOT_EFFORTS, validate_effort

from .datamodel import OSEnvSpec
from .executor import (
    CompactionComplete,
    CompactionStarted,
    EnqueuedContent,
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
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    ToolSpec,
    TurnComplete,
    classify_tool_result,
)
from .native_attachments import parse_data_uri
from .sandbox import reject_unsupported_harness_sandbox

if TYPE_CHECKING:
    from copilot import (
        ClientGitHubOptions,
        PermissionRequest,
        PermissionRequestResult,
        SessionEvent,
        SessionGitHubOptions,
        SessionInferenceOptions,
        SystemMessageConfig,
    )
    from copilot.session import PermissionInvocation

logger = logging.getLogger(__name__)

# Omnigent's bridged-tool callback: (tool_name, args) -> awaitable result.
# Installed by the runtime adapter (see ``_executor_adapter``); mirrors the
# claude-sdk / cursor executors' ``ToolExecutor``.
ToolExecutor: TypeAlias = Callable[[str, dict[str, Any]], Awaitable[Any]]  # type: ignore[explicit-any]

# Ambient GitHub-token env vars, in the precedence the Copilot CLI/SDK itself
# honors (``copilot login --help``): a fine-grained PAT with the "Copilot
# Requests" permission, or an OAuth token from the gh / Copilot CLI app.
GITHUB_TOKEN_ENV_VARS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")

# The Copilot CLI's GHE hostname override (``copilot help environment``). Spelled
# here rather than imported from ``omnigent.onboarding.copilot_auth``: onboarding
# pulls in the secret store / keyring, which this path imports lazily. A test
# pins the two spellings equal.
COPILOT_HOST_ENV_VAR = "COPILOT_GH_HOST"

# The user's ambient host, captured at module import.
_AMBIENT_HOST = os.environ.get(COPILOT_HOST_ENV_VAR) or None

# Upper bound (seconds) on one ``send_and_wait``. The SDK default is 60s, far
# too short for an agentic turn (sub-agent dispatches, long tool calls), so we
# pass a generous finite bound: a wedged turn surfaces a timeout error instead
# of hanging forever. The runner enforces its own per-turn timeout on top.
_SEND_TIMEOUT_S = 3600.0


# Bound on one run of the gateway's bearer-token command.
_GATEWAY_AUTH_TIMEOUT_S = 60.0

# Re-mint the gateway bearer at a turn boundary once it is this old, matching
# the other gateway harnesses. The SDK cannot swap it mid-``send_and_wait``.
_GATEWAY_AUTH_REFRESH_S = 900.0


@dataclass(frozen=True)
class CopilotGatewayConfig:
    """Databricks Unity Gateway transport for a BYOK Copilot session.

    :param host: Workspace origin, e.g. ``"https://workspace.example.com"``.
    :param auth_command: Shell command that prints a bearer token.
    :param refresh_interval_s: Seconds after which the bearer is re-minted.
    """

    host: str
    auth_command: str
    refresh_interval_s: float = _GATEWAY_AUTH_REFRESH_S

    def base_url(self, surface: str) -> str:
        """Return the gateway base URL for *surface* on this workspace."""
        path = {
            "anthropic": "ai-gateway/anthropic",
            "openai": "ai-gateway/codex/v1",
            "mlflow": "ai-gateway/mlflow/v1",
        }[surface]
        return f"{self.host.rstrip('/')}/{path}"


@dataclass(frozen=True)
class CopilotProviderConfig:
    """An Anthropic- or OpenAI-compatible endpoint for a BYOK Copilot session.

    :param type: SDK provider type, ``"anthropic"`` or ``"openai"``.
    :param base_url: Endpoint URL, e.g. ``"https://llm.example.com/v1"``.
    :param auth_command: Shell command that prints the bearer token.
    :param wire_api: ``"completions"`` or ``"responses"`` for ``openai``;
        ``None`` uses the SDK default.
    :param refresh_interval_s: Seconds after which the bearer is re-minted.
    """

    type: str
    base_url: str
    auth_command: str
    wire_api: str | None = None
    refresh_interval_s: float = _GATEWAY_AUTH_REFRESH_S

    def provider_config(self, bearer_token: str) -> dict[str, object]:
        """Build the SDK ``ProviderConfig`` for this endpoint."""
        provider: dict[str, object] = {"type": self.type, "base_url": self.base_url}
        if self.type == "anthropic":
            # Anthropic's own API reads ``x-api-key`` and gateways read the
            # bearer, so send both, as Claude Code does for a key helper.
            provider["api_key"] = bearer_token
            provider["headers"] = {"Authorization": f"Bearer {bearer_token}"}
        else:
            provider["bearer_token"] = bearer_token
        if self.wire_api:
            provider["wire_api"] = self.wire_api
        return provider


def _gateway_wire_model(model: str) -> str:
    """Return the gateway endpoint name for *model*, dropping a ``databricks/`` route prefix."""
    # ``is_databricks_model_id`` accepts the route prefix in any case.
    return re.sub(r"^databricks/", "", model, flags=re.IGNORECASE)


# Stable BYOK provider name referenced by SDK 2 ``ProviderModelConfig`` and ``default_provider``.
_GATEWAY_PROVIDER_NAME = "databricks"


def gateway_provider_config(
    gateway: CopilotGatewayConfig, model: str, bearer_token: str
) -> dict[str, object]:
    """Build the SDK ``NamedProviderConfig`` that sends *model* to its gateway surface.

    Claude models use the Anthropic Messages surface, GPT and Responses-only
    families the Codex Responses surface, and every other model MLflow chat
    completions.

    :param gateway: The gateway transport.
    :param model: Gateway model id, e.g. ``"databricks-claude-sonnet-4-6"``.
    :param bearer_token: A freshly minted workspace bearer token.
    :returns: A ``NamedProviderConfig`` mapping for ``inference.providers``.
    """
    from omnigent.databricks_ai_gateway import (
        COPILOT_AGENT,
        gateway_attribution_headers,
        is_ug_route,
    )
    from omnigent.models.pi_model_compatibility import (
        DatabricksPiSurface,
        databricks_pi_surface_for_model,
    )
    from omnigent.telemetry.surface import harness_client_surface

    surface = databricks_pi_surface_for_model(model)
    provider: dict[str, object]
    if surface is DatabricksPiSurface.ANTHROPIC:
        provider = {
            "name": _GATEWAY_PROVIDER_NAME,
            "type": "anthropic",
            "base_url": gateway.base_url("anthropic"),
        }
    elif surface is DatabricksPiSurface.RESPONSES:
        provider = {
            "name": _GATEWAY_PROVIDER_NAME,
            "type": "openai",
            "wire_api": "responses",
            "base_url": gateway.base_url("openai"),
        }
    else:
        provider = {
            "name": _GATEWAY_PROVIDER_NAME,
            "type": "openai",
            "wire_api": "completions",
            "base_url": gateway.base_url("mlflow"),
        }
    provider["bearer_token"] = bearer_token
    provider["headers"] = gateway_attribution_headers(
        COPILOT_AGENT,
        via_ug=is_ug_route(gateway.host),
        client_surface=harness_client_surface(),
    )
    return provider


def _gateway_session_github() -> SessionGitHubOptions:
    """Disable Copilot API (CAPI) models so BYOK gateway models are used exclusively."""
    return {"capi": {"enabled": False}}


def _gateway_session_inference(
    provider: dict[str, object],
    model: str,
    reasoning_effort: str | None,
) -> SessionInferenceOptions:
    """Build SDK 2 ``inference`` options for a gateway or compatible provider."""
    return {
        "reasoning_effort": reasoning_effort or None,  # type: ignore[typeddict-item]
        "providers": [provider],  # type: ignore[list-item]
        "models": [{"id": model, "provider": str(provider["name"])}],
        "default_provider": str(provider["name"]),
    }


@dataclass(frozen=True)
class CopilotByokProviderConfig:
    """Generic bring-your-own-key provider configuration for SDK 2 sessions.

    Maps directly onto ``NamedProviderConfig`` in ``inference.providers`` with
    ``github={"capi": {"enabled": False}}``. Supports OpenAI, Anthropic, Azure
    Foundry / OpenAI, and Google endpoints with static credentials or a dynamic
    ``bearer_token_provider``.
    """

    name: str
    type: Literal["openai", "anthropic", "azure", "google"]
    base_url: str
    api_key: str | None = None
    bearer_token: str | None = None
    bearer_token_provider: Callable[..., Any] | None = None  # type: ignore[explicit-any]
    wire_api: Literal["completions", "responses"] | None = None
    azure: dict[str, Any] | None = None  # type: ignore[explicit-any]
    headers: dict[str, str] | None = None

    def to_named_provider_config(self) -> dict[str, object]:
        """Serialize to an SDK 2 ``NamedProviderConfig`` mapping."""
        cfg: dict[str, object] = {
            "name": self.name,
            "type": self.type,
            "base_url": self.base_url,
        }
        if self.wire_api is not None:
            cfg["wire_api"] = self.wire_api
        if self.api_key is not None:
            cfg["api_key"] = self.api_key
        if self.bearer_token is not None:
            cfg["bearer_token"] = self.bearer_token
        if self.bearer_token_provider is not None:
            cfg["bearer_token_provider"] = self.bearer_token_provider
        if self.azure is not None:
            cfg["azure"] = dict(self.azure)
        if self.headers is not None:
            cfg["headers"] = dict(self.headers)
        return cfg


@dataclass(frozen=True)
class CopilotEntraConfig:
    """Microsoft Entra ID / Foundry auth configuration for SDK 2 ``CopilotClient``."""

    client_id: str
    mats_app_name: str | None = None
    one_auth_application_id: str | None = None

    def to_sdk_config(self) -> Any:  # type: ignore[explicit-any]
        """Construct an SDK 2 ``EntraAuthConfig`` instance."""
        from copilot import EntraAuthConfig

        return EntraAuthConfig(
            client_id=self.client_id,
            mats_app_name=self.mats_app_name,
            one_auth_application_id=self.one_auth_application_id,
        )


def _byok_session_inference(
    provider: CopilotByokProviderConfig,
    model: str | None,
    reasoning_effort: str | None,
) -> SessionInferenceOptions:
    """Build SDK 2 ``inference`` options for a generic BYOK provider session."""
    inference: dict[str, Any] = {  # type: ignore[explicit-any]
        "reasoning_effort": reasoning_effort or None,
        "providers": [provider.to_named_provider_config()],
        "default_provider": provider.name,
    }
    if model is not None:
        inference["models"] = [{"id": model, "provider": provider.name}]
    return inference  # type: ignore[return-value]


_DATABRICKS_TOKEN_SOURCE = "the Databricks gateway"
_DATABRICKS_TOKEN_FIX = "run `databricks auth login` for this workspace and retry"


async def _mint_gateway_token(
    command: str,
    *,
    source: str = _DATABRICKS_TOKEN_SOURCE,
    fix: str = _DATABRICKS_TOKEN_FIX,
) -> str:
    """Run a bearer-token command; its output never reaches errors or logs.

    :param command: Shell command that prints the token.
    :param source: What the token is for, used in error messages.
    :param fix: What the user should do when no token is printed.
    """
    process = await asyncio.create_subprocess_exec(
        "sh",
        "-c",
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), _GATEWAY_AUTH_TIMEOUT_S)
    except (TimeoutError, asyncio.CancelledError) as exc:
        # The helper's children may keep stdout open after its shell exits.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.communicate()
        if isinstance(exc, TimeoutError):
            raise RuntimeError(f"{source} token command timed out") from None
        raise
    token = stdout.decode().strip()
    if process.returncode != 0 or not token:
        raise RuntimeError(f"{source} token command returned no token; {fix}")
    return token


def _resolve_model(model: str | None) -> str | None:
    """Resolve the Copilot model id, dropping ids Copilot can't honor.

    The Copilot SDK accepts only ids in the account's catalog (``auto``,
    ``claude-haiku-4.5``, ``gpt-5-mini``, ...), so a gateway-routed model id
    (carried by a spec authored for another harness) falls back to Copilot's
    own auto-select (``None`` → the SDK picks). ``None`` likewise lets the SDK
    choose.
    """
    if not model or model.startswith(("databricks-", "databricks/")):
        if model:
            # Warn, not debug: the requested model is silently NOT honored, and
            # a debug line is invisible in the harness subprocess — so a user who
            # pinned a non-Copilot model would otherwise have no idea it was dropped.
            logger.warning(
                "CopilotExecutor: requested model %r is not a Copilot model id; "
                "falling back to Copilot's auto-select.",
                model,
            )
        return None
    return model


def _resolve_reasoning_effort(config: ExecutorConfig | None) -> str | None:
    """Resolve the per-turn Copilot reasoning effort from ``config.extra``.

    The runtime adapter threads a web ``/reasoning`` pick into
    ``config.extra["reasoning_effort"]`` (see
    :class:`~omnigent.runtime.harnesses._executor_adapter.ExecutorAdapter`).
    The Copilot SDK takes it in ``create_session(inference={"reasoning_effort": ...})``,
    so like the model it is fixed at session creation (a change recreates the
    session in :meth:`run_turn`). ``None`` lets the model use its default.

    A value Copilot can't honor is dropped with a warning rather than raising:
    an unsupported effort must not sink the whole turn (parity with the codex
    native path). Per-model support is enforced by the Copilot backend.

    Note: ``config.extra`` may also carry ``max_tokens`` (set by the adapter),
    but the Copilot SDK has no per-turn output-token cap — the only
    ``max_output_tokens`` lever is a model *capability* override folded into
    context-window math, not a generation limit — so it is intentionally not
    forwarded here.
    """
    if config is None:
        return None
    raw_effort = config.extra.get("reasoning_effort")
    try:
        return validate_effort(raw_effort, "copilot", COPILOT_EFFORTS)
    except ValueError:
        logger.warning("Ignoring unsupported copilot reasoning effort: %r", raw_effort)
        return None


def _tools_fingerprint(tools: list[ToolSpec]) -> str:
    """A stable fingerprint of the tool set (names + parameter schemas).

    ``tools`` are fixed at session creation, so a changed tool set must
    invalidate the persistent session — otherwise removed tools stay callable
    and newly-added tools are missing for the rest of the conversation.
    """
    entries = sorted(
        (str(t.get("name", "")), json.dumps(t.get("parameters"), sort_keys=True, default=str))
        for t in tools
    )
    return json.dumps(entries)


# ---------------------------------------------------------------------------
# Prompt building
# ---------------------------------------------------------------------------


def _extract_text(msg: Message) -> str:
    """Extract plain text content from a message dict."""
    content = msg.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return " ".join(parts)
    return str(content)


def _latest_user_text(messages: list[Message]) -> str:
    """Return the text of the latest user message (multimodal parts joined)."""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            return _extract_text(msg)
    return ""


def _build_copilot_prompt(messages: list[Message], *, is_first_turn: bool) -> str:
    """Build the prompt text for a ``send_and_wait``.

    The SDK session persists conversation history across ``send`` calls and the
    Omnigent system prompt is delivered separately (``system_message``), so on
    the first turn any prior history (e.g. a ``pass_history=True`` sub-agent that
    handed a single user message plus assistant / tool context) is serialized for
    context. On subsequent turns the session already holds the history, so only
    the latest user message is sent.

    :returns: The prompt string (empty when there is nothing to send).
    """
    if is_first_turn and len(messages) > 1:
        lines = ["Conversation so far:"]
        for msg in messages:
            role = str(msg.get("role") or "user").replace("_", " ")
            lines.append(f"{role}: {_extract_text(msg)}")
        lines.append("")
        lines.append(
            "Respond to the latest user message, using the conversation above as context."
        )
        return "\n".join(lines)
    return _latest_user_text(messages)


def _extract_attachments_from_content(
    content: Any,  # type: ignore[explicit-any]
    *,
    cwd: str | None = None,
) -> list[dict[str, Any]]:  # type: ignore[explicit-any]
    """Extract SDK 2 ``BlobAttachment`` / ``FileAttachment`` dicts from message content."""
    if not isinstance(content, list):
        return []
    attachments: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        display_name = part.get("displayName") or part.get("filename") or part.get("name")
        display_name_str = (
            str(display_name) if isinstance(display_name, str) and display_name else None
        )

        if part_type == "input_image":
            raw_url = part.get("image_url")
            if isinstance(raw_url, dict):
                raw_url = raw_url.get("url")
            if isinstance(raw_url, str) and raw_url.startswith("data:"):
                try:
                    parsed = parse_data_uri(raw_url)
                except ValueError:
                    continue
                att: dict[str, Any] = {
                    "type": "blob",
                    "data": parsed.base64_payload,
                    "mimeType": parsed.mime_type or "image/png",
                }
                if display_name_str:
                    att["displayName"] = display_name_str
                attachments.append(att)
                continue
            raw_path = part.get("path") or part.get("file_path")
            if isinstance(raw_path, str) and raw_path.strip():
                file_att = _file_attachment(raw_path, display_name_str, cwd=cwd)
                if file_att is not None:
                    attachments.append(file_att)
        elif part_type == "input_file":
            file_data = part.get("file_data")
            if isinstance(file_data, str) and file_data.startswith("data:"):
                try:
                    parsed = parse_data_uri(file_data)
                except ValueError:
                    continue
                att = {
                    "type": "blob",
                    "data": parsed.base64_payload,
                    "mimeType": parsed.mime_type or "application/octet-stream",
                }
                if display_name_str:
                    att["displayName"] = display_name_str
                attachments.append(att)
                continue
            raw_path = part.get("path") or part.get("file_path")
            if isinstance(raw_path, str) and raw_path.strip():
                file_att = _file_attachment(raw_path, display_name_str, cwd=cwd)
                if file_att is not None:
                    attachments.append(file_att)
        elif part_type == "image":
            data = part.get("data")
            mime_type = part.get("mimeType") or part.get("media_type")
            if isinstance(data, str) and data and isinstance(mime_type, str) and mime_type:
                att = {"type": "blob", "data": data, "mimeType": mime_type}
                if display_name_str:
                    att["displayName"] = display_name_str
                attachments.append(att)
        elif part_type == "file":
            raw_path = part.get("path") or part.get("file_path")
            if isinstance(raw_path, str) and raw_path.strip():
                file_att = _file_attachment(raw_path, display_name_str, cwd=cwd)
                if file_att is not None:
                    attachments.append(file_att)
    return attachments


def _file_attachment(
    raw_path: str,
    display_name: str | None,
    *,
    cwd: str | None = None,
) -> dict[str, Any] | None:  # type: ignore[explicit-any]
    """Build an SDK 2 ``FileAttachment`` confined strictly inside ``cwd``."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        logger.warning("CopilotExecutor: rejecting malformed file attachment path")
        return None
    path_str = raw_path.strip().removeprefix("file://")
    if not path_str or "\x00" in path_str or path_str.startswith("~"):
        logger.warning("CopilotExecutor: rejecting invalid file attachment path %r", raw_path)
        return None
    try:
        root = Path(cwd or os.getcwd()).resolve(strict=True)
        if not root.is_dir():
            return None
        candidate = Path(path_str)
        if not candidate.is_absolute():
            candidate = root / candidate
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        logger.warning("CopilotExecutor: could not resolve file attachment path %r", raw_path)
        return None
    if not resolved.is_relative_to(root) or resolved == root:
        logger.warning(
            "CopilotExecutor: rejecting file attachment outside working directory: %r", raw_path
        )
        return None
    att: dict[str, Any] = {"type": "file", "path": str(resolved)}
    if display_name:
        att["displayName"] = display_name
    return att


def _latest_user_attachments(
    messages: list[Message],
    *,
    cwd: str | None = None,
) -> list[dict[str, Any]]:  # type: ignore[explicit-any]
    """Extract multimodal attachments from the latest user message."""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            return _extract_attachments_from_content(msg.get("content"), cwd=cwd)
    return []


# ---------------------------------------------------------------------------
# Bridged-tool result encoding
# ---------------------------------------------------------------------------


def _encode_tool_result(result: object) -> object:
    """Encode a bridged-tool result as a :class:`copilot.ToolResult`.

    Top-level dispatch failures, policy blocks, and errored image envelopes
    surface as failures. Image envelopes also attach SDK 2 ``ToolBinaryResult``
    entries while preserving the complete JSON text for LLM and downstream consumers.
    """
    import copilot as copilot_mod  # lazy: optional dependency

    ToolResult = copilot_mod.ToolResult
    ToolBinaryResult = getattr(copilot_mod, "ToolBinaryResult", None)

    image_result = decode_mcp_image_result(result)
    binary_results: list[Any] = []  # type: ignore[explicit-any]
    if image_result is not None and ToolBinaryResult is not None:
        for idx, block in enumerate(image_result.content):
            if block.get("type") == "image":
                data = block.get("data")
                mime_type = block.get("mimeType")
                if isinstance(data, str) and data and isinstance(mime_type, str) and mime_type:
                    binary_results.append(
                        ToolBinaryResult(
                            data=data,
                            mime_type=mime_type,
                            type="image",
                            description=f"tool image {idx + 1}",
                        )
                    )

    extra_kwargs: dict[str, Any] = (  # type: ignore[explicit-any]
        {"binary_results_for_llm": binary_results} if binary_results else {}
    )
    if isinstance(result, dict) and (
        result.get("error")
        or result.get("blocked")
        or (image_result is not None and image_result.is_error)
    ):
        text = json.dumps(result, default=str)
        return ToolResult(
            text_result_for_llm=text,
            result_type="failure",
            error=text,
            **extra_kwargs,
        )
    if isinstance(result, str):
        return ToolResult(text_result_for_llm=result)
    try:
        text = json.dumps(result, default=str)
    except (TypeError, ValueError):
        text = str(result)
    return ToolResult(text_result_for_llm=text, **extra_kwargs)


# ---------------------------------------------------------------------------
# CopilotExecutor
# ---------------------------------------------------------------------------


class _CopilotSession(Protocol):
    """SDK session methods used by the executor."""

    session_id: str

    def on(self, handler: Callable[[SessionEvent], None]) -> Callable[[], None]:
        pass

    async def send_and_wait(self, prompt: str, *, timeout: float, **kwargs: Any) -> object:  # type: ignore[explicit-any]
        pass

    async def abort(self) -> object:
        pass


@dataclass
class _CopilotSessionState:
    """Per-Omnigent-conversation SDK session state."""

    client: object | None = None
    session: _CopilotSession | None = None
    vendor_session_id: str | None = None
    system_prompt: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    tools_fingerprint: str | None = None
    has_sent_prompt: bool = False
    # Set once torn down, so a startup still in flight discards what it builds.
    closed: bool = False
    # Gateway sessions only: the create-session arguments a token refresh
    # resumes with, and when the current bearer was minted (monotonic seconds).
    session_options: dict[str, Any] = field(default_factory=dict)  # type: ignore[explicit-any]
    token_minted_at: float | None = None
    provider_config: dict[str, object] | None = None
    # call_id -> tool name, populated on TOOL_EXECUTION_START so the matching
    # TOOL_EXECUTION_COMPLETE (which carries only the id) can name its tool.
    call_names: dict[str, str] = field(default_factory=dict)
    # Tool names bridged via _make_tools (already evaluated server-side by
    # tool_dispatch.py, so skipped in native PHASE_TOOL_RESULT hooks).
    bridged_tool_names: set[str] = field(default_factory=set)
    # call_id -> deny reason (or None if allowed), populated after on_post_tool_use
    # returns so TOOL_EXECUTION_COMPLETE emits BLOCKED on denial and avoids re-eval.
    post_tool_decisions: dict[str, str | None] = field(default_factory=dict)
    # Active subagent child keys and event.agent_id -> child_key mapping.
    active_subagents: set[str] = field(default_factory=set)
    subagent_keys_by_agent_id: dict[str, str] = field(default_factory=dict)


class CopilotExecutor(Executor):
    """Execute agent turns via a persistent GitHub Copilot SDK session."""

    def __init__(
        self,
        *,
        cwd: str | None = None,
        os_env: OSEnvSpec | None = None,
        model: str | None = None,
        github_token: str | None = None,
        github_host: str | None = None,
        bundle_dir: Path | None = None,
        agent_name: str | None = None,
        skills_filter: str | list[str] = "all",
        gateway: CopilotGatewayConfig | None = None,
        provider: CopilotProviderConfig | None = None,
        byok_provider: CopilotByokProviderConfig | None = None,
        entra: CopilotEntraConfig | None = None,
        mcp_servers: dict[str, Any] | None = None,  # type: ignore[explicit-any]
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,  # type: ignore[explicit-any]
        selected_agent: str | None = None,
        resume_session_id: str | None = None,
    ) -> None:
        """Create a CopilotExecutor.

        :param cwd: Working directory the Copilot session operates in. ``None``
            falls back to ``os_env.cwd`` then the process cwd.
        :param os_env: Optional OS environment / sandbox spec (its ``cwd`` is
            used when *cwd* is unset).
        :param model: Copilot model id (e.g. ``"claude-haiku-4.5"``); a
            gateway-routed id or ``None`` falls back to Copilot's auto-select.
        :param github_token: GitHub token carrying Copilot access. ``None``
            falls back to ``COPILOT_GITHUB_TOKEN`` / ``GH_TOKEN`` /
            ``GITHUB_TOKEN`` in the environment, then the ``gh`` CLI login.
        :param github_host: GitHub Enterprise hostname (e.g. ``"acme.ghe.com"``)
            to authenticate against. ``None`` falls back to the configured
            ``copilot.github_host``, then Copilot's default ``github.com``.
        :param bundle_dir: Optional bundle directory; if a ``skills/`` subdir
            exists it is passed to SDK 2 ``skills.directories``.
        :param agent_name: Optional Omnigent agent name.
        :param skills_filter: ``"all"``, ``"none"``, or a list of skill names.
        :param gateway: Route the session through the Databricks Unity Gateway
            instead of GitHub's backend; no GitHub token is used.
        :param provider: Route the session through an Anthropic- or
            OpenAI-compatible endpoint instead of GitHub's backend; no GitHub
            token is used. Mutually exclusive with *gateway*.
        :raises ValueError: If both *gateway* and *provider* are set.
        :param byok_provider: Generic BYOK provider (OpenAI, Anthropic, Azure
            Foundry, Google); disables CAPI and skips GitHub auth.
        :param entra: Optional Microsoft Entra ID auth config for ``CopilotClient``.
        :param mcp_servers: Optional SDK 2 ``mcp.servers`` map.
        :param skill_directories: Explicit SDK 2 ``skills.directories`` paths.
        :param custom_agents: Optional SDK 2 ``agents.definitions`` list.
        :param selected_agent: Optional SDK 2 ``agents.selected`` agent name.
        :param resume_session_id: Optional vendor session id to resume on first turn.
        """
        if gateway is not None and provider is not None:
            raise ValueError("CopilotExecutor takes a gateway or a provider, not both")
        reject_unsupported_harness_sandbox(os_env, "Copilot")
        self._cwd = cwd or (os_env.cwd if os_env is not None else None)
        self._os_env_spec = os_env
        self._model_override = model
        self._gateway = gateway
        self._provider = provider
        self._byok_provider = byok_provider
        self._entra = entra
        self._mcp_servers = dict(mcp_servers) if mcp_servers else None
        self._skill_directories = list(skill_directories) if skill_directories else None
        self._custom_agents = list(custom_agents) if custom_agents else None
        self._selected_agent = selected_agent
        self._resume_session_id = resume_session_id
        if gateway is not None or provider is not None or byok_provider is not None:
            self._github_host: str | None = None
            self._github_token: str | None = None
        else:
            # Resolved before the token: a GHE user's token must come from that host.
            self._github_host = github_host or _configured_github_host()
            self._github_token = github_token or _ambient_github_token(self._github_host)
        self._bundle_dir = bundle_dir
        self._agent_name = agent_name
        self._skills_filter = skills_filter
        self._session_states: dict[str, _CopilotSessionState] = {}
        # Installed by the runtime adapter; routes a bridged-tool call back into
        # Omnigent's session (policy gating, sub-agent dispatch, logging).
        self._tool_executor: ToolExecutor | None = None
        # Installed by the runtime adapter; evaluates PHASE_LLM_REQUEST /
        # PHASE_LLM_RESPONSE / PHASE_TOOL_CALL / PHASE_TOOL_RESULT policies.
        self._policy_evaluator: Callable[[str, dict[str, object]], Awaitable[object]] | None = None
        # Installed by the runtime adapter; surfaces native-tool calls to the
        # user via the web-UI elicitation approval card.
        self._elicitation_handler: Callable[[str, dict[str, object]], Awaitable[Any]] | None = (  # type: ignore[explicit-any]
            None
        )
        # Optional adapter-wired bridges for multi-choice approval and interactive user input.
        self._elicitation_choice_handler: (
            Callable[[str, dict[str, object], Sequence[str]], Awaitable[str | None]] | None
        ) = None
        self._form_elicitation_handler: Callable[[str, Any], Awaitable[Any]] | None = None  # type: ignore[explicit-any]
        self._ask_question_handler: Callable[[dict[str, Any]], Awaitable[Any]] | None = None  # type: ignore[explicit-any]

    def supports_streaming(self) -> bool:
        return True

    def supports_tool_calling(self) -> bool:
        return True

    def handles_tools_internally(self) -> bool:
        # Bridged tools execute in-band via the SDK tool handler (which calls
        # ``_tool_executor``), so the runtime adapter must NOT re-dispatch the
        # observed tool events — same contract as claude-sdk / cursor.
        return True

    def supports_live_message_queue(self) -> bool:
        return True

    def preserves_message_content_blocks(self) -> bool:
        return True

    def vendor_session_id(self, session_key: str) -> str | None:
        """Return the tracked Copilot SDK session id for *session_key*, if any."""
        state = self._session_states.get(session_key)
        if state is None:
            return None
        return state.vendor_session_id or (
            getattr(state.session, "session_id", None) if state.session is not None else None
        )

    def _session_key(self, messages: list[Message]) -> str:
        if messages:
            last = messages[-1]
            if last.get("session_id"):
                return str(last["session_id"])
            meta = last.get("metadata", {})
            if isinstance(meta, dict) and meta.get("session_id"):
                return str(meta["session_id"])
        return "__default__"

    # -- tool bridge --------------------------------------------------------

    def _make_tools(self, tools: list[ToolSpec]) -> list[Any]:  # type: ignore[explicit-any]
        """Build the SDK ``tools`` list from Omnigent ToolSpecs.

        Each tool's async ``handler`` is awaited by the SDK in its own event
        loop, so it bridges straight into ``_tool_executor`` — no thread hop.
        ``skip_permission=True`` because Omnigent's policy layer (and the
        ``_tool_executor`` round-trip) already governs these tools; the SDK
        permission prompt would be redundant and would stall a headless turn.
        """
        from copilot import Tool  # lazy: optional dependency

        built: list[Any] = []  # type: ignore[explicit-any]
        for spec in tools:
            name = spec.get("name")
            if not isinstance(name, str) or not name:
                continue
            params = spec.get("parameters")
            built.append(
                Tool(
                    name=name,
                    description=spec.get("description") or "",
                    handler=self._make_handler(name),
                    parameters=params
                    if isinstance(params, dict)
                    else {"type": "object", "properties": {}},
                    skip_permission=True,
                )
            )
        return built

    def _make_handler(self, tool_name: str) -> Callable[[Any], Awaitable[Any]]:  # type: ignore[explicit-any]
        """Build an async ``handler`` that bridges a Copilot tool call to Omnigent.

        Awaited by the SDK in its event loop, so it ``await``\\s the main-loop
        ``_tool_executor`` directly. Any exception becomes a tool *failure*
        result rather than propagating into the SDK turn.
        """

        async def handler(invocation: Any) -> Any:  # type: ignore[explicit-any]
            from copilot import ToolResult  # lazy: optional dependency

            if self._tool_executor is None:
                return ToolResult(
                    text_result_for_llm=(
                        f"Tool {tool_name!r} is unavailable: no tool executor wired."
                    ),
                    result_type="failure",
                    error="no tool executor wired",
                )
            raw_args = getattr(invocation, "arguments", None)
            args = _coerce_args(raw_args)
            try:
                result = await self._tool_executor(tool_name, dict(args))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — surface as a tool failure
                return ToolResult(
                    text_result_for_llm=f"Tool {tool_name!r} failed: {exc}",
                    result_type="failure",
                    error=str(exc),
                )
            return _encode_tool_result(result)

        return handler

    # -- session lifecycle --------------------------------------------------

    async def _on_permission_request(
        self,
        request: PermissionRequest,
        _invocation: PermissionInvocation,
    ) -> PermissionRequestResult:
        """Gate a Copilot NATIVE-tool permission request through policy + elicitation.

        Two-stage gate:
        1. Policy hard-deny (``PHASE_TOOL_CALL``) rejects immediately without prompting.
        2. User elicitation surfaces Approve Once / Approve for Session / Reject
           (via ``_elicitation_choice_handler`` or ``_elicitation_handler``).
        """
        import copilot.rpc as copilot_rpc  # lazy: optional dependency

        PermissionDecisionApproveOnce = copilot_rpc.PermissionDecisionApproveOnce
        PermissionDecisionReject = copilot_rpc.PermissionDecisionReject
        PermissionDecisionApproveForSession = getattr(
            copilot_rpc, "PermissionDecisionApproveForSession", None
        )

        try:
            name, args = _permission_policy_input(request, cwd=self._cwd)
        except _PermissionPolicyInputError as exc:
            return PermissionDecisionReject(feedback=f"Denied by Omnigent policy: {exc}")

        # Stage 1 — hard policy deny: block immediately, no elicitation.
        evaluator = self._policy_evaluator
        if evaluator is not None:
            verdict = await evaluator("PHASE_TOOL_CALL", {"name": name, "arguments": args})
            if getattr(verdict, "action", "") == "POLICY_ACTION_DENY":
                reason = getattr(verdict, "reason", "") or "blocked by policy"
                return PermissionDecisionReject(feedback=f"Denied by Omnigent policy: {reason}")

        # Stage 2 — user elicitation: multi-choice scopes first, else binary card.
        can_offer_session = bool(getattr(request, "can_offer_session_approval", True))
        choice_handler = self._elicitation_choice_handler
        if choice_handler is not None:
            choices = (
                ("Approve once", "Approve for session", "Reject")
                if can_offer_session
                else ("Approve once", "Reject")
            )
            chosen = await choice_handler(name, args, choices)
            if chosen == "Approve for session" and can_offer_session:
                if PermissionDecisionApproveForSession is not None:
                    return PermissionDecisionApproveForSession()
                return PermissionDecisionApproveOnce(approved_interactively=True)
            if chosen == "Approve once":
                return PermissionDecisionApproveOnce(approved_interactively=True)
            return PermissionDecisionReject(feedback="Denied via Omnigent approval UI")

        handler = self._elicitation_handler
        if handler is not None:
            decision = await handler(name, args)
            if isinstance(decision, str) and decision.strip().lower() in (
                "session",
                "approve-for-session",
                "approve_for_session",
                "approve for session",
            ):
                if can_offer_session and PermissionDecisionApproveForSession is not None:
                    return PermissionDecisionApproveForSession()
                return PermissionDecisionApproveOnce(approved_interactively=True)
            if not decision:
                return PermissionDecisionReject(feedback="Denied via Omnigent approval UI")
            return PermissionDecisionApproveOnce(approved_interactively=True)

        # No human to ask: never auto-approve what managed settings require a
        # person to approve (the SDK's ``approve_all`` refuses these too).
        if _invocation.get("managed_settings_enabled", False) or (
            getattr(request, "managed_approval_required", False) is True
        ):
            return PermissionDecisionReject(feedback="Managed approval required")
        return PermissionDecisionApproveOnce()

    async def _on_user_input_request(
        self,
        request: dict[str, Any],  # type: ignore[explicit-any]
        _invocation: dict[str, str],
    ) -> dict[str, Any]:  # type: ignore[explicit-any]
        """Bridge SDK 2 ``ask_user`` / user-input requests to Omnigent elicitation."""
        question = str(request.get("question") or "")
        raw_choices = request.get("choices")
        choices = [str(c) for c in raw_choices if c] if isinstance(raw_choices, list) else []
        allow_freeform = bool(request.get("allowFreeform", True))

        form_handler = self._form_elicitation_handler
        if form_handler is not None:
            from omnigent.server.schemas import ElicitationRequestParams

            answer_prop: dict[str, Any] = {"type": "string"}  # type: ignore[explicit-any]
            if choices and not allow_freeform:
                answer_prop["enum"] = choices
            elif choices:
                answer_prop["description"] = f"Options: {', '.join(choices)}"
            params = ElicitationRequestParams(
                mode="form",
                message=question or "Copilot is requesting input",
                requestedSchema={
                    "type": "object",
                    "properties": {"answer": answer_prop},
                    "required": ["answer"],
                },
                url=None,
                phase="user_input",
                policy_name="copilot_user_input",
                content_preview=question[:300],
            )
            elicitation_id = f"elicit_{secrets.token_hex(16)}"
            result = await form_handler(elicitation_id, params)
            if getattr(result, "action", None) == "accept":
                content = getattr(result, "content", None)
                if isinstance(content, dict):
                    answer = content.get("answer")
                    if not isinstance(answer, str):
                        answer = next((v for v in content.values() if isinstance(v, str)), "")
                    if answer:
                        return {"answer": answer, "wasFreeform": answer not in choices}
            return {"answer": "", "wasFreeform": True}

        choice_handler = self._elicitation_choice_handler
        if choice_handler is not None and choices:
            chosen = await choice_handler(
                "ask_user",
                {"question": question, "choices": choices},
                choices,
            )
            if chosen:
                return {"answer": chosen, "wasFreeform": chosen not in choices}
            return {"answer": "", "wasFreeform": True}

        return {"answer": "", "wasFreeform": True}

    def _find_session_state_by_vendor_id(self, session_id: object) -> _CopilotSessionState | None:
        if not isinstance(session_id, str) or not session_id:
            return None
        for st in self._session_states.values():
            if st.closed:
                continue
            if st.vendor_session_id == session_id or (
                st.session is not None and getattr(st.session, "session_id", None) == session_id
            ):
                return st
        return None

    async def _on_post_tool_use(
        self,
        hook_input: dict[str, Any],  # type: ignore[explicit-any]
        invocation: dict[str, str],
    ) -> dict[str, Any] | None:  # type: ignore[explicit-any]
        """Evaluate ``PHASE_TOOL_RESULT`` policy after a native tool finishes.

        Fails open on evaluator errors (matching Omnigent's tool-result phase
        contract). On ``POLICY_ACTION_DENY``, replaces the tool output before it
        reaches the model.
        """
        evaluator = self._policy_evaluator
        if evaluator is None:
            return None
        session_id = hook_input.get("sessionId") or (
            invocation.get("session_id") if isinstance(invocation, dict) else None
        )
        owner = self._find_session_state_by_vendor_id(session_id)
        tool_name = str(hook_input.get("toolName") or "tool")
        if owner is not None and tool_name in owner.bridged_tool_names:
            return None
        tool_args = _coerce_args(hook_input.get("toolArgs"))
        tool_result = hook_input.get("toolResult")
        call_id = hook_input.get("toolCallId")
        try:
            verdict = await evaluator(
                "PHASE_TOOL_RESULT",
                {"name": tool_name, "arguments": tool_args, "result": tool_result},
            )
        except Exception as exc:  # noqa: BLE001 — PHASE_TOOL_RESULT fails open
            logger.warning("CopilotExecutor PHASE_TOOL_RESULT policy eval failed: %s", exc)
            return None
        if getattr(verdict, "action", "") == "POLICY_ACTION_DENY":
            reason = getattr(verdict, "reason", "") or "blocked by policy"
            if owner is not None and isinstance(call_id, str) and call_id:
                owner.post_tool_decisions[call_id] = reason
            from copilot import ToolResult  # lazy: optional dependency

            denied = ToolResult(
                text_result_for_llm=f"Tool result denied by Omnigent policy: {reason}",
                result_type="denied",
                error=reason,
            )
            return {"modifiedResult": denied, "suppressOutput": True}
        if owner is not None and isinstance(call_id, str) and call_id:
            owner.post_tool_decisions[call_id] = None
        return None

    def _resolve_skill_options(self) -> dict[str, Any] | None:  # type: ignore[explicit-any]
        """Build SDK 2 ``skills`` options from configured directories and bundle."""
        if self._skills_filter == "none":
            return {"enabled": False}
        directories: list[str] = []
        if self._skill_directories:
            directories.extend(os.path.abspath(d) for d in self._skill_directories)
        if self._bundle_dir is not None:
            bundle_skills = self._bundle_dir / "skills"
            if bundle_skills.is_dir():
                resolved = os.path.abspath(str(bundle_skills))
                if resolved not in directories:
                    directories.append(resolved)
        if not directories:
            return None
        return {"enabled": True, "directories": directories}

    def _resolve_agent_options(self) -> dict[str, Any] | None:  # type: ignore[explicit-any]
        """Build SDK 2 ``agents`` options from custom agent definitions / selection."""
        opts: dict[str, Any] = {}  # type: ignore[explicit-any]
        if self._custom_agents:
            opts["definitions"] = list(self._custom_agents)
        if self._selected_agent:
            opts["selected"] = self._selected_agent
        return opts or None

    async def _ensure_session(
        self,
        state: _CopilotSessionState,
        model: str | None,
        tools: list[ToolSpec],
        system_prompt: str,
        reasoning_effort: str | None = None,
        resume_session_id: str | None = None,
    ) -> None:
        """Start the SDK client and create (or resume) the session if not already live.

        On any bring-up failure the partially-started client is stopped before
        propagating, so a bad token / launch error can't orphan the Copilot
        CLI subprocess.
        """
        if state.session is not None:
            return
        try:
            from copilot import CopilotClient, RuntimeConnection
        except ImportError as exc:
            from omnigent.onboarding.copilot_auth import COPILOT_EXTRA
            from omnigent.onboarding.extra_install import extra_install_display

            raise ImportError(
                "CopilotExecutor requires the 'microsoft-copilot-sdk' package. "
                f"Install it with: {extra_install_display(COPILOT_EXTRA)}"
            ) from exc

        # The Copilot SDK rejects a relative working_directory ("Directory path
        # must be absolute"), and a spec / os_env can hand us a relative cwd
        # (e.g. ``.``), so always resolve to an absolute path.
        cwd = os.path.abspath(self._cwd or os.getcwd())
        provider: dict[str, object] | None = None
        client_github: ClientGitHubOptions
        if self._gateway is not None or self._provider is not None:
            if model is None:
                raise ValueError(
                    "the Databricks gateway needs a model; set executor.model to a "
                    "Databricks serving endpoint id (databricks-*)"
                    if self._gateway is not None
                    else "the Copilot model provider needs a model; set executor.model "
                    "or the provider's models.default"
                )
            provider = await self._byok_provider_config(model)
            state.provider_config = provider
            if state.closed:
                return
            state.token_minted_at = time.monotonic()
            client_github = {"use_logged_in_user": False}
        elif self._byok_provider is not None:
            client_github = {"use_logged_in_user": False}
        else:
            client_github = {"token": self._github_token}

        client_kwargs: dict[str, Any] = {  # type: ignore[explicit-any]
            "mode": "coding-agent",
            "runtime": RuntimeConnection.for_spawned_stdio(
                working_directory=cwd, env=_runtime_env(self._github_host)
            ),
            "github": client_github,
            "observability": {"log_level": "error"},
        }
        if self._entra is not None:
            client_kwargs["entra"] = self._entra.to_sdk_config()

        # SDK 2 defaults to in-process hosting, but this harness needs a child env
        # and cwd. Construction may download the runtime, so keep it off the loop.
        client = await asyncio.to_thread(CopilotClient, **client_kwargs)
        if state.closed:
            return
        try:
            # ``start()`` is inside the try: it spawns the Copilot CLI
            # subprocess *before* connecting/verifying, and the SDK's own error
            # path re-raises without terminating that subprocess — only
            # ``client.stop()`` reaps it. So a start failure (bad token, version
            # skew) must still hit ``_safe_stop`` below, or it orphans the CLI.
            await client.start()
            if state.closed:
                await _safe_stop(client)
                return
            # ``append`` keeps Copilot's own operating instructions (how to use
            # its built-in tools) and layers the Omnigent agent's system prompt
            # on top — a ``replace`` would strip the tool-use guidance the model
            # relies on. ``None`` when the spec carries no system prompt.
            system_message: SystemMessageConfig | None = (
                {"mode": "append", "content": system_prompt} if system_prompt else None
            )
            session_options: dict[str, Any] = {  # type: ignore[explicit-any]
                "model": model,
                "system_message": system_message,
                "working_directory": cwd,
                "permissions": {"on_request": self._on_permission_request},
                "interaction": {"on_user_input_request": self._on_user_input_request},
                "hooks": {"handlers": {"on_post_tool_use": self._on_post_tool_use}},
                "events": {
                    "streaming": True,
                    "include_sub_agent_streaming_events": True,
                },
                "tools": {"definitions": self._make_tools(tools) or None},
                "inference": {"reasoning_effort": reasoning_effort or None},
            }
            if provider is not None:
                assert model is not None
                session_options["github"] = _gateway_session_github()
                session_options["inference"] = _gateway_session_inference(
                    provider, model, reasoning_effort
                )
            elif self._byok_provider is not None:
                session_options["github"] = _gateway_session_github()
                session_options["inference"] = _byok_session_inference(
                    self._byok_provider, model, reasoning_effort
                )
            if self._mcp_servers:
                session_options["mcp"] = {"servers": dict(self._mcp_servers)}
            skill_opts = self._resolve_skill_options()
            if skill_opts is not None:
                session_options["skills"] = skill_opts
            agent_opts = self._resolve_agent_options()
            if agent_opts is not None:
                session_options["agents"] = agent_opts

            session = None
            resumed_existing = False
            target_resume_id = (
                resume_session_id or state.vendor_session_id or self._resume_session_id
            )
            if target_resume_id and callable(getattr(client, "resume_session", None)):
                try:
                    session = await client.resume_session(target_resume_id, **session_options)
                    resumed_existing = session is not None
                except Exception as exc:  # noqa: BLE001 — fall back cleanly to create_session
                    logger.warning(
                        "CopilotExecutor: resume_session(%r) failed (%s); creating fresh session",
                        target_resume_id,
                        exc,
                    )
            if session is None:
                session = await client.create_session(**session_options)
            if state.closed:
                await _safe_stop(session)
                await _safe_stop(client)
                return
        except BaseException:
            await _safe_stop(client)
            raise
        state.client = client
        state.session = session
        state.vendor_session_id = getattr(session, "session_id", None) or state.vendor_session_id
        state.session_options = session_options
        state.bridged_tool_names = {
            name for t in tools if isinstance((name := t.get("name")), str) and name
        }
        if resumed_existing:
            state.has_sent_prompt = True

    async def _byok_provider_config(self, model: str) -> dict[str, object]:
        """Mint a bearer and build the SDK ``ProviderConfig`` for *model*."""
        if self._gateway is not None:
            token = await _mint_gateway_token(self._gateway.auth_command)
            return gateway_provider_config(self._gateway, model, token)
        provider = self._provider
        if provider is None:
            raise RuntimeError("the Copilot session has no model provider")
        token = await _mint_gateway_token(
            provider.auth_command,
            source="the Copilot model provider",
            fix="check the provider's api_key or auth_command and retry",
        )
        return {"name": "compatible", **provider.provider_config(token)}

    async def _refresh_gateway_token(self, state: _CopilotSessionState, model: str) -> None:
        """Re-mint an aged gateway or provider bearer and resume the session with it.

        Resuming keeps the conversation the SDK session already holds; only the
        provider credential changes. Runs before each turn, so a single turn
        that outlives the bearer it started with fails and the next re-mints.
        """
        transport = self._gateway or self._provider
        if transport is None or state.session is None or state.token_minted_at is None:
            return
        if time.monotonic() - state.token_minted_at < transport.refresh_interval_s:
            return
        client: Any = state.client  # type: ignore[explicit-any]
        provider = await self._byok_provider_config(model)
        if state.closed or state.session is None:
            return
        if provider == state.provider_config:
            state.token_minted_at = time.monotonic()
            return
        resume_options = dict(state.session_options)
        resume_options["github"] = _gateway_session_github()
        resume_options["inference"] = _gateway_session_inference(
            provider, model, state.reasoning_effort
        )
        resumed = await client.resume_session(state.session.session_id, **resume_options)
        if state.closed:
            await _safe_stop(resumed)
            return
        state.session = resumed
        state.session_options = resume_options
        state.provider_config = provider
        state.token_minted_at = time.monotonic()

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        session_key = self._session_key(messages)
        requested_model = (config.model if config else None) or self._model_override
        if self._gateway is not None and requested_model:
            model: str | None = _gateway_wire_model(requested_model)
        elif self._provider is not None or self._byok_provider is not None:
            # The spawn env resolved this launch's model against the provider's
            # aliases; a raw per-turn value would bypass them. Not a Copilot catalog id.
            model = self._model_override or requested_model
        else:
            model = _resolve_model(requested_model)
        reasoning_effort = _resolve_reasoning_effort(config)
        tools_fp = _tools_fingerprint(tools)
        resume_id = (
            str(config.extra["resume_session_id"])
            if config is not None and config.extra.get("resume_session_id")
            else None
        )
        state = self._session_states.setdefault(session_key, _CopilotSessionState())

        # System prompt and tool set are fixed at session creation. When only
        # model or reasoning_effort changed on a standard Copilot session, try
        # SDK 2 ``switch_model`` in place before falling back to a fresh session.
        if state.session is not None:
            structural_change = (
                state.system_prompt != system_prompt or state.tools_fingerprint != tools_fp
            )
            model_or_effort_change = (
                state.model != model or state.reasoning_effort != reasoning_effort
            )
            if structural_change:
                await self._close_state(state)
                state = _CopilotSessionState()
                self._session_states[session_key] = state
            elif model_or_effort_change:
                switched = False
                switch_fn: Any = getattr(state.session, "switch_model", None)  # type: ignore[explicit-any]
                if (
                    self._gateway is None
                    and self._provider is None
                    and self._byok_provider is None
                    and model is not None
                    and callable(switch_fn)
                ):
                    try:
                        maybe_result = switch_fn(model, reasoning_effort=reasoning_effort)
                        switch_result = (
                            await maybe_result
                            if inspect.isawaitable(maybe_result)
                            else maybe_result
                        )
                        switched = _model_switch_applied(switch_result, model)
                        if not switched:
                            logger.warning(
                                "CopilotExecutor: switch_model(%r, %r) not applied "
                                "(status=%r, deferred=%r); recreating",
                                model,
                                reasoning_effort,
                                getattr(switch_result, "status", None),
                                getattr(switch_result, "deferred", None),
                            )
                    except Exception as exc:  # noqa: BLE001 — fall back to fresh session
                        logger.warning(
                            "CopilotExecutor: switch_model(%r, %r) failed (%s); recreating",
                            model,
                            reasoning_effort,
                            exc,
                        )
                if switched:
                    state.model = model
                    state.reasoning_effort = reasoning_effort
                else:
                    await self._close_state(state)
                    state = _CopilotSessionState()
                    self._session_states[session_key] = state

        state.system_prompt = system_prompt
        state.model = model
        state.reasoning_effort = reasoning_effort
        state.tools_fingerprint = tools_fp
        state.bridged_tool_names = {
            name for t in tools if isinstance((name := t.get("name")), str) and name
        }
        state.post_tool_decisions.clear()

        try:
            await self._ensure_session(
                state,
                model,
                tools,
                system_prompt,
                reasoning_effort,
                resume_session_id=resume_id,
            )
            if model is not None:
                await self._refresh_gateway_token(state, model)
        except Exception as exc:  # noqa: BLE001 — surfaced as ExecutorError (CancelledError propagates)
            if state.closed:
                return
            # Drop only this turn's state; an interrupt may have installed a replacement.
            if self._session_states.get(session_key) is state:
                del self._session_states[session_key]
            await self._close_state(state)
            yield ExecutorError(message=f"Failed to start copilot-sdk session: {exc}")
            return
        if state.closed or state.session is None:
            return

        is_first_turn = not state.has_sent_prompt
        attachments = _latest_user_attachments(messages, cwd=self._cwd)
        prompt = _build_copilot_prompt(messages, is_first_turn=is_first_turn)
        if not prompt and not attachments:
            yield TurnComplete(response=None)
            return
        if not prompt and attachments:
            prompt = "Please inspect the attached file(s)."

        # PHASE_LLM_REQUEST policy (parity with claude-sdk / cursor / pi):
        # evaluate before the LLM call so a DENY blocks it. No-op when unwired.
        policy_eval = self._policy_evaluator
        if policy_eval is not None:
            req_verdict = await policy_eval(
                "PHASE_LLM_REQUEST",
                {
                    "model": model or "auto",
                    "messages_count": sum(1 for m in messages if m.get("role") == "user") or 1,
                    "tools_count": len(tools),
                    "system_prompt_preview": system_prompt[:200] if system_prompt else "",
                    "last_user_message": _latest_user_text(messages)[:500],
                },
            )
            if getattr(req_verdict, "action", "") == "POLICY_ACTION_DENY":
                reason = getattr(req_verdict, "reason", "") or "no reason given"
                yield ExecutorError(message=f"LLM call denied by policy: {reason}")
                return

        state.has_sent_prompt = True
        session = state.session
        assert session is not None

        # Stream the session's events into a queue from the SDK's ``on`` callback
        # (invoked in the SDK loop), then drain-and-translate them here while the
        # ``send_and_wait`` task runs. Unsubscribe + drain when the send completes.
        queue: asyncio.Queue[Any] = asyncio.Queue()  # type: ignore[explicit-any]

        def _on_event(event: Any) -> None:  # type: ignore[explicit-any]
            queue.put_nowait(event)

        unsubscribe = session.on(_on_event)
        send_kwargs: dict[str, Any] = {"timeout": _SEND_TIMEOUT_S}  # type: ignore[explicit-any]
        if attachments:
            send_kwargs["attachments"] = attachments
        send_task: asyncio.Task[Any] = asyncio.ensure_future(  # type: ignore[explicit-any]
            session.send_and_wait(prompt, **send_kwargs)
        )

        response_text = ""
        tool_calls = 0
        usage_acc: dict[str, int] = {}
        usage_model: str | None = None
        turn_error: str | None = None
        # A tool call between two assistant text blocks means they are distinct
        # narration segments (pre- vs post-tool); insert a paragraph break so
        # they don't render as one run-on string. Streamed deltas of a single
        # response (no tool between) still concatenate seamlessly.
        separate_next_text = False

        async def _drain(event: Any) -> AsyncIterator[ExecutorEvent]:  # type: ignore[explicit-any]
            nonlocal response_text, tool_calls, separate_next_text, usage_model, turn_error
            etype = str(getattr(event, "type", ""))
            data = _event_data(event)
            event_agent_id = _event_agent_id(event)
            if etype.endswith("ASSISTANT_MESSAGE_DELTA"):
                if event_agent_id is not None:
                    return
                text = str(data.get("deltaContent") or "")
                if text:
                    if separate_next_text and response_text:
                        trailing = len(response_text) - len(response_text.rstrip("\n"))
                        leading = len(text) - len(text.lstrip("\n"))
                        if trailing + leading < 2:
                            text = "\n" * (2 - trailing - leading) + text
                    separate_next_text = False
                    response_text += text
                    yield TextChunk(text=text)
            elif etype.endswith("ASSISTANT_REASONING_DELTA"):
                if event_agent_id is not None:
                    return
                text = str(data.get("deltaContent") or "")
                if text:
                    yield ReasoningChunk(delta=text, event_type="reasoning_text")
            elif etype.endswith("TOOL_EXECUTION_START"):
                name = str(data.get("toolName") or "tool")
                call_id = data.get("toolCallId")
                args = _coerce_args(data.get("arguments"))
                if call_id:
                    state.call_names[str(call_id)] = name
                if event_agent_id is not None:
                    child_key = state.subagent_keys_by_agent_id.get(event_agent_id)
                    if child_key is None:
                        if event_agent_id in state.active_subagents:
                            child_key = event_agent_id
                        elif len(state.active_subagents) == 1:
                            child_key = next(iter(state.active_subagents))
                        else:
                            child_key = event_agent_id
                    yield SubAgentToolCall(
                        child_key=child_key,
                        call_id=str(call_id or f"subcall_{secrets.token_hex(6)}"),
                        name=name,
                        args=args,
                    )
                    return
                tool_calls += 1
                separate_next_text = True
                yield ToolCallRequest(
                    name=name,
                    args=args,
                    metadata={"call_id": call_id},
                )
            elif etype.endswith("TOOL_EXECUTION_COMPLETE"):
                if event_agent_id is not None:
                    return
                call_id = data.get("toolCallId")
                call_id_str = str(call_id) if call_id else ""
                name = state.call_names.get(call_id_str, "tool") if call_id_str else "tool"
                result = _unwrap_tool_result(data.get("result"))
                classification = classify_tool_result(result)
                status = classification.status
                error = classification.error or None
                raw_error = data.get("error")
                if data.get("success") is False or raw_error:
                    status = ToolCallStatus.ERROR
                    error = error or _unwrap_tool_error(raw_error) or "tool call failed"
                # Skip PHASE_TOOL_RESULT for Omnigent's own bridged tools (already
                # evaluated server-side in tool_dispatch.py). For native tools,
                # propagate hook denials as BLOCKED or run the fallback check.
                if name not in state.bridged_tool_names:
                    if call_id_str and call_id_str in state.post_tool_decisions:
                        deny_reason = state.post_tool_decisions.pop(call_id_str)
                        if deny_reason is not None:
                            status = ToolCallStatus.BLOCKED
                            error = deny_reason
                            result = None
                    elif policy_eval is not None:
                        try:
                            tr_verdict = await policy_eval(
                                "PHASE_TOOL_RESULT",
                                {"name": name, "result": result},
                            )
                        except Exception as exc:  # noqa: BLE001 — PHASE_TOOL_RESULT fails open
                            logger.warning(
                                "CopilotExecutor PHASE_TOOL_RESULT eval failed on complete: %s",
                                exc,
                            )
                            tr_verdict = None
                        if getattr(tr_verdict, "action", "") == "POLICY_ACTION_DENY":
                            status = ToolCallStatus.BLOCKED
                            error = getattr(tr_verdict, "reason", "") or "blocked by policy"
                            result = None
                separate_next_text = True
                yield ToolCallComplete(
                    name=name,
                    status=status,
                    result=result,
                    error=error,
                    metadata={"call_id": call_id},
                )
            elif etype.endswith("SUBAGENT_STARTED"):
                child_key = str(
                    data.get("toolCallId")
                    or event_agent_id
                    or data.get("agentName")
                    or f"sub_{secrets.token_hex(4)}"
                )
                title = str(data.get("agentDisplayName") or data.get("agentName") or "Subagent")
                task = str(data.get("agentDescription") or "")
                state.active_subagents.add(child_key)
                state.subagent_keys_by_agent_id[child_key] = child_key
                if event_agent_id is not None:
                    state.subagent_keys_by_agent_id[event_agent_id] = child_key
                yield SubAgentStarted(child_key=child_key, title=title, task=task)
            elif etype.endswith("SUBAGENT_COMPLETED"):
                child_key = str(
                    data.get("toolCallId")
                    or (
                        state.subagent_keys_by_agent_id.get(event_agent_id)
                        if event_agent_id is not None
                        else None
                    )
                    or data.get("agentName")
                    or "subagent"
                )
                state.active_subagents.discard(child_key)
                for aid in [
                    k for k, v in state.subagent_keys_by_agent_id.items() if v == child_key
                ]:
                    state.subagent_keys_by_agent_id.pop(aid, None)
                cancelled = bool(data.get("cancelled", False))
                yield SubAgentCompleted(
                    child_key=child_key,
                    ok=not cancelled,
                    summary="Cancelled" if cancelled else "",
                )
            elif etype.endswith("SUBAGENT_FAILED"):
                child_key = str(
                    data.get("toolCallId")
                    or (
                        state.subagent_keys_by_agent_id.get(event_agent_id)
                        if event_agent_id is not None
                        else None
                    )
                    or data.get("agentName")
                    or "subagent"
                )
                state.active_subagents.discard(child_key)
                for aid in [
                    k for k, v in state.subagent_keys_by_agent_id.items() if v == child_key
                ]:
                    state.subagent_keys_by_agent_id.pop(aid, None)
                yield SubAgentCompleted(
                    child_key=child_key,
                    ok=False,
                    summary=str(data.get("error") or "Subagent failed"),
                )
            elif etype.endswith("ASSISTANT_USAGE"):
                usage_model = data.get("model") or usage_model
                _accumulate_usage(usage_acc, data)
            elif etype.endswith(("SESSION_ERROR", "MODEL_CALL_FAILURE")):
                turn_error = str(
                    data.get("message") or data.get("errorMessage") or "copilot session error"
                )
            elif etype.endswith("SESSION_COMPACTION_START"):
                yield CompactionStarted()
            elif etype.endswith("SESSION_COMPACTION_COMPLETE"):
                # The Copilot SDK auto-compacted the session's context window.
                # Surface it as a CompactionComplete so the runner persists a
                # compaction item and a resumed session gets the pre-compacted
                # summary instead of replaying the full transcript (parity with
                # claude-sdk / openai-agents). Only a *successful* compaction
                # counts; ``success`` is False on a failed/aborted attempt.
                if data.get("success"):
                    post_tokens = data.get("postCompactionTokens")
                    yield CompactionComplete(
                        # Copilot uniquely reports the real summary text; fall
                        # back to a synthetic placeholder like the peers do.
                        summary=str(
                            data.get("summaryContent")
                            or "[GitHub Copilot compaction: context was automatically compacted]"
                        ),
                        # Post-compaction context size (same semantic as the
                        # peers' ``context_tokens``).
                        token_count=(
                            int(post_tokens) if isinstance(post_tokens, (int, float)) else 0
                        ),
                        model=usage_model or model,
                        # The event carries no message list; resume falls back to
                        # the summary (allowed by the field's contract).
                        compacted_messages=None,
                    )

        try:
            while True:
                getter: asyncio.Task[Any] = asyncio.ensure_future(queue.get())  # type: ignore[explicit-any]
                done, _pending = await asyncio.wait(
                    {getter, send_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if getter in done:
                    event = getter.result()
                    async for ev in _drain(event):
                        yield ev
                else:
                    getter.cancel()
                if send_task.done():
                    # The turn ended — drain whatever is still queued, then stop.
                    while not queue.empty():
                        async for ev in _drain(queue.get_nowait()):
                            yield ev
                    break
            final_event = send_task.result()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("copilot-sdk turn failed mid-stream")
            await self.close_session(session_key)
            yield ExecutorError(message=f"copilot-sdk turn failed: {exc}", retryable=True)
            return
        finally:
            unsubscribe()
            if not send_task.done():
                send_task.cancel()

        # Surface a mid-turn error event (``SESSION_ERROR`` / ``MODEL_CALL_FAILURE``)
        # whenever the turn did NOT produce a successful final message — even if
        # some text streamed first. Reporting a failed turn as a clean
        # ``TurnComplete`` with partial text would mask the failure (a turn that
        # errored after partial output would look successful). A real final
        # ASSISTANT_MESSAGE (``final_event`` set) means the SDK completed the turn,
        # so a stray earlier event is not treated as fatal.
        if turn_error and final_event is None:
            await self.close_session(session_key)
            yield ExecutorError(message=f"copilot-sdk run error: {turn_error}", retryable=True)
            return

        # Prefer the streamed text (which carries the paragraph breaks inserted
        # above); fall back to the final ASSISTANT_MESSAGE content only when
        # nothing streamed (e.g. a tool-only turn).
        final = response_text or _final_message_text(final_event) or None

        # PHASE_LLM_RESPONSE policy (parity with the peer harnesses).
        if policy_eval is not None:
            resp_verdict = await policy_eval(
                "PHASE_LLM_RESPONSE",
                {
                    "model": model or "auto",
                    "text_preview": response_text[:500] if response_text else "",
                    "tool_calls_count": tool_calls,
                },
            )
            if getattr(resp_verdict, "action", "") == "POLICY_ACTION_DENY":
                reason = getattr(resp_verdict, "reason", "") or "no reason given"
                yield ExecutorError(message=f"LLM response denied by policy: {reason}")
                return

        usage = _finalize_usage(usage_acc)
        if usage is not None:
            _notify_usage_from_dict(model=usage_model or model or "copilot", usage=usage)
        yield TurnComplete(response=final, usage=usage)

    async def enqueue_session_message(
        self,
        session_key: str,
        content: EnqueuedContent,
        *,
        mode: Literal["immediate", "enqueue"] = "immediate",
    ) -> bool:
        """Forward a mid-turn steering or queued message via SDK 2 ``session.send``."""
        state = self._session_states.get(session_key)
        if state is None or state.closed or state.session is None:
            return False
        send_fn: Any = getattr(state.session, "send", None)  # type: ignore[explicit-any]
        if not callable(send_fn):
            return False

        resolved_mode: Literal["immediate", "enqueue"] = mode
        attachments: list[dict[str, Any]] = []  # type: ignore[explicit-any]
        if isinstance(content, str):
            prompt_text = content
        elif isinstance(content, list):
            prompt_text = _extract_text({"role": "user", "content": content})
            attachments = _extract_attachments_from_content(content, cwd=self._cwd)
        elif isinstance(content, dict):
            raw_mode = content.get("mode")
            if raw_mode in ("immediate", "enqueue"):
                resolved_mode = raw_mode
            inner = content.get("content", content.get("text", ""))
            if isinstance(inner, list):
                prompt_text = _extract_text({"role": "user", "content": inner})
                attachments = _extract_attachments_from_content(inner, cwd=self._cwd)
            else:
                prompt_text = str(inner or "")
        else:
            prompt_text = str(content or "")

        if not prompt_text and not attachments:
            return False
        if not prompt_text and attachments:
            prompt_text = "Please inspect the attached file(s)."

        send_kwargs: dict[str, Any] = {"mode": resolved_mode}  # type: ignore[explicit-any]
        if attachments:
            send_kwargs["attachments"] = attachments
        try:
            send_result = send_fn(prompt_text, **send_kwargs)
            if inspect.isawaitable(send_result):
                await send_result
            return True
        except Exception as exc:  # noqa: BLE001 — steering failure returns False cleanly
            logger.warning("CopilotExecutor: enqueue_session_message failed: %s", exc)
            return False

    async def compact_session(
        self,
        session_key: str,
        *,
        custom_instructions: str | None = None,
        token_limit: int | None = None,
    ) -> CompactionComplete | None:
        """Trigger manual history compaction via SDK 2 ``session.rpc.history.compact``."""
        state = self._session_states.get(session_key)
        if state is None or state.closed or state.session is None:
            return None
        rpc = getattr(state.session, "rpc", None)
        history = getattr(rpc, "history", None) if rpc is not None else None
        compact_fn: Any = getattr(history, "compact", None) if history is not None else None  # type: ignore[explicit-any]
        if not callable(compact_fn):
            return None

        params = None
        if custom_instructions is not None or token_limit is not None:
            import copilot.rpc as copilot_rpc  # lazy: optional dependency

            req_cls = getattr(copilot_rpc, "SessionHistoryCompactRequest", None)
            if req_cls is not None:
                params = req_cls(
                    custom_instructions=custom_instructions,
                    token_limit=token_limit,
                )
        compact_res = compact_fn(params) if params is not None else compact_fn()
        result = await compact_res if inspect.isawaitable(compact_res) else compact_res
        if result is None or getattr(result, "success", True) is False:
            return None
        summary = (
            getattr(result, "summary_content", None)
            or getattr(result, "summary", None)
            or "[GitHub Copilot compaction: context was compacted]"
        )
        context_window = getattr(result, "context_window", None)
        post_tokens = (
            getattr(context_window, "current_tokens", None) if context_window is not None else None
        )
        if post_tokens is None:
            post_tokens = (
                getattr(result, "post_compaction_tokens", None)
                or getattr(result, "tokens_remaining", None)
                or 0
            )
        return CompactionComplete(
            summary=str(summary),
            token_count=int(post_tokens) if isinstance(post_tokens, (int, float)) else 0,
            model=state.model,
            compacted_messages=None,
        )

    async def _close_state(self, state: _CopilotSessionState) -> None:
        state.closed = True
        if state.session is not None:
            await _safe_stop(state.session)
            state.session = None
        if state.client is not None:
            await _safe_stop(state.client)
            state.client = None
        state.call_names.clear()
        state.bridged_tool_names.clear()
        state.post_tool_decisions.clear()
        state.active_subagents.clear()
        state.subagent_keys_by_agent_id.clear()
        state.active_subagents.clear()

    async def close_session(self, session_key: str) -> None:
        state = self._session_states.pop(session_key, None)
        if state is not None:
            await self._close_state(state)

    async def interrupt_session(self, session_key: str) -> bool:
        state = self._session_states.get(session_key)
        if state is None:
            return False
        # Best-effort SDK abort first, to cleanly cancel the in-flight turn on
        # the bundled CLI *before* teardown. ``session.abort()`` is the SDK's
        # blessed cancel (it keeps the session valid), so it stops the next
        # ``stop()`` from racing a live generation — which can orphan the CLI's
        # tool subprocesses or dump a post-cancel stream. Mirrors pi / claude-sdk.
        if state.session is not None:
            try:
                await asyncio.wait_for(state.session.abort(), timeout=0.5)
            except Exception as exc:  # noqa: BLE001 — abort is best-effort
                logger.debug("CopilotExecutor: interrupt abort failed: %s", exc)
        # Always drop the session so the next turn starts a fresh one — mirrors
        # the cursor / pi executors. A resumed Copilot session sends only the
        # latest user message (see ``_build_copilot_prompt``), which would bypass
        # the runner's "[System: interrupted]" marker and silently continue the
        # abandoned request; a fresh session replays full history (marker
        # included). See ``claude_sdk_executor.interrupt_session`` for the rationale.
        try:
            await self.close_session(session_key)
            return True
        except Exception as exc:  # noqa: BLE001 — close failures surface as False
            logger.debug("CopilotExecutor: close after interrupt failed: %s", exc)
            return False

    async def close(self) -> None:
        for key in list(self._session_states.keys()):
            await self.close_session(key)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _runtime_env(github_host: str | None) -> dict[str, str]:
    """Return a copy of ``os.environ`` for the CLI with the GHE host set or cleared."""
    env = os.environ.copy()
    if github_host:
        env[COPILOT_HOST_ENV_VAR] = github_host
    else:
        env.pop(COPILOT_HOST_ENV_VAR, None)
    return env


def _ambient_github_token(host: str | None = None) -> str | None:
    """Return an ambient GitHub token: env vars first, then the ``gh`` CLI login.

    The env vars come first because the Copilot CLI honors them in this same
    precedence. The ``gh`` fallback covers the common "I ran ``gh auth login``"
    case: Copilot only picks a ``gh`` login up by reading ``oauth_token`` from
    ``~/.config/gh/hosts.yml``, which is absent whenever ``gh`` stores the token
    in an OS keychain instead (the default on macOS).

    :param host: GHE hostname whose ``gh`` token to fetch; ``None`` resolves the
        configured host, so a GHE user's token comes from their own instance.
    """
    for var in GITHUB_TOKEN_ENV_VARS:
        value = os.environ.get(var)
        if value:
            return value
    from omnigent.onboarding.copilot_auth import gh_cli_github_token

    return gh_cli_github_token(host if host is not None else _configured_github_host())


def _configured_github_host() -> str | None:
    """Return the configured GHE hostname: env var first, then the config block.

    Reads the *ambient* env var captured at import, so a later change to the
    process env cannot leak into a hostless executor.
    """
    from omnigent.onboarding.copilot_auth import copilot_github_host

    return _AMBIENT_HOST or copilot_github_host()


def _coerce_args(raw: Any) -> dict[str, Any]:  # type: ignore[explicit-any]
    """Coerce a tool-call ``arguments`` payload to a dict.

    The SDK delivers arguments as a parsed dict, but tolerate a JSON string (or
    anything else) by best-effort parsing, falling back to an empty mapping.
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


class _PermissionPolicyInputError(ValueError):
    """Malformed native request that lacks a policy-relevant argument."""


def _normalize_copilot_write_path(path: str, *, cwd: str | None) -> str:
    """Return the write destination the path policies should evaluate.

    A destination that resolves beneath the session cwd is returned relative to
    it, so worktree-scoped policies see the same relative path for an absolute
    and a relative spelling. Missing parent directories are allowed: the path is
    resolved through its deepest existing ancestor. A destination that resolves
    outside the cwd (including through a symlink or ``..``) is returned as its
    resolved absolute path, leaving the decision to the configured policies and
    approvals (``worktree_guard`` denies absolute paths). Malformed or
    unresolvable input fails closed.
    """
    if not path.strip() or "\x00" in path or "\\" in path or path.startswith("~"):
        raise _PermissionPolicyInputError("Copilot write path is invalid.")

    try:
        root = Path(cwd or os.getcwd()).resolve(strict=True)
        if not root.is_dir():
            raise ValueError("working directory is not a directory")
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = root / candidate
        resolved_target = candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise _PermissionPolicyInputError("Copilot write path cannot be resolved.") from exc

    if not resolved_target.is_relative_to(root):
        return resolved_target.as_posix()
    relative_path = resolved_target.relative_to(root)
    if not relative_path.parts:
        raise _PermissionPolicyInputError("Copilot write path must name a file.")
    first_segment = relative_path.parts[0]
    if (
        len(first_segment) >= 2
        and first_segment[0].isascii()
        and first_segment[0].isalpha()
        and first_segment[1] == ":"
    ):
        raise _PermissionPolicyInputError("Copilot write path is invalid.")
    return relative_path.as_posix()


def _permission_policy_input(
    request: Any, *, cwd: str | None = None
) -> tuple[str, dict[str, Any]]:  # type: ignore[explicit-any]
    """Map a Copilot ``PermissionRequest`` to canonical policy arguments.

    The permission-request union is non-uniform: only the ``mcp`` / ``custom-tool``
    / ``hook`` variants carry ``tool_name``, while ``shell`` / ``read`` / ``write``
    / ``url`` identify themselves by their ``kind`` discriminator. Preserve the
    variant's ``to_dict()`` fields and add policy keys for native shell and writes.
    """
    kind = getattr(request, "kind", None)
    name = getattr(request, "tool_name", None) or kind or "tool"
    try:
        raw_args = request.to_dict()
    except Exception:  # noqa: BLE001 — malformed guarded requests fail closed below
        raw_args = {}
    args = raw_args if isinstance(raw_args, dict) else {}

    if kind == "shell":
        command = args.get("fullCommandText")
        if not isinstance(command, str) or not command.strip():
            raise _PermissionPolicyInputError("Copilot shell request is missing its command.")
        args["command"] = command
    elif kind == "write":
        path = args.get("fileName")
        if not isinstance(path, str) or not path.strip():
            raise _PermissionPolicyInputError("Copilot write request is missing its path.")
        normalized_file_name = _normalize_copilot_write_path(path, cwd=cwd)
        args["path"] = normalized_file_name

        if "resolvedPath" in args and args["resolvedPath"] is not None:
            resolved_path = args["resolvedPath"]
            if not isinstance(resolved_path, str) or not resolved_path.strip():
                raise _PermissionPolicyInputError(
                    "Copilot write request has invalid resolvedPath."
                )
            normalized_resolved = _normalize_copilot_write_path(resolved_path, cwd=cwd)
            if Path(normalized_resolved).is_absolute():
                raise _PermissionPolicyInputError(
                    "Copilot write resolvedPath escapes working directory."
                )
            if normalized_resolved != normalized_file_name:
                raise _PermissionPolicyInputError(
                    "Copilot write resolvedPath disagrees with fileName."
                )

        if "fileEdits" in args and args["fileEdits"] is not None:
            file_edits = args["fileEdits"]
            if not isinstance(file_edits, list):
                raise _PermissionPolicyInputError("Copilot write request has invalid fileEdits.")
            for edit in file_edits:
                if not isinstance(edit, dict):
                    raise _PermissionPolicyInputError("Copilot write fileEdit entry is invalid.")
                for side_key in ("before", "after"):
                    side = edit.get(side_key)
                    if side is None:
                        continue
                    if not isinstance(side, dict):
                        raise _PermissionPolicyInputError(
                            f"Copilot write fileEdit.{side_key} is invalid."
                        )
                    edit_path = side.get("path")
                    if not isinstance(edit_path, str) or not edit_path.strip():
                        raise _PermissionPolicyInputError(
                            f"Copilot write fileEdit.{side_key}.path is missing."
                        )
                    normalized_edit_path = _normalize_copilot_write_path(edit_path, cwd=cwd)
                    if Path(normalized_edit_path).is_absolute():
                        raise _PermissionPolicyInputError(
                            f"Copilot write fileEdit.{side_key}.path escapes working directory."
                        )

    return str(name), args


def _model_switch_applied(result: Any, requested_model: str) -> bool:  # type: ignore[explicit-any]
    """Return True only when SDK 2 ``ModelSwitchToResult`` confirms an immediate switch."""
    if result is None:
        return False
    if bool(getattr(result, "deferred", False)):
        return False
    if getattr(result, "confirmation", None) is not None:
        return False
    status = getattr(result, "status", None)
    if status is not None:
        status_val = str(getattr(status, "value", status)).lower()
        if status_val not in ("applied", "unchanged"):
            return False
    applied_model = getattr(result, "model_id", None)
    if isinstance(applied_model, str) and applied_model and applied_model != requested_model:
        return False
    if status is None and not (
        isinstance(applied_model, str) and applied_model == requested_model
    ):
        return False
    return True


def _event_agent_id(event: Any) -> str | None:  # type: ignore[explicit-any]
    """Return the subagent ``agent_id`` on a Copilot ``SessionEvent``, or ``None`` for root."""
    agent_id = getattr(event, "agent_id", None)
    if isinstance(agent_id, str) and agent_id:
        return agent_id
    try:
        payload = event.to_dict()
    except Exception:  # noqa: BLE001 — fall back to dict lookup below
        payload = event if isinstance(event, dict) else None
    if isinstance(payload, dict):
        wire_id = payload.get("agentId") or payload.get("agent_id")
        if isinstance(wire_id, str) and wire_id:
            return wire_id
    return None


def _event_data(event: Any) -> dict[str, Any]:  # type: ignore[explicit-any]
    """Return an event's ``data`` payload as a (camelCase-keyed) dict.

    Uses ``to_dict()`` (the wire form) so reads are schema-stable across the
    SDK's snake_case attributes vs. camelCase wire keys.
    """
    try:
        payload = event.to_dict()
    except Exception:  # noqa: BLE001 — fall back to attribute access below
        payload = None
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict):
            return data
    data_attr = getattr(event, "data", None)
    if isinstance(data_attr, dict):
        return data_attr
    return {}


# SDK ``ToolExecutionCompleteResult.to_dict`` wraps the payload as
# ``{"content": ..., "contents": [...], "detailedContent": ..., "uiResource": ...}``
# and ``ToolExecutionCompleteError.to_dict`` as ``{"message": ..., "code": ...}``.
_TOOL_RESULT_WRAPPER_KEYS = ("content", "contents", "detailedContent", "uiResource")


def _unwrap_tool_result(raw: Any) -> Any:  # type: ignore[explicit-any]
    """Unwrap the SDK ``ToolExecutionCompleteResult`` wrapper to its content payload.

    A ``TOOL_EXECUTION_COMPLETE`` ``result`` arrives in wire form as a wrapper
    dict (``{"content": ..., "detailedContent": ..., ...}``). Carry the bare
    content downstream (classification, tracing, the persisted ``ToolCallComplete``
    result) rather than the wrapper — matching the bare-payload convention the
    peer executors use. Only a recognized wrapper shape is unwrapped, so an
    Omnigent-convention result (e.g. ``{"blocked": True}``) passes through
    untouched for :func:`classify_tool_result`.
    """
    if isinstance(raw, dict) and any(k in raw for k in _TOOL_RESULT_WRAPPER_KEYS):
        for key in ("content", "detailedContent"):
            value = raw.get(key)
            if value is not None:
                return value
    return raw


def _unwrap_tool_error(raw: Any) -> str | None:  # type: ignore[explicit-any]
    """Extract the message from the SDK's structured tool error.

    A failed ``TOOL_EXECUTION_COMPLETE`` ``error`` arrives as
    ``{"message": ..., "code": ...}`` (``ToolExecutionCompleteError.to_dict``);
    surface the ``message`` rather than the dict's Python repr (which would leak
    ``"{'message': ..., 'code': ...}"`` into the tool error shown to the
    model / recorded on the span). A bare string passes through; anything else
    yields ``None`` so the caller can fall back to a generic message.
    """
    if isinstance(raw, dict):
        message = raw.get("message")
        if isinstance(message, str) and message:
            return message
    if isinstance(raw, str) and raw:
        return raw
    return None


def _final_message_text(event: Any) -> str:  # type: ignore[explicit-any]
    """Extract the aggregate assistant text from the final ASSISTANT_MESSAGE event."""
    if event is None:
        return ""
    content = _event_data(event).get("content")
    return content if isinstance(content, str) else ""


def _accumulate_usage(acc: dict[str, int], data: dict[str, Any]) -> None:  # type: ignore[explicit-any]
    """Sum the token counts from one ASSISTANT_USAGE event into *acc*.

    Copilot emits one usage event per underlying model call, so a turn with
    tool round-trips reports usage several times; we accumulate. The
    authoritative AI-credit cost (``copilotUsage.totalNanoAiu``, in nano-AIU) is
    summed too and converted to ``cost_usd`` in :func:`_finalize_usage`.
    """
    mapping = {
        "inputTokens": "input_tokens",
        "outputTokens": "output_tokens",
        "cacheReadTokens": "cache_read_input_tokens",
        "cacheWriteTokens": "cache_creation_input_tokens",
    }
    for wire_key, usage_key in mapping.items():
        value = data.get(wire_key)
        if isinstance(value, (int, float)):
            acc[usage_key] = acc.get(usage_key, 0) + int(value)
    copilot_usage = data.get("copilotUsage")
    if isinstance(copilot_usage, dict):
        nano_aiu = copilot_usage.get("totalNanoAiu")
        if isinstance(nano_aiu, (int, float)):
            acc["_cost_nano_aiu"] = acc.get("_cost_nano_aiu", 0) + int(nano_aiu)


def _finalize_usage(acc: dict[str, int]) -> dict[str, Any] | None:  # type: ignore[explicit-any]
    """Build the TurnComplete usage dict from accumulated counts, or ``None``."""
    if not acc:
        return None
    usage: dict[str, Any] = dict(acc)  # type: ignore[explicit-any]
    nano_aiu = usage.pop("_cost_nano_aiu", None)
    usage["total_tokens"] = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
    if nano_aiu is not None:
        # An explicit zero charge must bypass catalog pricing too.
        # 1 AIC = 1e9 nano-AIU = $0.01, so nano-AIU / 1e11 = USD.
        usage["cost_usd"] = nano_aiu / 1e11
    return usage


async def _safe_stop(obj: Any) -> None:  # type: ignore[explicit-any]
    """Best-effort async teardown of a ``copilot`` client / session.

    :class:`copilot.CopilotClient` exposes ``stop()`` (terminates the spawned
    CLI subprocess it launched); :class:`copilot.CopilotSession` exposes
    ``disconnect()``. Prefer ``stop`` then ``disconnect``; a teardown failure
    must not mask the original error or leave the closer raising.
    """
    closer = (
        getattr(obj, "stop", None)
        or getattr(obj, "disconnect", None)
        or getattr(obj, "aclose", None)
        or getattr(obj, "close", None)
    )
    if closer is None:
        return
    try:
        result = closer()
        if asyncio.iscoroutine(result):
            await result
    except Exception as exc:  # noqa: BLE001 — best-effort teardown
        logger.debug("CopilotExecutor: stop failed: %s", exc)

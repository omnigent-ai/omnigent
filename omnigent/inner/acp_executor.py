"""AcpExecutor: drive *any* agent that speaks the Agent Client Protocol (ACP).

ACP (agentclientprotocol.com) is an open, editor-agnostic protocol: a JSON-RPC
2.0 conversation over newline-delimited JSON on a subprocess's stdin/stdout. Its
whole premise is that the *client* need not know which agent it drives — Goose
(``goose acp``), Qwen Code (``qwen --acp``), Gemini CLI
(``gemini --experimental-acp``), Zed's Claude Code bridge
(``@zed-industries/claude-code-acp``) and any in-house agent all speak the same
wire.

This executor is the **generic** counterpart to the vendor-specific
:class:`~omnigent.inner.goose_executor.GooseExecutor` /
:class:`~omnigent.inner.qwen_executor.QwenExecutor`: it spawns whatever command a
user configured (:class:`AcpAgentConfig.command`) and speaks ACP against it. The
handful of things those two hardcode become config knobs here:

* ``command``            — the argv to launch (``shlex``-split; never a shell).
* ``session_id_mode``    — ``"server"`` (agent assigns the id, Goose-style) or
                           ``"client"`` (we generate it, Qwen-style).
* ``send_model_in_session_new`` / ``model`` — send a non-standard ``model`` field
                           in ``session/new`` (Qwen accepts it; most agents take
                           the model from their own config / the command's flags).

Protocol flow (identical for every ACP agent):
  1. ``initialize``     — handshake; learn ``agentCapabilities`` (image support).
  2. ``session/new``    — create/adopt a session id + ``cwd`` + ``mcpServers``.
  3. ``session/prompt`` — send a user turn; consume streaming ``session/update``
     notifications (``agent_message_chunk``, ``agent_thought_chunk``,
     ``tool_call`` / ``tool_call_update``), answer any server-initiated
     ``session/request_permission`` / ``fs/*`` requests, then read the final
     response (``stopReason`` + optional ``usage``).
  4. Re-use the same session id for later turns (the agent retains context).

The agent runs its own agent loop, tool execution, context window and compaction
internally. This executor translates the ACP event stream into Omnigent
:class:`ExecutorEvent`s and routes the agent's permission requests through
Omnigent's TOOL_CALL policy + human-consent elicitation.

Vs. the Goose executor this generalizes, it additionally: renders the agent's
tool calls as Omnigent tool cards (``tool_call`` → ``ToolCallRequest``,
``tool_call_update`` → ``ToolCallComplete``), forwards reasoning
(``agent_thought_chunk`` → ``ReasoningChunk``), and honors interrupts via the ACP
``session/cancel`` notification.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import secrets
import shlex
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeAlias

from omnigent.debug_logging import debug_event
from omnigent.inner import _proc
from omnigent.inner._acp_metadata import _META_INPUT_ITEM_ID
from omnigent.inner._acp_omnigent_mcp import OmnigentAcpMcp
from omnigent.inner.acp_extension import NO_ACP_EXTENSION, AcpExtension
from omnigent.inner.acp_subagents import SubAgentActivity, SubAgentStart, read_subagent_events
from omnigent.inner.agent_env import clean_agent_env, declared_passthrough
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import (
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    LiveSettingsRejectedError,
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
    describe_exception,
)
from omnigent.inner.os_env import OSEnvironment, create_os_environment
from omnigent.process_logging import current_process_log_path, display_log_path

from .sandbox import (
    HarnessSandboxPreparationError,
    HarnessSandboxValidationError,
    harness_sandbox_preparation,
    validate_harness_sandbox,
)

logger = logging.getLogger(__name__)

ACP_CANCEL_GRACE_SECONDS = 1.0
_ACP_TERMINATION_TIMEOUT_SECONDS = 5.0
_ACP_CLEANUP_HEADROOM_SECONDS = 1.0
ACP_REAP_TIMEOUT_SECONDS = (
    ACP_CANCEL_GRACE_SECONDS + _ACP_TERMINATION_TIMEOUT_SECONDS + _ACP_CLEANUP_HEADROOM_SECONDS
)

# ACP's JSON-RPC schema is agent-owned and extensible; consumers narrow fields
# before use.
_AcpJsonObject: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]


class _PolicyVerdict(Protocol):
    action: str


_PolicyEvaluator: TypeAlias = Callable[[str, _AcpJsonObject], Awaitable[_PolicyVerdict]]
_ElicitationHandler: TypeAlias = Callable[[str, _AcpJsonObject], Awaitable[bool]]
# Choice-aware elicitation: offers the agent's own permission options and returns
# the chosen label (``None`` = declined). Optional; falls back to the yes/no form.
_ElicitationChoiceHandler: TypeAlias = Callable[
    [str, _AcpJsonObject, Sequence[str]], Awaitable[str | None]
]
_ToolExecutor: TypeAlias = Callable[[str, _AcpJsonObject], Awaitable[_AcpJsonObject]]

# ACP error code an agent maps to a filesystem "not found" (ENOENT) when a
# delegated ``fs/read_text_file`` misses — the reference ACP client lib special-
# cases exactly this code. Any other code surfaces raw.
_ACP_RESOURCE_NOT_FOUND_CODE = -32002

# ACP protocol constants (JSON-RPC 2.0 method names).
_AGENT_METHOD_INITIALIZE = "initialize"
_AGENT_METHOD_AUTHENTICATE = "authenticate"
_AGENT_METHOD_SESSION_NEW = "session/new"
_AGENT_METHOD_SESSION_PROMPT = "session/prompt"
# Browser/device-login method ids that cannot complete on a headless sandbox.
_ACP_INTERACTIVE_AUTH_METHODS = frozenset({"grok.com"})
# ACP error code an agent returns when a request requires ``authenticate``
# first (Grok Build's ``session/new`` uses it for "Authentication required").
_ACP_AUTH_REQUIRED_CODE = -32000

# Notification sent *from* the agent to the client (streaming progress).
_CLIENT_NOTIFICATION_SESSION_UPDATE = "session/update"
# Notification sent *from* the client to the agent to abort the current turn.
_CLIENT_NOTIFICATION_SESSION_CANCEL = "session/cancel"

# Server-initiated request methods (agent → client).
_AGENT_REQUEST_REQUEST_PERMISSION = "session/request_permission"

# session/update.update.sessionUpdate discriminator values we map.
_UPDATE_AGENT_MESSAGE_CHUNK = "agent_message_chunk"
_UPDATE_AGENT_THOUGHT_CHUNK = "agent_thought_chunk"
_UPDATE_TOOL_CALL = "tool_call"
_UPDATE_TOOL_CALL_UPDATE = "tool_call_update"
_UPDATE_USAGE = "usage_update"
_UPDATE_CONFIG_OPTION = "config_option_update"

# ACP ``session/set_config_option`` — the standard warm-switch method. The
# option id for the model, and the param name the agent expects (``configId``,
# not ``optionId``).
_AGENT_METHOD_SET_CONFIG_OPTION = "session/set_config_option"
_CONFIG_OPTION_MODEL = "model"

# ACP ``session/set_model`` — the model-selection API an agent advertises by
# returning a ``models`` object from ``session/new`` (``availableModels`` plus
# ``currentModelId``) instead of exposing a ``model`` config option. Cline speaks
# this shape and never sends ``config_option_update``, so an agent selected this
# way is unreachable through ``session/set_config_option`` alone.
_AGENT_METHOD_SET_MODEL = "session/set_model"

_EFFORT_OPTION_CATEGORIES = ("thought_level", "reasoning_effort", "reasoning", "thinking")
_EFFORT_OPTION_IDS = frozenset(
    {"thought_level", "reasoning_effort", "reasoning", "thinking_level", "thinking", "effort"}
)
_EFFORT_CANONICAL_ALIASES: dict[str, str] = {
    "none": "none",
    "off": "none",
    "disabled": "none",
    "min": "minimal",
    "minimal": "minimal",
    "low": "low",
    "med": "medium",
    "medium": "medium",
    "normal": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "x-high": "xhigh",
    "x_high": "xhigh",
    "extra_high": "xhigh",
    "extra-high": "xhigh",
    "very_high": "xhigh",
    "very-high": "xhigh",
    "max": "max",
    "maximum": "max",
    "ultra": "ultra",
}


def _canonicalize_acp_effort(raw_value: str | None) -> str | None:
    """Normalize an ACP thought/reasoning level value to Omnigent's canonical vocabulary."""
    if not isinstance(raw_value, str):
        return None
    normalized = raw_value.strip().lower().replace(" ", "_")
    if not normalized:
        return None
    return _EFFORT_CANONICAL_ALIASES.get(normalized)


def _flatten_config_option_choices(options_raw: object) -> list[_AcpJsonObject]:
    """Flatten ACP configOption ``options`` whether ungrouped or grouped."""
    if not isinstance(options_raw, list):
        return []
    flattened: list[_AcpJsonObject] = []
    for entry in options_raw:
        if not isinstance(entry, dict):
            continue
        nested = entry.get("options")
        if isinstance(nested, list) and "value" not in entry:
            for item in nested:
                if isinstance(item, dict) and isinstance(item.get("value"), str):
                    flattened.append(item)
        elif isinstance(entry.get("value"), str):
            flattened.append(entry)
    return flattened


def _effort_option_priority(opt: _AcpJsonObject) -> int | None:
    """Return match priority (lower is stronger) if *opt* represents reasoning/thought effort."""
    category = opt.get("category")
    opt_id = opt.get("id")
    cat_norm = category.strip().lower() if isinstance(category, str) else ""
    id_norm = opt_id.strip().lower() if isinstance(opt_id, str) else ""
    if cat_norm == "thought_level":
        return 0
    if cat_norm in ("reasoning_effort", "reasoning", "thinking"):
        return 1
    if id_norm in _EFFORT_OPTION_IDS:
        return 2
    return None


# ACP tool-call lifecycle statuses (the terminal ones close a tool card).
_TOOL_STATUS_COMPLETED = "completed"
_TOOL_STATUS_FAILED = "failed"

# Idle (time-without-progress) timeout for a prompt turn, in seconds.
# Some ACP agents stay silent while an external interaction is pending, so
# this is configurable. Parsing is import-time and fail-loud: a malformed,
# non-positive, or non-finite value aborts the ACP child at startup.
_PROMPT_TIMEOUT_ENV = "HARNESS_ACP_PROMPT_TIMEOUT_S"
_PROMPT_TIMEOUT_ERR = f"{_PROMPT_TIMEOUT_ENV} must be a positive finite number of seconds"
try:
    _PROMPT_TIMEOUT_SECONDS = float(os.environ.get(_PROMPT_TIMEOUT_ENV, "300"))
except ValueError as exc:
    raise ValueError(_PROMPT_TIMEOUT_ERR) from exc
if not math.isfinite(_PROMPT_TIMEOUT_SECONDS) or _PROMPT_TIMEOUT_SECONDS <= 0:
    raise ValueError(_PROMPT_TIMEOUT_ERR)

# Idle timeout for the initial ACP handshake (initialize / session setup).
_INIT_TIMEOUT_SECONDS = 30.0

# Agent stderr kept for diagnostics: how many trailing lines to retain, how many
# to quote in a turn error, and the per-line cap (a chatty CLI can emit one
# enormous line, and the error goes in a UI toast).
_STDERR_RING_LINES = 20
_STDERR_QUOTED_LINES = 5
_STDERR_LINE_LIMIT = 500
_STDERR_QUOTED_LIMIT = 1000

# ACP protocol version this executor targets (matches Goose 1.38 / Qwen).
_PROTOCOL_VERSION = 1


@dataclass(frozen=True)
class AcpAgentConfig:
    """Identity of the ACP agent this executor drives.

    :param command: The command to launch, e.g. ``"gemini --experimental-acp"``.
        Split with :func:`shlex.split` into an argv and exec'd directly (never
        via a shell), so quoting works but ``$VAR`` / pipes / redirects do not.
    :param name: Human label for logs / elicitation cards (e.g. ``"Gemini CLI"``).
    :param model: Optional model id, applied to the live session when a turn
        carries no per-turn pick — via ``session/set_model`` for agents that
        advertise a model catalog in ``session/new``, else via the ``model``
        session config option. With :attr:`send_model_in_session_new` it is
        also sent in ``session/new`` itself. Unset means the agent keeps the
        model from its own config or from flags in ``command``.
    :param session_id_mode: ``"server"`` — the agent assigns the session id and
        we adopt it (Goose); ``"client"`` — we generate the id and send it
        (Qwen). Defaults to ``"server"``, the ACP-idiomatic shape.
    :param send_model_in_session_new: Send a non-standard ``model`` field in
        ``session/new``. Off by default because a strict agent may reject unknown
        params; enable per-agent for Qwen-shaped agents that honor it.
    :param omnigent_mcp: Expose Omnigent's builtin tools to the agent via
        ``session/new.mcpServers`` (the shared ``serve-mcp`` relay). On by
        default; the global ``OMNIGENT_ACP_MCP=0`` kill switch also disables it.
    :param env_passthrough: Environment variable *names* this agent may read at
        spawn, e.g. ``("XAI_API_KEY",)``. The spawn env is deny-by-default and
        this executor drives an arbitrary agent, so it cannot infer the family
        the agent authenticates with — an agent that reads a variable must name
        it here, in ``os_env.sandbox.env_passthrough``, or in the host owner's
        ``OMNIGENT_RUNNER_ENV_PASSTHROUGH``. Names only; values come from the
        host environment.
    :param permission_mode: Omnigent permission stance, e.g. ``"auto"``
        (default) or ``"bypassPermissions"``. Only the latter changes anything:
        it skips the human approval card for a request no policy had an opinion
        on, matching claude-sdk's ``can_use_tool`` gate. Policy still runs in
        every mode, so a DENY still blocks and an explicit ASK still prompts.
    :param inject_system_prompt: Fold the Omnigent system prompt into the first
        ACP turn (ACP has no dedicated system-prompt field). On by default. Set
        to ``False`` for agents like Pi forks (``omp``) that fully own their own
        system prompt: those agents prepend Omnigent's text to the user message,
        which can confuse their internal Claude model into emitting XML tool-call
        fragments (``</function></tool_call>``) when there is no MCP relay
        backing the described tools. Disabling injection leaves the first turn as
        plain user content and lets the agent's own system prompt take effect
        unmodified. When ``omnigent_mcp`` is ``False`` and the agent manages its
        own context, setting this to ``False`` is strongly recommended.
    :param available_models: Curated model ids from the agent's explicitly bound
        provider (``HARNESS_ACP_MODEL_LIST``). Empty (the default) means nothing was
        curated: every model the agent accepts is allowed. When set, warm
        ``session/set_config_option`` switches to ids outside the list are
        withheld — the ACP counterpart of pi-native's ``enabledModels`` scoping
        (the vendor CLI owns its own picker, so the gate sits at the switch).
    :param env_unset: Environment variable *names* stripped from the spawn env
        handed to the vendor CLI (``HARNESS_ACP_ENV_UNSET``). Operator-declared:
        some CLIs activate built-in providers on the mere presence of a
        credential variable (any value), e.g. dummy tokens other harnesses
        project — scrubbing them keeps the CLI's own picker from bypassing the
        curated set. Applied on top of the deny-by-default allowlist, so a name
        can be both passed through and later removed deliberately. Empty (the
        default) means no scrubbing.
    :param default_model: Model to restore when a per-turn override is cleared.
        ``None`` preserves the launch-model fallback; an empty string uses the
        model originally reported by the ACP session.
    """

    command: str
    name: str = "ACP agent"
    model: str | None = None
    session_id_mode: str = "server"
    send_model_in_session_new: bool = False
    omnigent_mcp: bool = True
    env_passthrough: tuple[str, ...] = ()
    permission_mode: str = "auto"
    inject_system_prompt: bool = True
    available_models: tuple[str, ...] = ()
    env_unset: tuple[str, ...] = ()
    default_model: str | None = None


class _AcpModelSwitchError(LiveSettingsRejectedError, RuntimeError):
    """A rejected model selection, before the ACP prompt is sent."""


class _AcpRequestError(Exception):
    """A handler failure to return as a JSON-RPC error on a server request.

    Carries the JSON-RPC ``code`` / ``message`` so the dispatch in
    :meth:`AcpExecutor._respond_to_agent_request` can build the error reply
    without each handler assembling the wire envelope itself.
    """

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _looks_like_missing_file(message: str) -> bool:
    """Heuristic: does an os_env error message indicate a missing path?

    The os_env helper returns failures as ``{"error": "<str>"}`` rather than
    typed exceptions, so the message text is the only signal that a read missed
    because the file is absent. Used to map onto the ENOENT code so the model
    sees "file not found".
    """
    lowered = message.lower()
    return (
        "no such file" in lowered
        or "errno 2" in lowered
        or "not found" in lowered
        or "does not exist" in lowered
    )


def _inline_text_file_data(file_data: object) -> str:
    """Decode a text ``input_file`` ``file_data`` data URI into inline text.

    ``input_file`` blocks may carry a ``data:<mime>;base64,<payload>`` URI. Text
    files are decoded so the model sees their content; binary files (PDF, images)
    can't be inlined and return ``""``. A bare, non-data-URI string is treated as
    already-inline text.
    """
    if not isinstance(file_data, str) or not file_data:
        return ""
    if not file_data.startswith("data:"):
        return file_data
    try:
        import base64

        meta, b64 = file_data.split(",", 1)
        mime = meta.split(";")[0].replace("data:", "")
        if not mime.startswith("text/"):
            return ""
        return base64.b64decode(b64).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 — best-effort; never break a turn on a bad URI
        return ""


def _parse_image_data_uri(data_uri: object) -> tuple[str, str] | None:
    """Split an ``image/*`` ``data:`` URI into ``(mime_type, base64_payload)``.

    Returns ``None`` for anything that isn't an inline ``image/*`` data URI
    (external URLs are never fetched — SSRF).
    """
    if not isinstance(data_uri, str) or not data_uri.startswith("data:"):
        return None
    try:
        meta, payload = data_uri.split(",", 1)
    except ValueError:
        return None
    mime = meta.split(";")[0].replace("data:", "")
    if not mime.startswith("image/") or not payload:
        return None
    return mime, payload


def _is_auth_required_error(error: object) -> bool:
    """True when a JSON-RPC error object says authentication is required.

    Matches the ACP auth-required error code and, as a fallback for agents
    that use a generic code, an "authentication required" message.
    """
    if not isinstance(error, dict):
        return False
    if error.get("code") == _ACP_AUTH_REQUIRED_CODE:
        return True
    message = error.get("message")
    return isinstance(message, str) and "authentication required" in message.lower()


def _unattended_auth_method_id(initialize_result: _AcpJsonObject) -> str | None:
    """Pick a non-browser ACP auth method, or ``None`` if none is advertised.

    Prefers ``_meta.defaultAuthMethodId`` (Grok sets this to ``cached_token``
    when ``auth.json`` loaded) and otherwise the first method that is not a
    known interactive login id. Entries without a string ``id`` are skipped.
    """
    methods = initialize_result.get("authMethods")
    if not isinstance(methods, list) or not methods:
        return None
    ids = [
        method.get("id")
        for method in methods
        if isinstance(method, dict) and isinstance(method.get("id"), str)
    ]
    meta = initialize_result.get("_meta")
    default = meta.get("defaultAuthMethodId") if isinstance(meta, dict) else None
    if (
        isinstance(default, str)
        and default in ids
        and default not in _ACP_INTERACTIVE_AUTH_METHODS
    ):
        return default
    for method_id in ids:
        if method_id not in _ACP_INTERACTIVE_AUTH_METHODS:
            return method_id
    return None


def _resolve_cwd(cwd: str | None, *, session_id: str | None = None) -> str:
    """Resolve and validate the working directory for the ACP agent subprocess.

    Called from :meth:`AcpExecutor.__init__` (where *cwd* may be ``None``) and
    from :meth:`AcpExecutor._start_process` (where *cwd* is always a string, to
    re-validate before every spawn and respawn). Raises a clear
    :class:`RuntimeError` so the failure goes through the normal startup-error
    path and surfaces with the harness-log suffix.

    On Linux, reads ``/proc/self/cwd`` to recover a deleted inherited path
    (shown as ``<path> (deleted)``).

    :param cwd: Caller-supplied directory, or ``None`` to inherit from the process.
    :param session_id: Session id for the structured WARNING, when available.
    :returns: The resolved working directory path.
    :raises RuntimeError: When the directory is missing or the process cwd was deleted.
    """
    if cwd is not None:
        if not os.path.isdir(cwd):
            logger.warning(
                "acp executor cwd does not exist: %s",
                cwd,
                extra=debug_event(
                    "acp_executor_cwd_missing",
                    session_id=session_id,
                    cwd=cwd,
                    reason="not_a_directory",
                ),
            )
            raise RuntimeError(f"ACP executor working directory does not exist: {cwd!r}")
        return cwd

    try:
        return os.getcwd()
    except FileNotFoundError:
        deleted_path: str | None = None
        with contextlib.suppress(OSError):
            deleted_path = os.readlink("/proc/self/cwd").removesuffix(" (deleted)")
        path_detail = f" ({deleted_path})" if deleted_path else ""
        logger.warning(
            "acp executor inherited working directory was deleted%s",
            path_detail,
            extra=debug_event(
                "acp_executor_cwd_missing",
                session_id=session_id,
                cwd=deleted_path,
                reason="inherited_cwd_deleted",
            ),
        )
        raise RuntimeError(
            f"Runner working directory was deleted{path_detail}; "
            "restart the runner in a valid directory or pass an explicit cwd"
        ) from None


def _resolve_policy_cwd(
    cwd: str | None, os_env: OSEnvSpec | None, *, session_id: str | None = None
) -> str:
    """Give confined sessions fixed guidance when their working directory is unavailable."""
    sandbox_requested = os_env is not None and (
        os_env.sandbox is None or os_env.sandbox.type != "none"
    )
    with harness_sandbox_preparation() if sandbox_requested else contextlib.nullcontext():
        try:
            return _resolve_cwd(cwd, session_id=session_id)
        except RuntimeError as exc:
            if not sandbox_requested:
                raise
            raise HarnessSandboxValidationError(str(exc), reason="cwd_unavailable") from exc


class AcpExecutor(Executor):
    """Executor that drives any ACP agent over JSON-RPC 2.0 on stdio."""

    def __init__(
        self,
        config: AcpAgentConfig,
        cwd: str | None = None,
        os_env: OSEnvSpec | None = None,
        *,
        extension: AcpExtension = NO_ACP_EXTENSION,
    ) -> None:
        """Initialize the generic ACP executor.

        :param config: The agent to drive (command + protocol knobs).
        :param cwd: Working directory for the agent subprocess. ``None`` inherits
            the caller's cwd.
        :param os_env: Environment / sandbox spec. When its ``sandbox`` is not
            ``"none"``, the whole agent process tree is wrapped in the platform
            sandbox (bwrap/seatbelt) at spawn — see :meth:`_sandbox_launch_path`.
        :param extension: Vendor behavior for the agent being driven, injected by
            that vendor's harness wrap (e.g.
            a vendor wrap). The default is protocol-only,
            so the generic ``acp`` harness reads no vendor field.
        """
        self._config = config
        self._extension = extension
        self._cwd = _resolve_policy_cwd(cwd, os_env)
        self._os_env = os_env
        # Advertise ``clientCapabilities.fs`` so the agent delegates file
        # reads/writes back to us (executed through the Omnigent OSEnvironment,
        # which enforces the spec's sandbox read/write roots). Enabled only when
        # an os_env is configured and it isn't a ``fork`` env — a forked env
        # operates on a *copied* tree whose path diverges from the agent's cwd.
        self._fs_delegation: bool = os_env is not None and not bool(getattr(os_env, "fork", False))
        self._os_environment: OSEnvironment | None = None

        # Session config options the agent advertises (``mode``, ``model``, …)
        # and the live model value, both learned from ``config_option_update``.
        self._config_option_ids: set[str] = set()
        self._active_model: str | None = None
        self._model_config_option_id: str | None = None
        self._initial_model: str | None = None
        self._session_models: list[_AcpJsonObject] = []
        self._config_models: list[_AcpJsonObject] = []
        self._initial_effort: str | None = None
        self._model_effort_defaults: dict[str, str] = {}
        self._effort_overridden: bool = False
        # Last effort Omnigent asked for; differs from the active one when clamped.
        self._requested_effort: str | None = None
        self._active_effort: str | None = None
        self._active_effort_wire: str | None = None
        self._effort_config_option_id: str | None = None
        self._effort_options: list[dict[str, str]] = []
        self._effort_canonical_to_wire: dict[str, str] = {}
        self._effort_wire_to_canonical: dict[str, str] = {}
        self._catalog_probed: bool = False
        self._prompt_in_flight: bool = False
        self._control_lock = asyncio.Lock()
        # Latches off once an agent proves it can't warm-switch, so we don't
        # retry a failing request on every turn.
        self._model_switch_supported: bool = True

        # Parsed argv; the first token is the binary we resolve / sandbox.
        self._argv: list[str] = shlex.split(config.command)
        if not self._argv:
            raise ValueError("AcpAgentConfig.command is empty")

        self._proc: asyncio.subprocess.Process | None = None
        self._queue: asyncio.Queue[_AcpJsonObject] = asyncio.Queue()
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        # Last few agent stderr lines, attached to a startup failure. An agent
        # that dies or stalls during the handshake usually explains why on
        # stderr ("no API key", "unknown flag"), and that text is the whole
        # diagnosis; without it the turn error names only the stalled RPC.
        self._recent_stderr: deque[str] = deque(maxlen=_STDERR_RING_LINES)
        # Serializes stdin writes: run_turn (prompt / request replies) and the
        # adapter's interrupt_session() write from different tasks.
        self._write_lock = asyncio.Lock()

        self._rpc_id: int = 0
        self._pending: dict[int, asyncio.Future[_AcpJsonObject]] = {}
        self._active_prompt_request_id: int | None = None
        self._cancel_grace_deadline: float | None = None

        self._session_id: str | None = None
        self._initialized: bool = False
        self._image_supported: bool = False
        # One-way latch per subprocess: set after a successful ACP
        # ``authenticate``; reset on restart so a fresh process re-auths.
        self._authenticated: bool = False
        # ``initialize.result`` snapshot advertising auth (``authMethods`` +
        # ``_meta.defaultAuthMethodId``); consumed only when ``session/new``
        # actually reports that authentication is required.
        self._auth_advertisement: _AcpJsonObject = {}
        self._system_prompt_sent: bool = False
        # Model ids the agent listed in ``session/new.models.availableModels``.
        # Non-empty means the agent selects models through ``session/set_model``
        # rather than a ``model`` session config option.
        self._session_model_ids: set[str] = set()

        # ACP toolCallId → tool name / rawInput from the originating tool_call, so
        # a later tool_call_update can close the right tool card, and a permission
        # request that names only the id can still say what is about to run.
        self._tool_names: dict[str, str] = {}
        self._tool_inputs: dict[str, _AcpJsonObject] = {}

        # Context-window size (tokens) reported via ``usage_update``; surfaced by
        # :meth:`max_context_tokens` so the UI context meter fills.
        self._context_window: int | None = None

        # Bridges the ExecutorAdapter installs (by attribute) so the agent's
        # mid-turn ``session/request_permission`` routes through Omnigent's
        # TOOL_CALL policy + human-consent elicitation. ``None`` → no bridge
        # wired (standalone / unit tests) → permission falls back to allow.
        self._policy_evaluator: _PolicyEvaluator | None = None
        self._elicitation_handler: _ElicitationHandler | None = None
        self._elicitation_choice_handler: _ElicitationChoiceHandler | None = None
        # Adapter-injected tool-execution bridge (the same ``_tool_executor``
        # attribute the SDK harnesses use); backs the Omnigent MCP relay.
        self._tool_executor: _ToolExecutor | None = None

        # Omnigent-tool MCP bridge — exposes builtin tools to the agent via
        # session/new.mcpServers (lazily started at first session; torn down in
        # :meth:`close`). ``_omnigent_tools`` is captured each turn for the relay.
        self._mcp = OmnigentAcpMcp(label=config.name)
        self._omnigent_tools: list[ToolSpec] = []
        # Tool names the agent can use to reach the Omnigent MCP bridge, snapshotted
        # from what session/new advertised. Empty means nothing is a bridge call.
        self._bridge_tool_aliases: frozenset[str] = frozenset()

    # ------------------------------------------------------------------
    # Low-level ACP transport
    # ------------------------------------------------------------------

    async def _start_process(self) -> None:
        """Start the configured ACP agent as an asyncio subprocess.

        The StreamReader limit is raised to 16 MiB so a large ``session/new``
        response or tool-output line can't hit the default 64 KiB per-line cap.
        """
        # Re-validate cwd before every spawn and respawn: the workspace may have
        # been deleted after __init__, and this error flows through
        # _startup_error_message so the UI also shows the harness-log path.
        _resolve_policy_cwd(self._cwd, self._os_env, session_id=self._session_id)
        # Relative paths also require an available inherited process directory.
        if not os.path.isabs(self._cwd):
            _resolve_policy_cwd(None, self._os_env, session_id=self._session_id)
        # Reset handshake state: this may be a restart after the previous
        # subprocess died. ``_initialized`` is a one-way latch.
        self._initialized = False
        self._image_supported = False
        self._authenticated = False
        self._auth_advertisement = {}
        env = self._build_spawn_env()
        launch_path, argv = self._sandbox_launch(tuple(env.keys()))
        _STREAM_LIMIT = 16 * 1024 * 1024
        self._proc = await asyncio.create_subprocess_exec(
            launch_path,
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=self._cwd,
            limit=_STREAM_LIMIT,
            # Own session/group: the sandbox launcher forks the real agent,
            # and without a group boundary teardown reaches only the wrapper.
            **_proc.spawn_kwargs(),
        )
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())

    def _sandbox_launch(self, spawn_env_names: tuple[str, ...]) -> tuple[str, list[str]]:
        """Return ``(launch_path, argv)`` — sandbox launcher or the bare binary.

        When ``os_env.sandbox`` requests confinement, wraps the agent binary in
        the platform sandbox so its whole process tree runs confined to the
        spec's read/write roots. Requested sandbox failures prevent startup.

        ponytail: a sandboxed *generic* agent gets only its binary dir (read),
        the cwd, and private scratch space (write) — we can't know an arbitrary agent's config
        dir. An agent that must write its own config under a sandbox needs
        ``sandbox: none`` (the default) for now; per-agent write roots is a
        documented follow-up.
        """
        binary = self._argv[0]
        rest = self._argv[1:]
        os_env = self._os_env
        if os_env is None:
            return binary, rest
        with harness_sandbox_preparation():
            cwd = Path(self._cwd or os.getcwd()).resolve(strict=False)
            validate_harness_sandbox(os_env, "ACP", cwd=cwd)
            sandbox_spec = os_env.sandbox or OSEnvSandboxSpec()
            if sandbox_spec.type == "none":
                return binary, rest
            from .sandbox import (
                create_exec_launcher,
                resolve_sandbox,
                with_additional_read_roots,
                with_spawn_env_allowlist,
            )

            sandbox = resolve_sandbox(os_env, cwd)
            if not sandbox.active:
                raise OSError("ACP requires an active sandbox for the requested policy")
            resolved_bin = Path(binary)
            if resolved_bin.parent != Path(".") and resolved_bin.exists():
                sandbox = with_additional_read_roots(sandbox, [resolved_bin.resolve().parent])
            sandbox = with_spawn_env_allowlist(sandbox, spawn_env_names)
            return create_exec_launcher(binary, sandbox, cwd=str(cwd)), rest

    def _startup_error_message(self, exc: BaseException) -> str:
        """Describe a handshake failure, quoting the agent's own stderr.

        Builds on :func:`describe_exception` (which keeps a bare
        ``TimeoutError`` from rendering blank), then appends what the agent
        printed — that text ("no API key", "unknown flag") is usually the actual
        diagnosis — and the log file so the full traceback is findable.
        """
        detail = describe_exception(exc)
        if self._recent_stderr:
            tail = " | ".join(list(self._recent_stderr)[-_STDERR_QUOTED_LINES:])
            # Cap here too, not just per line in the reader: this string ends up
            # in a UI toast, and the ring can hold several long lines.
            if len(tail) > _STDERR_QUOTED_LIMIT:
                tail = tail[:_STDERR_QUOTED_LIMIT] + "...[truncated]"
            detail = f"{detail}; {self._config.name} stderr: {tail}"
        log_path = current_process_log_path()
        if log_path is not None:
            detail = f"{detail} (harness log: {display_log_path(log_path)})"
        return detail

    async def _read_stderr(self) -> None:
        """Continuously drain the agent's stderr, logging each line at debug.

        Prevents a chatty CLI from filling the OS pipe buffer (~64 KiB) and
        stalling the turn. Also retains the trailing lines so a startup failure
        can quote what the agent said before it gave up.
        """
        assert self._proc and self._proc.stderr
        try:
            while True:
                raw_line = await self._proc.stderr.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    if len(line) > _STDERR_LINE_LIMIT:
                        line = line[:_STDERR_LINE_LIMIT] + "...[truncated]"
                    self._recent_stderr.append(line)
                    logger.debug("acp[%s] stderr: %s", self._config.name, line)
        except asyncio.CancelledError:
            # Expected: close() cancels this reader task on teardown.
            pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("acp[%s] stderr reader stopped: %s", self._config.name, exc)

    async def _read_stdout(self) -> None:
        """Continuously read NDJSON lines from the agent's stdout.

        Responses (``id`` + no ``method``) resolve the matching ``_pending``
        future; notifications and server-initiated requests go on ``_queue`` for
        ``run_turn`` to consume.
        """
        assert self._proc and self._proc.stdout
        try:
            while True:
                raw_line = await self._proc.stdout.readline()
                if not raw_line:
                    # EOF — the subprocess exited. Wake in-flight futures so
                    # run_turn fails fast instead of blocking until idle timeout.
                    for fut in self._pending.values():
                        if not fut.done():
                            fut.set_exception(EOFError("ACP subprocess closed stdout"))
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg: _AcpJsonObject = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug(
                        "acp[%s]: non-JSON stdout line: %r", self._config.name, line[:200]
                    )
                    continue

                msg_id = msg.get("id")
                # Match a response by "id + no method": the agent's own requests
                # (session/request_permission) also carry an id, so the method
                # check prevents a colliding request from mis-resolving our future.
                if msg_id is not None and "method" not in msg and msg_id in self._pending:
                    fut = self._pending.pop(msg_id)
                    if msg_id == self._active_prompt_request_id:
                        # run_turn may already be cancelled when the response arrives.
                        error = msg.get("error")
                        if isinstance(error, dict):
                            logger.debug(
                                "acp[%s] session/prompt %s error code=%s message=%s",
                                self._config.name,
                                msg_id,
                                error.get("code"),
                                error.get("message"),
                            )
                        else:
                            result = msg.get("result", {})
                            reason = result.get("stopReason") if isinstance(result, dict) else None
                            logger.debug(
                                "acp[%s] session/prompt %s stopReason=%s",
                                self._config.name,
                                msg_id,
                                reason,
                            )
                    if not fut.done():
                        fut.set_result(msg)
                else:
                    await self._queue.put(msg)
        except (asyncio.CancelledError, EOFError):
            # Expected during shutdown / after the subprocess closes stdout.
            pass
        except Exception as exc:
            logger.exception("acp[%s] stdout reader error: %s", self._config.name, exc)
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(exc)
            await self._queue.put({"type": "error", "message": describe_exception(exc)})

    async def _send(self, msg: _AcpJsonObject) -> None:
        """Write one newline-terminated JSON message to the agent's stdin."""
        assert self._proc and self._proc.stdin
        encoded = (json.dumps(msg) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(encoded)
            await self._proc.stdin.drain()

    async def _rpc(
        self,
        method: str,
        params: _AcpJsonObject,
        timeout: float = _INIT_TIMEOUT_SECONDS,
    ) -> _AcpJsonObject:
        """Send a JSON-RPC 2.0 request and await its response."""
        self._rpc_id += 1
        req_id = self._rpc_id
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[_AcpJsonObject] = loop.create_future()
        self._pending[req_id] = fut

        await self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            # asyncio.TimeoutError carries no message, so a caller reporting it
            # by str() would surface a blank failure. Name the stalled call.
            raise TimeoutError(
                f"ACP agent {self._config.name!r} did not answer {method} "
                f"within {timeout:g}s (command: {self._config.command!r})"
            ) from exc

    # ------------------------------------------------------------------
    # ACP handshake
    # ------------------------------------------------------------------

    def _build_spawn_env(self) -> dict[str, str]:
        """The env handed to the generic ACP subprocess.

        Deny-by-default: base + names declared by the agent's own config, the
        spec's ``os_env.sandbox.env_passthrough``, and the host owner's
        ``OMNIGENT_RUNNER_ENV_PASSTHROUGH``. No prefix family is
        added because the executor cannot know which vendor an arbitrary ACP
        agent belongs to; an agent that authenticates from a variable names it
        instead, which keeps every *other* provider's secret out.

        Kept as a named builder so the spawn-env canary can drive the real thing
        rather than a hand-copied prefix list. The canary constructs a bare
        executor carrying only what the builder reads, so the agent config is
        read defensively rather than assumed present.
        """
        config = getattr(self, "_config", None)
        return clean_agent_env(
            allow_prefixes=(),
            extra_allowed=(
                *getattr(config, "env_passthrough", ()),
                *declared_passthrough(self._os_env),
            ),
            deny_exact=getattr(config, "env_unset", ()),
        )

    def _warn_initialize_failed(self, reason: str) -> None:
        """Point a failed handshake at the env allowlist.

        A missing credential can look like a protocol fault when the agent
        dies during ``initialize``. Point to the explicit forwarding routes.
        """
        logger.warning(
            "acp initialize failed for %r: %s. If this agent authenticates from an "
            "environment variable, declare it in the agent's env_passthrough, "
            "os_env.sandbox.env_passthrough, "
            "or the host owner's OMNIGENT_RUNNER_ENV_PASSTHROUGH.",
            self._config.command,
            reason,
        )

    async def _ensure_initialized(self) -> None:
        """Perform the ``initialize`` handshake if not already done."""
        if self._initialized:
            return
        try:
            resp = await self._rpc(
                _AGENT_METHOD_INITIALIZE,
                {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "clientInfo": {"name": "omnigent", "version": "1.0"},
                    "clientCapabilities": {
                        "fs": {
                            "readTextFile": self._fs_delegation,
                            "writeTextFile": self._fs_delegation,
                        },
                        "terminal": False,
                    },
                },
                timeout=_INIT_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            # Covers the child dying or timing out before it answers.
            self._warn_initialize_failed(str(exc))
            raise
        if "error" in resp:
            message = resp["error"].get("message", resp["error"])
            self._warn_initialize_failed(str(message))
            raise RuntimeError(f"ACP initialize failed: {message}")
        result = resp.get("result") or {}
        prompt_caps = (
            result.get("agentCapabilities", {}).get("promptCapabilities", {})
            if isinstance(result, dict)
            else {}
        )
        self._image_supported = bool(prompt_caps.get("image"))
        # Stash the advertised auth methods but do NOT authenticate here:
        # sending an unsolicited ``authenticate`` would change the handshake
        # for every agent that advertises methods informationally (or is
        # already authenticated via env/disk). ``_ensure_session`` reacts
        # only when ``session/new`` actually demands authentication.
        self._auth_advertisement = result if isinstance(result, dict) else {}
        self._initialized = True

    async def _authenticate(self, method_id: str) -> None:
        """Send ACP ``authenticate`` with *method_id* and latch success.

        Called reactively from :meth:`_ensure_session` after ``session/new``
        reports that authentication is required — never proactively, so agents
        whose ``session/new`` already succeeds keep their handshake untouched.
        """
        auth_resp = await self._rpc(
            _AGENT_METHOD_AUTHENTICATE,
            {"methodId": method_id},
            timeout=_INIT_TIMEOUT_SECONDS,
        )
        if "error" in auth_resp:
            error = auth_resp["error"]
            message = error.get("message", error) if isinstance(error, dict) else error
            raise RuntimeError(f"ACP authenticate failed: {message}")
        self._authenticated = True

    async def _authenticate_and_retry_session_new(
        self, resp: _AcpJsonObject, params: _AcpJsonObject
    ) -> _AcpJsonObject:
        """Authenticate with an advertised headless method and retry once.

        Grok Build (``grok agent stdio``) rejects ``session/new`` with
        ``Authentication required`` until the client sends ``authenticate``;
        its ``_meta.defaultAuthMethodId`` (``cached_token`` when
        ``~/.grok/auth.json`` holds a token) completes headlessly. If the
        agent advertises only interactive/browser methods — or a malformed
        list with no usable id — raise a clear diagnosis instead of attempting
        a login that cannot succeed on a headless host. With no advertised
        methods at all, return the original error untouched.
        """
        method_id = _unattended_auth_method_id(self._auth_advertisement)
        if method_id is None:
            if self._auth_advertisement.get("authMethods"):
                error = resp["error"]
                message = error.get("message", error) if isinstance(error, dict) else error
                raise RuntimeError(
                    "ACP session/new requires authentication, but the agent "
                    "advertises no headless auth method (browser-only or "
                    f"malformed authMethods): {message}"
                )
            return resp
        await self._authenticate(method_id)
        return await self._rpc(_AGENT_METHOD_SESSION_NEW, params, timeout=_INIT_TIMEOUT_SECONDS)

    async def _ensure_session(self) -> str:
        """Create (or reuse) an ACP session, returning the session id.

        In ``server`` mode we send only ``cwd`` + ``mcpServers`` and adopt the id
        the agent returns. In ``client`` mode we generate the id and send it.
        ``mcpServers`` carries Omnigent's builtin tools (via the shared serve-mcp
        relay) unless disabled — see :class:`OmnigentAcpMcp`.
        """
        if self._session_id is not None:
            return self._session_id

        params: _AcpJsonObject = {
            "cwd": self._cwd,
            # ACP requires this field even with no per-session MCP servers; the
            # helper returns [] when Omnigent MCP is disabled.
            "mcpServers": self._session_mcp_servers(),
        }
        client_id: str | None = None
        if self._config.session_id_mode == "client":
            client_id = secrets.token_urlsafe(16)
            params["sessionId"] = client_id
        if self._config.send_model_in_session_new and self._config.model:
            params["model"] = self._config.model

        resp = await self._rpc(_AGENT_METHOD_SESSION_NEW, params, timeout=_INIT_TIMEOUT_SECONDS)
        if "error" in resp and not self._authenticated and _is_auth_required_error(resp["error"]):
            resp = await self._authenticate_and_retry_session_new(resp, params)
        if "error" in resp:
            raise RuntimeError(
                f"ACP session/new failed: {resp['error'].get('message', resp['error'])}"
            )
        result = resp.get("result", {})
        server_session_id = result.get("sessionId") if isinstance(result, dict) else None
        session_id = server_session_id or client_id
        if not session_id:
            raise RuntimeError(
                "ACP session/new response missing sessionId: " + json.dumps(resp)[:200]
            )
        self._session_id = session_id
        # Capture the agent's advertised models and config options from session/new,
        # applying configOptions second so ACP's newer configOptions shape takes
        # precedence over the deprecated models field when both are present.
        if isinstance(result, dict):
            try:
                self._note_session_models(result.get("models"))
                self._note_config_options(result.get("configOptions"))
            except Exception:
                # The catalog only feeds the pickers; the session itself is usable.
                logger.warning(
                    "acp[%s] ignoring unreadable model catalog", self._config.name, exc_info=True
                )
        # Drain notifications queued ahead of/alongside session/new (e.g., an
        # agent emitting config_option_update right before its session/new reply)
        # before snapshotting the session's initial model and effort defaults.
        await self._drain_stale_queue()
        self._initial_model = self._active_model
        self._initial_effort = self._active_effort
        self._catalog_probed = True
        return self._session_id

    def _note_session_models(self, models: object) -> None:
        """Record the model catalog an agent returns from ``session/new``.

        Agents advertise model selection one of two ways: a ``model`` session
        config option (see :meth:`_note_config_options`), or a ``models`` object
        here carrying ``availableModels`` and ``currentModelId``. Agents using the
        latter never emit ``config_option_update``, so without this their model
        stays on the agent's own default and a ``/model`` pick is silently
        dropped — which also leaves the agent billing whatever it defaulted to.

        :param models: The ``models`` value from ``session/new``'s result.
        """
        if not isinstance(models, dict):
            return
        available = models.get("availableModels")
        if isinstance(available, list):
            parsed: list[_AcpJsonObject] = []
            seen: set[str] = set()
            for entry in available:
                if not isinstance(entry, dict):
                    continue
                model_id = entry.get("modelId")
                if not isinstance(model_id, str) or not model_id:
                    continue
                self._session_model_ids.add(model_id)
                if model_id in seen:
                    continue
                seen.add(model_id)
                item: _AcpJsonObject = {"id": model_id, "model": model_id}
                name = entry.get("name")
                if isinstance(name, str) and name.strip():
                    item["displayName"] = name.strip()
                desc = entry.get("description")
                if isinstance(desc, str) and desc.strip():
                    item["description"] = desc.strip()
                raw_efforts = entry.get("supportedReasoningEfforts") or entry.get(
                    "reasoningEfforts"
                )
                if isinstance(raw_efforts, list):
                    efforts_list: list[dict[str, str]] = []
                    seen_efforts: set[str] = set()
                    for eff in raw_efforts:
                        raw_val = (
                            eff.get("reasoningEffort") or eff.get("value") or eff.get("id")
                            if isinstance(eff, dict)
                            else eff
                        )
                        canon = _canonicalize_acp_effort(
                            raw_val if isinstance(raw_val, str) else None
                        )
                        if canon and canon not in seen_efforts:
                            seen_efforts.add(canon)
                            eff_row: dict[str, str] = {"reasoningEffort": canon}
                            if isinstance(eff, dict):
                                eff_desc = eff.get("description") or eff.get("name")
                                if isinstance(eff_desc, str) and eff_desc.strip():
                                    eff_row["description"] = eff_desc.strip()
                            efforts_list.append(eff_row)
                    if efforts_list:
                        item["supportedReasoningEfforts"] = efforts_list
                default_eff = entry.get("defaultReasoningEffort")
                if isinstance(default_eff, str) and (
                    default := _canonicalize_acp_effort(default_eff)
                ):
                    item["defaultReasoningEffort"] = default
                parsed.append(item)
            if parsed:
                self._session_models = parsed
        current = models.get("currentModelId")
        if isinstance(current, str) and current:
            self._active_model = current

    def _session_mcp_servers(self) -> list[_AcpJsonObject]:
        """Build ``session/new.mcpServers`` and snapshot the bridge aliases.

        Relay creation and tool-call classification happen here together so they
        cannot drift apart. No entries means no aliases, so with Omnigent MCP
        disabled every call classifies as agent-native.
        """
        mcp_servers: list[_AcpJsonObject] = []
        if self._config.omnigent_mcp:
            mcp_servers = self._mcp.session_new_servers(
                tools=self._omnigent_tools,
                tool_executor=getattr(self, "_tool_executor", None),
                loop=asyncio.get_event_loop(),
                enabled=True,
            )
        servers = {str(s.get("name", "")) for s in mcp_servers if isinstance(s, dict)}
        servers.discard("")
        tools = {
            name
            for name in (spec.get("name") for spec in (self._omnigent_tools or []))
            if isinstance(name, str) and name
        }
        # Agents name a bridged tool one of several ways; accept every shape we have
        # seen, plus the bare name for agents that report it unprefixed.
        aliases = set(tools) if servers else set()
        for server in servers:
            for tool in tools:
                aliases.update(
                    (f"mcp_{server}_{tool}", f"mcp__{server}__{tool}", f"{server}__{tool}")
                )
        self._bridge_tool_aliases = frozenset(aliases)
        return mcp_servers

    # ------------------------------------------------------------------
    # Server-initiated requests (agent → client)
    # ------------------------------------------------------------------

    async def _respond_to_agent_request(self, request: _AcpJsonObject) -> None:
        """Answer a server-initiated ACP request from the agent.

        - ``session/request_permission`` — decide via Omnigent's TOOL_CALL policy
          + human-consent elicitation (:meth:`_decide_permission`), then select
          the matching allow/reject option. NOT a blind approve.
        - ``fs/read_text_file`` / ``fs/write_text_file`` — when fs delegation is
          advertised, execute through the Omnigent OSEnvironment so the spec's
          sandbox read/write roots are enforced. Off → never arrive.
        - anything else — reply with JSON-RPC ``method not found`` so the agent
          fails loudly rather than acting on empty data.
        """
        req_id = request.get("id")
        method = request.get("method", "")
        params = request.get("params", {}) or {}
        logger.debug("acp[%s] agent request: method=%s id=%s", self._config.name, method, req_id)

        result: _AcpJsonObject | None = None
        error: _AcpJsonObject | None = None
        try:
            if method == _AGENT_REQUEST_REQUEST_PERMISSION:
                allow, option_id = await self._decide_permission(params)
                result = self._permission_outcome(params, allow=allow, option_id=option_id)
            elif method == "fs/read_text_file" and self._fs_delegation:
                result = await self._handle_fs_read(params)
            elif method == "fs/write_text_file" and self._fs_delegation:
                result = await self._handle_fs_write(params)
            else:
                error = {
                    "code": -32601,
                    "message": f"omnigent: unsupported ACP request method {method!r}",
                }
        except _AcpRequestError as exc:
            error = {"code": exc.code, "message": exc.message}
        except Exception as exc:  # noqa: BLE001
            logger.debug("acp[%s] agent request %s failed: %s", self._config.name, method, exc)
            error = {"code": -32603, "message": f"{method} failed: {exc}"}

        reply: _AcpJsonObject = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            reply["error"] = error
        else:
            reply["result"] = result
        await self._send(reply)

    # ------------------------------------------------------------------
    # Filesystem delegation (agent → client, when fs capability advertised)
    # ------------------------------------------------------------------

    async def _ensure_os_environment(self) -> OSEnvironment:
        """Lazily create the OSEnvironment backing fs delegation."""
        if self._os_environment is None:
            env = create_os_environment(self._os_env)
            if env is None:
                raise _AcpRequestError(-32603, "omnigent: no os_env for fs delegation")
            self._os_environment = env
        return self._os_environment

    async def _handle_fs_read(self, params: _AcpJsonObject) -> _AcpJsonObject:
        """Serve an ACP ``fs/read_text_file`` by reading through the OSEnvironment.

        ACP params ``{path, line?, limit?}`` (1-based start line, max line count;
        both optional → whole file) map onto :meth:`OSEnvironment.read`.
        """
        path = params.get("path")
        if not isinstance(path, str) or not path:
            raise _AcpRequestError(-32602, "fs/read_text_file requires a string 'path'")
        line = params.get("line")
        limit = params.get("limit")
        offset = line if isinstance(line, int) and line >= 1 else 1
        read_limit = limit if isinstance(limit, int) and limit >= 1 else None

        env = await self._ensure_os_environment()
        result = await env.read(path, offset=offset, limit=read_limit)
        if "error" in result:
            message = str(result["error"])
            code = _ACP_RESOURCE_NOT_FOUND_CODE if _looks_like_missing_file(message) else -32603
            raise _AcpRequestError(code, message)
        if result.get("encoding") != "utf-8":
            raise _AcpRequestError(-32603, f"{path}: not a UTF-8 text file")
        return {"content": result.get("content", "")}

    async def _handle_fs_write(self, params: _AcpJsonObject) -> _AcpJsonObject:
        """Serve an ACP ``fs/write_text_file`` by writing through the OSEnvironment.

        ACP params ``{path, content}``; the write goes through the helper so the
        spec's sandbox write roots are enforced at the Python layer.
        """
        path = params.get("path")
        content = params.get("content")
        if not isinstance(path, str) or not path:
            raise _AcpRequestError(-32602, "fs/write_text_file requires a string 'path'")
        if not isinstance(content, str):
            raise _AcpRequestError(-32602, "fs/write_text_file requires string 'content'")

        env = await self._ensure_os_environment()
        result = await env.write(path, content)
        if "error" in result:
            raise _AcpRequestError(-32603, str(result["error"]))
        return {}

    # ------------------------------------------------------------------
    # Permission (session/request_permission) → policy + elicitation
    # ------------------------------------------------------------------

    def _extract_tool_call(self, params: _AcpJsonObject) -> tuple[str, _AcpJsonObject]:
        """Pull ``(tool_name, tool_input)`` from a ``session/request_permission``.

        ACP's ``toolCall`` carries a human ``title`` (e.g. ``"shell"``), a
        ``kind`` (e.g. ``"execute"``), and a ``rawInput`` dict; prefer the title,
        else the kind. An agent may instead send the request bare, carrying only
        ``toolCallId``, so fall back to what the originating ``tool_call`` update
        reported for that id — it always arrives first. Without that fallback a
        bare request degrades to ``"tool"`` with no arguments, so the approval
        card cannot say what is about to run and no TOOL_CALL policy rule can
        match it (rules gate on the tool name, then read its arguments).

        (Vendor-specific ``_meta`` tool names — e.g. Goose's
        ``_meta.goose.toolCall.toolName`` — are not read here; ``title`` is the
        portable name and ``toolCallId`` the portable correlation.)
        """
        tool_call = params.get("toolCall") or {}
        call_id = tool_call.get("toolCallId")
        call_id = call_id if isinstance(call_id, str) else None
        name = (
            tool_call.get("title")
            or tool_call.get("kind")
            or (self._tool_names.get(call_id) if call_id else None)
            or "tool"
        )
        args = tool_call.get("rawInput")
        if not isinstance(args, dict):
            cached = self._tool_inputs.get(call_id) if call_id else None
            args = cached if isinstance(cached, dict) else {}
        return str(name), args

    @property
    def _bypass_permissions(self) -> bool:
        """Whether the user opted out of approval cards for this agent.

        Mirrors :class:`~omnigent.inner.claude_sdk_executor.ClaudeSDKExecutor`'s
        ``can_use_tool`` stance: ``"bypassPermissions"`` and nothing else, so the ``"auto"``
        default keeps prompting. (Cursor also treats ``"auto"`` as no-prompt;
        ACP agents ask only about actions they consider permission-worthy, so
        silencing the default would drop meaningful prompts.)
        """
        return self._config.permission_mode == "bypassPermissions"

    @staticmethod
    def _permission_options(params: _AcpJsonObject) -> list[_AcpJsonObject]:
        """The agent's offered options, each an ``{optionId, name, kind}`` dict."""
        return [o for o in (params.get("options") or []) if isinstance(o, dict)]

    def _scoped_options(self, params: _AcpJsonObject) -> list[tuple[str, _AcpJsonObject]] | None:
        """Label the agent's options for a choice card, or ``None`` if unusable.

        Unusable means: fewer than two options, a blank or duplicated label (the
        reply names the label, so duplicates are ambiguous), or no ``reject_*``
        option — a choice card replaces the Approve/Reject buttons, so without one
        the user would have no way to say no.
        """
        labeled = [(str(o.get("name") or "").strip(), o) for o in self._permission_options(params)]
        if len(labeled) < 2 or any(not name for name, _ in labeled):
            return None
        labels = [name for name, _ in labeled]
        if len(set(labels)) != len(labels):
            return None
        if not any("reject" in str(o.get("kind", "")) for _, o in labeled):
            return None
        return labeled

    async def _ask_user(
        self, tool_name: str, tool_input: _AcpJsonObject, params: _AcpJsonObject
    ) -> tuple[bool, str | None]:
        """Route a permission request to the user; return ``(allowed, option_id)``.

        Prefers the choice bridge, which puts the agent's *own* options on the
        card: picking "allow this command for the session" is one click the agent
        then honors itself, so the same command class stops re-prompting. Falls
        back to the yes/no bridge, whose grant stays once-scoped.
        """
        choice_handler = self._elicitation_choice_handler
        labeled = self._scoped_options(params) if choice_handler is not None else None
        if choice_handler is not None and labeled is not None:
            chosen = await choice_handler(tool_name, tool_input, [name for name, _ in labeled])
            if chosen is None:
                return False, None
            picked = next((o for name, o in labeled if name == chosen), None)
            if picked is None:
                logger.warning(
                    "acp permission choice %r was not offered; denying tool=%s", chosen, tool_name
                )
                return False, None
            option_id = picked.get("optionId")
            allowed = "allow" in str(picked.get("kind", ""))
            logger.info(
                "acp permission %s by user (scope=%s): tool=%s",
                "allowed" if allowed else "denied",
                option_id,
                tool_name,
            )
            return allowed, (option_id if isinstance(option_id, str) else None)

        handler = self._elicitation_handler
        if handler is None:
            return False, None
        return bool(await handler(tool_name, tool_input)), None

    async def _decide_permission(self, params: _AcpJsonObject) -> tuple[bool, str | None]:
        """Decide a permission request — policy then elicitation.

        1. **TOOL_CALL policy** (:attr:`_policy_evaluator`): a hard
           ``POLICY_ACTION_DENY`` denies; ``POLICY_ACTION_ASK`` defers to
           elicitation (and **fails closed** when no handler is wired);
           ``ALLOW`` / unspecified falls through.
        2. **Human-consent elicitation**: the agent's own options via
           :attr:`_elicitation_choice_handler`, else a yes/no card via
           :attr:`_elicitation_handler`. Skipped under
           ``permission_mode="bypassPermissions"`` — but only for a request no
           policy had an opinion on, so a DENY still blocks and a policy that
           says ASK still prompts.

        When neither bridge is wired (standalone / unit tests), falls back to
        allow so direct use of the executor isn't blocked. In normal runner
        operation the adapter installs both, so destructive actions are gated.

        :returns: ``(allowed, option_id)`` — *option_id* is the scope the user
            picked from the agent's options, or ``None`` to let
            :meth:`_permission_outcome` choose the narrowest grant.
        """
        tool_name, tool_input = self._extract_tool_call(params)
        policy_eval = getattr(self, "_policy_evaluator", None)
        # Either bridge can carry the question to the user.
        can_ask = (
            self._elicitation_handler is not None or self._elicitation_choice_handler is not None
        )

        if policy_eval is not None:
            action: str | None
            try:
                verdict = await policy_eval(
                    "PHASE_TOOL_CALL", {"name": tool_name, "arguments": tool_input}
                )
                action = getattr(verdict, "action", None)
            except Exception as exc:  # noqa: BLE001 — fail open to elicitation
                logger.warning("acp TOOL_CALL policy eval failed for %s: %s", tool_name, exc)
                action = None
            if action == "POLICY_ACTION_DENY":
                logger.info("acp permission denied by policy: tool=%s", tool_name)
                return False, None
            if action == "POLICY_ACTION_ASK":
                if not can_ask:
                    logger.warning(
                        "acp TOOL_CALL policy ASK with no elicitation handler; denying tool=%s",
                        tool_name,
                    )
                    return False, None
                return await self._ask_user(tool_name, tool_input, params)
            # ALLOW / UNSPECIFIED / unknown → fall through to elicitation.

        if can_ask and not self._bypass_permissions:
            return await self._ask_user(tool_name, tool_input, params)
        if can_ask:
            # bypassPermissions: no policy had an opinion and the user asked not
            # to be prompted. Logged at info so the audit trail still names what
            # ran unreviewed. Answered per-request (never the agent's own bypass
            # option) so every later call stays visible to policy.
            logger.info("acp permission allowed (bypassPermissions): tool=%s", tool_name)
            return True, None

        logger.debug("acp permission allowed (no policy/elicitation wired): tool=%s", tool_name)
        return True, None

    @staticmethod
    def _permission_outcome(
        params: _AcpJsonObject, *, allow: bool, option_id: str | None = None
    ) -> _AcpJsonObject:
        """Map a decision to an ACP permission ``outcome``.

        *option_id* is a scope the user picked from the agent's own options; it is
        echoed only after confirming the agent offered it, so we never send an id
        it doesn't know. Without one: on allow prefer a once-scoped grant
        (``allow_once``) over ``allow_always``, so a blanket "always allow" is
        only ever sent because the user chose it; on deny pick a ``reject_*``
        option, or ``cancelled`` when none is offered. The agent's options carry
        both ``optionId`` and ``kind`` (e.g. ``allow_once``).
        """
        options = AcpExecutor._permission_options(params)
        if option_id is not None and any(o.get("optionId") == option_id for o in options):
            return {"outcome": {"outcome": "selected", "optionId": option_id}}

        def _pick(*kinds: str) -> _AcpJsonObject | None:
            for kind in kinds:
                for opt in options:
                    if opt.get("kind") == kind:
                        return opt
            return None

        if allow:
            chosen = _pick("allow_once", "allow_always") or next(
                (o for o in options if "allow" in str(o.get("kind", ""))), None
            )
        else:
            chosen = _pick("reject_once", "reject_always") or next(
                (o for o in options if "reject" in str(o.get("kind", ""))), None
            )
        if chosen is None:
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": chosen.get("optionId")}}

    # ------------------------------------------------------------------
    # Prompt building
    # ------------------------------------------------------------------

    @staticmethod
    def _image_blocks_from_content(content: object) -> list[_AcpJsonObject]:
        """Build ACP ``image`` prompt blocks from a message's ``input_image`` blocks."""
        out: list[_AcpJsonObject] = []
        if not isinstance(content, list):
            return out
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "input_image":
                continue
            parsed = _parse_image_data_uri(block.get("image_url") or block.get("file_data"))
            if parsed:
                mime, data = parsed
                out.append({"type": "image", "mimeType": mime, "data": data})
        return out

    @staticmethod
    def _text_from_blocks(
        blocks: list[object],
        *,
        emit_image_marker: bool = False,
    ) -> str:
        """Extract prompt text from a Responses-API content-block list.

        ACP's ``session/prompt`` text part is plain text, so each block is folded:
        ``input_text``/``output_text``/``text`` verbatim; ``input_file`` inlined
        (fenced) when the runner resolved it to a text data URI, else a marker;
        ``input_image`` as a marker only when *emit_image_marker* is set.
        """
        parts: list[str] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in ("input_text", "output_text", "text"):
                text = block.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
            elif btype == "input_file":
                name = block.get("filename") or block.get("file_id") or "file"
                inlined = _inline_text_file_data(block.get("file_data"))
                if inlined:
                    parts.append(
                        f"--- attached file: {name} ---\n{inlined}\n--- end of {name} ---"
                    )
                else:
                    parts.append(f"[attached file: {name}]")
            elif btype == "input_image" and emit_image_marker:
                name = block.get("filename") or block.get("file_id")
                parts.append(f"[attached image: {name}]" if name else "[attached image]")
        return "\n".join(parts)

    @classmethod
    def _history_prefix(cls, prior: Sequence[object]) -> str:
        """Serialize prior conversation turns into a text prefix.

        On a *fresh* ACP session (the first turn of a newly spawned/respawned
        process, or after a session reset) the agent holds none of the earlier
        conversation. Since :meth:`run_turn` normally sends only the latest user
        turn, we'd lose everything before the switch. Replaying the transcript as
        a labeled ``role: content`` block restores that context.
        """
        lines = ["Conversation so far:"]
        for msg in prior:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role", "user")).replace("_", " ")
            raw = msg.get("content")
            if raw is None:
                content = ""
            elif isinstance(raw, str):
                content = raw
            elif isinstance(raw, list):
                content = cls._text_from_blocks(raw, emit_image_marker=True)
            else:
                content = json.dumps(raw, ensure_ascii=True)
            lines.append(f"{role}: {content}")
        lines.append("")
        lines.append(
            "Respond to the latest user message, using the conversation above as context."
        )
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Executor interface
    # ------------------------------------------------------------------

    def handles_tools_internally(self) -> bool:
        """True — the ACP agent runs its own tool loop.

        The Session must NOT re-execute the ``ToolCallRequest`` /
        ``ToolCallComplete`` events we emit from ``tool_call`` updates; they are
        informational (they render tool cards showing what the agent did).
        """
        return True

    def supports_streaming(self) -> bool:
        return True

    def preserves_empty_initiating_message(self) -> bool:
        """Keep the initiating item identity even when its ACP prompt is empty."""
        return True

    def max_context_tokens(self) -> int | None:
        """Return the agent's reported context-window size, if observed yet."""
        return self._context_window

    @staticmethod
    def _usage_from_result(result: _AcpJsonObject) -> dict[str, Any] | None:
        """Map an agent's final ``result.usage`` to Omnigent's usage keys.

        ACP does not standardize usage, but agents that report it (Goose, Devin,
        jcode) use ``{totalTokens, inputTokens, outputTokens}`` plus optional
        ``cachedReadTokens`` / ``cachedWriteTokens``; Omnigent's ``TurnComplete.usage``
        uses ``{input_tokens, output_tokens, total_tokens, cache_read_input_tokens,
        cache_creation_input_tokens}``. Absent → ``None`` (usage simply isn't shown for
        agents that don't report).

        ``cachedReadTokens`` is kept as its own key rather than folded into
        ``input_tokens``: cache reads are real consumption but billed at a
        fraction of the rate, so collapsing them would overstate cost — in one
        measured turn 10,944 of 15,637 input tokens were cache reads.
        ``cache_read_input_tokens`` is the key the rest of the stack already
        speaks, so it renders without any UI change.
        """
        usage = result.get("usage")
        if not isinstance(usage, dict):
            return None
        out: dict[str, Any] = {}
        for acp_key, omni_key in (
            ("inputTokens", "input_tokens"),
            ("outputTokens", "output_tokens"),
            ("totalTokens", "total_tokens"),
            ("cachedReadTokens", "cache_read_input_tokens"),
            ("cachedWriteTokens", "cache_creation_input_tokens"),
        ):
            value = usage.get(acp_key)
            if isinstance(value, int) and not isinstance(value, bool):
                out[omni_key] = value
        return out or None

    def _usage_with_active_model(self, result: _AcpJsonObject) -> dict[str, Any] | None:
        """Usage from the result, tagged with the active model for cost attribution.

        ACP ``result.usage`` carries token counts but no model id, so the server
        cannot attribute a turn's tokens to a model — leaving its per-model usage
        view (``usage_by_model``) empty and the counts unrendered in the UI. Stamp
        the agent's active model (its ``model`` config option, captured at
        ``session/new``) so the tokens are attributed, mirroring how codex stamps
        ``usage["model"]``. The stamp is skipped when the model is unknown or the
        agent already reported one on the result.

        :param result: The ACP ``session/prompt`` result object.
        :returns: The usage dict (with ``model`` when known), or ``None``.
        """
        usage = self._usage_from_result(result)
        if usage is not None and self._active_model and "model" not in usage:
            usage["model"] = self._active_model
        return usage

    def _is_bridge_tool_call(self, name: str, update: _AcpJsonObject) -> bool:
        """True when this tool call reaches Omnigent through the MCP bridge.

        Candidates are the reported name plus the machine names some agents carry
        beside a humanized title. An unrecognized shape reads as agent-native,
        which may duplicate a card but cannot corrupt dispatch correlation.
        """
        if not self._bridge_tool_aliases:
            return False
        raw = update.get("rawInput")
        raw_tool = str(raw.get("tool", "")) if isinstance(raw, dict) else ""
        # Goose reports the machine name under ``_meta.goose.toolCall.toolName``;
        # older builds used the flatter ``_meta.goose.toolName``. Read both.
        meta = update.get("_meta")
        goose = meta.get("goose") if isinstance(meta, dict) else None
        meta_tool = ""
        if isinstance(goose, dict):
            inner = goose.get("toolCall")
            meta_tool = str(
                (inner.get("toolName", "") if isinstance(inner, dict) else "")
                or goose.get("toolName", "")
            )
        candidates = {c for c in (name, raw_tool, meta_tool) if c}
        return not self._bridge_tool_aliases.isdisjoint(candidates)

    def _reset_session_state(self) -> None:
        """Forget state that is only valid for the current ACP session."""
        self._session_id = None
        self._initial_model = None
        self._initial_effort = None
        self._model_effort_defaults.clear()
        self._effort_overridden = False
        self._requested_effort = None
        self._active_effort = None
        self._active_effort_wire = None
        self._effort_config_option_id = None
        self._effort_options = []
        self._effort_canonical_to_wire = {}
        self._effort_wire_to_canonical = {}
        self._session_models = []
        self._config_models = []
        self._session_model_ids.clear()
        self._config_option_ids.clear()
        self._model_config_option_id = None
        self._catalog_probed = False
        self._system_prompt_sent = False
        self._tool_names.clear()
        self._tool_inputs.clear()
        self._bridge_tool_aliases = frozenset()

    def _handle_session_update(self, update: _AcpJsonObject) -> list[ExecutorEvent]:
        """Translate one ``session/update`` payload into ExecutorEvents.

        Returns the events to yield (usually 0 or 1). Side effects: records the
        context window from ``usage_update`` and tracks tool-call names so a
        later ``tool_call_update`` can close the right card.
        """
        update_type = update.get("sessionUpdate", "")
        events: list[ExecutorEvent] = []

        # Sub-agent frames ride a per-agent dialect (Devin: cognition.ai/* on the
        # ``_meta``); a source claims them. When one does, the frame belongs to a
        # *child* session, not the parent stream — so emit the child-directed
        # events and stop. The tool-card branches below would otherwise render the
        # sub-agent's own work in the parent, and a lifecycle ``tool_call_update``
        # (whose id was never an originating ``tool_call``) would close a spurious
        # "tool" card there. Empty for a generic ACP agent (no sources), so this
        # is a no-op for every non-Devin harness.
        sub_events = read_subagent_events(update, self._extension.subagent_sources)
        if sub_events:
            for sub in sub_events:
                if isinstance(sub, SubAgentStart):
                    events.append(
                        SubAgentStarted(child_key=sub.child_key, title=sub.title, task=sub.task)
                    )
                elif isinstance(sub, SubAgentActivity):
                    events.append(
                        SubAgentToolCall(
                            child_key=sub.child_key,
                            call_id=sub.call_id,
                            name=sub.name,
                            args=dict(sub.args),
                        )
                    )
                else:  # SubAgentEnd
                    events.append(
                        SubAgentCompleted(child_key=sub.child_key, ok=sub.ok, summary=sub.summary)
                    )
            return events

        if update_type == _UPDATE_AGENT_MESSAGE_CHUNK:
            content = update.get("content", {})
            text = content.get("text", "") if isinstance(content, dict) else ""
            if text:
                events.append(TextChunk(text=text))
        elif update_type == _UPDATE_AGENT_THOUGHT_CHUNK:
            content = update.get("content", {})
            text = content.get("text", "") if isinstance(content, dict) else ""
            if text:
                events.append(ReasoningChunk(delta=text, event_type="reasoning_text"))
        elif update_type == _UPDATE_TOOL_CALL:
            call_id = update.get("toolCallId")
            name = update.get("title") or update.get("kind") or "tool"
            raw_input = update.get("rawInput")
            args = raw_input if isinstance(raw_input, dict) else {}
            if isinstance(call_id, str) and call_id:
                self._tool_names[call_id] = str(name)
                self._tool_inputs[call_id] = args
                metadata: _AcpJsonObject = {"call_id": call_id}
                # An agent-native tool ran inside the agent's own loop and never
                # round-trips Omnigent dispatch. Leaving its id in the correlation
                # queue would mis-pair the next bridge completion.
                if not self._is_bridge_tool_call(str(name), update):
                    metadata["internally_executed"] = True
                events.append(ToolCallRequest(name=str(name), args=args, metadata=metadata))
        elif update_type == _UPDATE_TOOL_CALL_UPDATE:
            call_id = update.get("toolCallId")
            status = update.get("status")
            if isinstance(call_id, str) and status in (
                _TOOL_STATUS_COMPLETED,
                _TOOL_STATUS_FAILED,
            ):
                name = self._tool_names.pop(call_id, "tool")
                self._tool_inputs.pop(call_id, None)
                events.append(
                    ToolCallComplete(
                        name=name,
                        status=(
                            ToolCallStatus.SUCCESS
                            if status == _TOOL_STATUS_COMPLETED
                            else ToolCallStatus.ERROR
                        ),
                        result=update.get("content") or update.get("rawOutput"),
                        metadata={"call_id": call_id},
                    )
                )
        elif update_type == _UPDATE_USAGE:
            size = update.get("size")
            if isinstance(size, int) and size > 0:
                self._context_window = size

        elif update_type == _UPDATE_CONFIG_OPTION:
            self._note_config_options(update.get("configOptions"))

        return events

    def _note_config_options(self, options: object) -> str | None:
        """Record session config options and return any echoed model ``currentValue``."""
        try:
            echoed_model, _ = self._apply_config_options(options)
        except Exception:
            # An unreadable update must not fail the turn that delivered it.
            logger.warning(
                "acp[%s] ignoring unreadable config options", self._config.name, exc_info=True
            )
            return None
        return echoed_model

    def _apply_config_options(self, options: object) -> tuple[str | None, bool]:
        """Record advertised choices; return ``(echoed_model, echoed_effort)``."""
        if not isinstance(options, list):
            return (None, False)
        model_option: _AcpJsonObject | None = None
        effort_option: _AcpJsonObject | None = None
        effort_priority: int | None = None
        for opt in options:
            if not isinstance(opt, dict):
                continue
            opt_id = opt.get("id")
            if not isinstance(opt_id, str):
                continue
            self._config_option_ids.add(opt_id)
            # An option literally named ``model`` wins; otherwise the first one
            # in the model category, so several matches resolve deterministically.
            if opt_id == _CONFIG_OPTION_MODEL or (
                model_option is None and opt.get("category") == _CONFIG_OPTION_MODEL
            ):
                model_option = opt
            prio = _effort_option_priority(opt)
            if prio is not None and (effort_priority is None or prio < effort_priority):
                effort_option = opt
                effort_priority = prio

        reported_model = model_option.get("currentValue") if model_option else None
        if (
            isinstance(reported_model, str)
            and reported_model
            and reported_model != self._active_model
        ):
            self._record_model_switch(reported_model)
        if effort_option is None:
            self._clear_effort_options()
        echoed_effort = False
        if effort_option is not None:
            effort_opt_id = effort_option["id"]
            self._effort_config_option_id = effort_opt_id
            choices = _flatten_config_option_choices(effort_option.get("options"))
            parsed_efforts: list[dict[str, str]] = []
            c2w: dict[str, str] = {}
            w2c: dict[str, str] = {}
            # Check if an explicit "none" value exists so "off"/"disabled" don't
            # overwrite a literal "none" wire spelling.
            raw_values = {
                c["value"].strip().lower()
                for c in choices
                if isinstance(c.get("value"), str) and c["value"].strip()
            }
            for choice in choices:
                wire_val = choice["value"].strip()
                if not wire_val:
                    continue
                canon = _canonicalize_acp_effort(wire_val)
                if canon is None:
                    continue
                w2c[wire_val] = canon
                if wire_val.lower() in ("off", "disabled") and "none" in raw_values:
                    continue
                if canon not in c2w:
                    c2w[canon] = wire_val
                    row: dict[str, str] = {"reasoningEffort": canon}
                    desc = choice.get("description") or choice.get("name")
                    if isinstance(desc, str) and desc.strip():
                        row["description"] = desc.strip()
                    parsed_efforts.append(row)
            if isinstance(effort_option.get("options"), list):
                self._effort_options = parsed_efforts
                self._effort_canonical_to_wire = c2w
                self._effort_wire_to_canonical = w2c
                if self._initial_effort not in c2w:
                    self._initial_effort = None
            current_eff = effort_option.get("currentValue")
            if isinstance(current_eff, str) and current_eff.strip():
                echoed_effort = True
                wire_curr = current_eff.strip()
                self._active_effort_wire = wire_curr
                self._active_effort = self._effort_wire_to_canonical.get(
                    wire_curr,
                    _canonicalize_acp_effort(wire_curr),
                )
                # Delayed initial config_option_update can establish the agent's
                # true default effort as long as no override has run yet.
                if self._initial_effort is None and not self._effort_overridden:
                    self._initial_effort = self._active_effort

        if model_option is None:
            return (None, echoed_effort)
        self._model_config_option_id = model_option["id"]
        model_choices = _flatten_config_option_choices(model_option.get("options"))
        if model_choices:
            parsed_models: list[_AcpJsonObject] = []
            seen_models: set[str] = set()
            for choice in model_choices:
                val = choice["value"].strip()
                if not val or val in seen_models:
                    continue
                seen_models.add(val)
                item: _AcpJsonObject = {"id": val, "model": val}
                name = choice.get("name")
                if isinstance(name, str) and name.strip():
                    item["displayName"] = name.strip()
                desc = choice.get("description")
                if isinstance(desc, str) and desc.strip():
                    item["description"] = desc.strip()
                parsed_models.append(item)
            if parsed_models:
                self._config_models = parsed_models

        current = model_option.get("currentValue")
        if not isinstance(current, str) or not current:
            return (None, echoed_effort)
        self._active_model = current
        return (current, echoed_effort)

    async def _apply_model_override(
        self, session_id: str, model: str | None, *, explicit: bool = False
    ) -> None:
        """Warm-switch the agent's model via ACP ``session/set_config_option``.

        Standard ACP (not a vendor extension), so this works for any agent that
        exposes a ``model`` session config option. The transcript is preserved —
        the session is not recreated — so a ``/model`` pick mid-conversation keeps
        the history the agent has already built up.

        Curated sessions fail the turn if the requested model cannot be selected.
        Uncurated sessions retain the fallback to the current model and disable
        unsupported switching for this process.

        :param session_id: The live ACP session to reconfigure.
        :param model: Requested model id, or ``None`` to restore the configured default.
        """
        # A launch override must not replace the default restored by later turns.
        default_model = self._config.default_model
        if default_model is None:
            default_model = self._config.model or self._initial_model
        elif not default_model:
            default_model = self._initial_model
        model = model or default_model
        if not model:
            return
        available = getattr(self._config, "available_models", ())
        if available and model not in available:
            raise _AcpModelSwitchError(
                f"Model {model!r} is not in this ACP agent's configured model list."
            )
        if model == self._active_model:
            return
        if not self._model_switch_supported:
            if available or explicit:
                raise _AcpModelSwitchError(f"ACP agent cannot switch to model {model!r}.")
            return
        # An agent that returned a model catalog from ``session/new`` selects
        # models with ``session/set_model``. Take the catalog route first when we
        # have one; the config-option path below serves agents without a catalog.
        if self._session_model_ids:
            await self._set_model_via_catalog(session_id, model, explicit=explicit)
            return
        # Before the first config update, the RPC response determines support.
        if self._config_option_ids and self._model_config_option_id is None:
            if available:
                raise _AcpModelSwitchError(
                    f"ACP agent exposes no model option for switching to {model!r}."
                )
            self._model_switch_supported = False
            logger.info(
                "acp[%s] agent exposes no %r config option; leaving model as-is",
                self._config.name,
                _CONFIG_OPTION_MODEL,
            )
            return

        response = await self._rpc(
            _AGENT_METHOD_SET_CONFIG_OPTION,
            {
                "sessionId": session_id,
                "configId": self._model_config_option_id or _CONFIG_OPTION_MODEL,
                "value": model,
            },
        )
        if "error" in response:
            if available or explicit:
                raise _AcpModelSwitchError(
                    f"ACP agent rejected model {model!r}: "
                    f"{response['error'].get('message', response['error'])}"
                )
            self._model_switch_supported = False
            logger.warning(
                "acp[%s] model switch to %s rejected (%s); continuing on the current model",
                self._config.name,
                model,
                response["error"].get("message", response["error"]),
            )
            return
        # The agent echoes its options back; trust the echoed ``currentValue``
        # over our request, since an agent may normalize or silently reject the
        # id. Fall back to the requested model only when the agent echoed no model
        # option at all (some accept the switch without echoing options) — never
        # overwrite an echoed value with the request, or a later turn would skip a
        # switch it should retry.
        result = response.get("result")
        echoed_model = (
            self._note_config_options(result.get("configOptions"))
            if isinstance(result, dict)
            else None
        )
        if echoed_model is None:
            self._record_model_switch(model)
        elif (available or explicit) and echoed_model != model:
            raise _AcpModelSwitchError(
                f"ACP agent selected {echoed_model!r} instead of requested model {model!r}."
            )
        logger.info(
            "acp[%s] model set to %s (transcript kept)", self._config.name, self._active_model
        )

    def _clear_effort_options(self) -> None:
        self._effort_config_option_id = None
        self._active_effort = self._active_effort_wire = self._initial_effort = None
        self._requested_effort = None
        self._effort_options = []
        self._effort_canonical_to_wire.clear()
        self._effort_wire_to_canonical.clear()

    def _record_model_switch(self, model: str) -> None:
        if self._active_model and self._initial_effort:
            self._model_effort_defaults[self._active_model] = self._initial_effort
        self._active_model = model
        self._clear_effort_options()
        self._initial_effort = self._model_effort_defaults.get(model)
        self._effort_overridden = False

    async def _apply_effort_override(self, session_id: str, effort: str | None) -> None:
        """Warm-switch the agent's thought/reasoning effort via ``session/set_config_option``."""
        if effort:
            target = _canonicalize_acp_effort(effort)
        elif self._effort_overridden:
            target = self._initial_effort
        else:
            # Nothing was overridden, so the agent keeps whatever effort it chose.
            return
        if not target:
            return
        config_id = self._effort_config_option_id
        if not config_id:
            return
        wire_value = self._effort_canonical_to_wire.get(target, target)
        if self._active_effort_wire == wire_value or (
            self._active_effort == target and not self._effort_canonical_to_wire
        ):
            return
        response = await self._rpc(
            _AGENT_METHOD_SET_CONFIG_OPTION,
            {
                "sessionId": session_id,
                "configId": config_id,
                "value": wire_value,
            },
        )
        if "error" in response:
            raise _AcpModelSwitchError(f"ACP agent rejected reasoning effort {target!r}.")
        self._effort_overridden = True
        self._requested_effort = target if effort else None
        result = response.get("result")
        echoed_effort = False
        if isinstance(result, dict) and isinstance(result.get("configOptions"), list):
            _, echoed_effort = self._apply_config_options(result.get("configOptions"))
        if not echoed_effort:
            self._active_effort_wire = wire_value
            self._active_effort = self._effort_wire_to_canonical.get(wire_value, target)
        logger.info(
            "acp[%s] effort set to %s (wire=%s)",
            self._config.name,
            self._active_effort,
            self._active_effort_wire,
        )

    def _build_model_options_payload(self) -> _AcpJsonObject:
        """Build the model+effort catalog payload from discovered ACP state."""
        # Prefer configOptions model catalog when present (ACP spec supersedes deprecated
        # ``models``), enriching displayName/description/per-model efforts from ``models``.
        session_by_id = {
            item["id"]: dict(item)
            for item in self._session_models
            if isinstance(item.get("id"), str)
        }
        if self._config_models:
            base_models: list[_AcpJsonObject] = []
            for item in self._config_models:
                merged = dict(session_by_id.get(str(item["id"]), {}))
                merged.update(item)
                base_models.append(merged)
        elif self._session_models:
            base_models = [dict(item) for item in self._session_models]
        else:
            base_models = []

        if not base_models and self._effort_options:
            fallback_id = (
                self._active_model or self._config.default_model or self._config.model or "default"
            )
            base_models = [{"id": fallback_id, "model": fallback_id, "isDefault": True}]

        default_id = self._config.default_model or self._initial_model or self._active_model
        default_effort = self._initial_effort or self._active_effort
        effort_model = self._active_model or default_id or self._config.model or "default"
        models_out: list[_AcpJsonObject] = []
        for entry in base_models:
            row = dict(entry)
            model_id = str(row.get("id", ""))
            if default_id and model_id == default_id:
                row["isDefault"] = True
            if (
                model_id == effort_model
                and self._effort_options
                and "supportedReasoningEfforts" not in row
            ):
                row["supportedReasoningEfforts"] = [dict(e) for e in self._effort_options]
            if model_id == effort_model and default_effort and "defaultReasoningEffort" not in row:
                row["defaultReasoningEffort"] = default_effort
            models_out.append(row)

        payload: _AcpJsonObject = {"models": models_out}
        if self._active_model:
            payload["active_model"] = self._active_model
        if self._active_effort:
            payload["active_effort"] = self._active_effort
            if self._requested_effort and self._requested_effort != self._active_effort:
                payload["clamped_effort"] = self._requested_effort
        return payload

    def reported_model(self) -> str | None:
        """Return the active ACP model resolved from session setup or config updates."""
        return self._active_model

    def supports_live_model_options(self) -> bool:
        """ACP executors can dynamically probe and live-switch session models/effort."""
        return True

    async def live_model_options(self) -> _AcpJsonObject | None:
        """Read the catalog from the current handshake without waiting for a turn."""
        if not self._catalog_probed:
            return None
        return self._build_model_options_payload()

    async def probe_model_options(self) -> _AcpJsonObject:
        """Discover a catalog using a disposable host-owned executor."""
        await self._start_process()
        await self._ensure_initialized()
        await self._ensure_session()
        return self._build_model_options_payload()

    async def apply_live_settings(
        self,
        *,
        model: str | None = None,
        effort: str | None = None,
        apply_model: bool = False,
        apply_effort: bool = False,
    ) -> _AcpJsonObject:
        """Apply model and/or reasoning effort changes on the live ACP session if active."""
        async with self._control_lock:
            session_id = self._session_id
            if session_id is None:
                return {
                    "active_model": self._active_model,
                    "active_effort": self._active_effort,
                    "applied": False,
                }
            if self._prompt_in_flight and self._config.available_models:
                # Curated sessions apply a pick at the next turn start, as before.
                return {
                    "active_model": self._active_model,
                    "active_effort": self._active_effort,
                    "applied": False,
                }
            if not self._prompt_in_flight:
                await self._drain_stale_queue()
            can_apply_model = apply_model and bool(
                self._config.available_models
                or self._model_config_option_id
                or self._session_model_ids
            )
            if can_apply_model:
                await self._apply_model_override(session_id, model, explicit=True)
            if apply_effort:
                if effort and not self._effort_config_option_id:
                    raise _AcpModelSwitchError("This ACP model has no reasoning effort setting.")
                await self._apply_effort_override(session_id, effort)
            if not self._prompt_in_flight:
                await self._drain_stale_queue()
            return {
                "active_model": self._active_model,
                "active_effort": self._active_effort,
                "applied": can_apply_model or apply_effort,
            }

    async def _set_model_via_catalog(
        self, session_id: str, model: str, *, explicit: bool = False
    ) -> None:
        """Warm-switch the model with ``session/set_model``.

        Used for agents that advertise a catalog in ``session/new`` rather than a
        ``model`` config option. Like the config-option path this preserves the
        transcript. A rejection fails curated turns; uncurated sessions retain
        their current model and disable further switch attempts.

        The requested id is *not* checked against ``availableModels``: that list
        is what the agent offers interactively, and an id outside it can still be
        valid — Cline accepts its subscription-scoped ``cline-pass/*`` ids, which
        it does not enumerate. An unusable id comes back as an RPC error, which
        is the authoritative answer.

        :param session_id: The live ACP session to reconfigure.
        :param model: Requested model id.
        """
        response = await self._rpc(
            _AGENT_METHOD_SET_MODEL, {"sessionId": session_id, "modelId": model}
        )
        if "error" in response:
            if self._config.available_models or explicit:
                raise _AcpModelSwitchError(
                    f"ACP agent rejected model {model!r}: "
                    f"{response['error'].get('message', response['error'])}"
                )
            self._model_switch_supported = False
            logger.warning(
                "acp[%s] %s to %s rejected (%s); continuing on the current model",
                self._config.name,
                _AGENT_METHOD_SET_MODEL,
                model,
                response["error"].get("message", response["error"]),
            )
            return
        self._record_model_switch(model)
        if not self._prompt_in_flight:
            await self._drain_stale_queue()
        logger.info(
            "acp[%s] model set to %s via %s (transcript kept)",
            self._config.name,
            model,
            _AGENT_METHOD_SET_MODEL,
        )

    async def _drain_stale_queue(self) -> None:
        """Drain items queued before the next prompt without losing what they carry.

        Leftover agent requests are answered; a queued ``config_option_update``
        (agents often report their model right after ``session/new``) is noted
        rather than lost, so the model it names and its option id are current.
        """
        while not self._queue.empty():
            try:
                stale = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not isinstance(stale, dict):
                continue
            if stale.get("method") == _CLIENT_NOTIFICATION_SESSION_UPDATE:
                params = stale.get("params")
                update = params.get("update") if isinstance(params, dict) else None
                if (
                    isinstance(update, dict)
                    and update.get("sessionUpdate") == _UPDATE_CONFIG_OPTION
                ):
                    self._note_config_options(update.get("configOptions"))
            elif stale.get("id") is not None and stale.get("method"):
                await self._respond_to_agent_request(stale)

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """Run one turn of the agent loop via ACP.

        Sends ``session/prompt`` and yields streaming events (text, reasoning,
        tool-call cards) as the agent works, answering any
        ``session/request_permission`` mid-turn, until the final response
        (``stopReason``) arrives — then yields ``TurnComplete`` with usage.

        Every prompt carries ``_meta["ai.omnigent/inputItemId"]``: the persisted
        user item delivered by this turn, or null for synthetic/tool recovery.

        ``tools`` (Omnigent's builtin tool schemas) are captured for the Omnigent
        MCP relay set up at ``session/new`` — the agent still runs its OWN tools.
        When ``omnigent_mcp`` is ``False`` the relay is disabled, so the schemas
        serve no purpose and are discarded immediately rather than stored.
        """
        # Only keep builtin tools when the relay is enabled — they exist solely
        # to back the MCP relay. Storing them when the relay is disabled would
        # let stale data accidentally reach the session/prompt path (#4917).
        self._omnigent_tools = (tools or []) if self._config.omnigent_mcp else []
        startup_error: ExecutorError | None = None
        session_id: str | None = None
        async with self._control_lock:
            try:
                if self._proc is None or self._proc.returncode is not None:
                    await self._start_process()
                await self._ensure_initialized()
                session_id = await self._ensure_session()
            except (HarnessSandboxPreparationError, HarnessSandboxValidationError):
                raise
            except Exception as exc:  # noqa: BLE001
                startup_error = ExecutorError(
                    message=self._startup_error_message(exc), retryable=False
                )
            else:
                # Apply a ``/model`` pick to the live session before prompting, so the
                # switch takes effect on this turn with the transcript intact. Drain first:
                # a report queued behind ``session/new`` names the option id to target.
                requested_model = config.model if config is not None else None
                await self._drain_stale_queue()
                try:
                    await self._apply_model_override(session_id, requested_model)
                except Exception as exc:  # noqa: BLE001
                    if self._config.available_models:
                        if not isinstance(exc, _AcpModelSwitchError):
                            # A transport failure leaves the actual selection uncertain.
                            self._active_model = None
                        startup_error = ExecutorError(
                            message=f"ACP model selection failed: {describe_exception(exc)}. "
                            "No prompt was sent; retry or select another configured model.",
                            retryable=True,
                            preserve_session=(
                                isinstance(exc, (_AcpModelSwitchError, TimeoutError))
                                and self._proc is not None
                                and self._proc.returncode is None
                                and self._reader_task is not None
                                and not self._reader_task.done()
                            ),
                        )
                    else:
                        self._model_switch_supported = False
                        logger.warning("acp[%s] model switch failed: %s", self._config.name, exc)
                if startup_error is None:
                    requested_effort = (
                        config.extra.get("reasoning_effort")
                        if config is not None and isinstance(config.extra, dict)
                        else None
                    )
                    try:
                        await self._apply_effort_override(
                            session_id,
                            requested_effort if isinstance(requested_effort, str) else None,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("acp[%s] effort switch failed: %s", self._config.name, exc)
        if startup_error is not None or session_id is None:
            if startup_error is not None:
                yield startup_error
            return

        # A fresh ACP session holds no prior context. Captured before the latch
        # flips so we know whether to replay history into this turn.
        fresh_session = not self._system_prompt_sent

        user_text = ""
        image_blocks: list[_AcpJsonObject] = []
        latest_user_idx: int | None = None
        candidate_id = messages[-1].get("input_item_id") if messages else None
        input_item_id = candidate_id if isinstance(candidate_id, str) else None
        for idx in range(len(messages) - 1, -1, -1):
            msg = messages[idx]
            role = msg.get("role", "") if isinstance(msg, dict) else ""
            if role == "user":
                latest_user_idx = idx
                content = msg.get("content", "") if isinstance(msg, dict) else ""
                if isinstance(content, str):
                    user_text = content
                elif isinstance(content, list):
                    if self._image_supported:
                        image_blocks = self._image_blocks_from_content(content)
                    user_text = self._text_from_blocks(
                        content, emit_image_marker=not self._image_supported
                    )
                break

        # On a fresh session, replay prior conversation so a subprocess restart
        # (after the agent process exits) or a session reset doesn't drop the
        # thread. A ``/model`` switch no longer respawns — it reconfigures the
        # live session (see ``_apply_model_override``) — so it never reaches here.
        if fresh_session and latest_user_idx is not None and latest_user_idx > 0:
            history_prefix = self._history_prefix(messages[:latest_user_idx])
            user_text = f"{history_prefix}\n\nuser: {user_text}" if user_text else history_prefix

        # ACP has no system-prompt field. When inject_system_prompt is enabled
        # (the default), fold the Omnigent system prompt into the first turn so
        # the agent's model sees the spec instructions. When disabled (e.g. for
        # Pi forks like omp that fully own their own system prompt), skip the
        # injection to avoid prepending text that confuses the agent's internal
        # Claude model into emitting XML tool-call fragments (#4917).
        if fresh_session:
            if system_prompt and self._config.inject_system_prompt:
                user_text = f"{system_prompt}\n\n{user_text}" if user_text else system_prompt
            self._system_prompt_sent = True

        prompt_blocks: list[_AcpJsonObject] = []
        if user_text or not image_blocks:
            prompt_blocks.append({"type": "text", "text": user_text})
        prompt_blocks.extend(image_blocks)

        # Drain stale items from a prior turn, plus anything the switch above queued.
        await self._drain_stale_queue()

        self._rpc_id += 1
        req_id = self._rpc_id
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[_AcpJsonObject] = loop.create_future()
        self._pending[req_id] = fut
        self._active_prompt_request_id = req_id
        self._cancel_grace_deadline = None

        self._prompt_in_flight = True
        try:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": _AGENT_METHOD_SESSION_PROMPT,
                    "params": {
                        "sessionId": session_id,
                        "prompt": prompt_blocks,
                        "_meta": {_META_INPUT_ITEM_ID: input_item_id},
                    },
                }
            )

            deadline = loop.time() + _PROMPT_TIMEOUT_SECONDS
            accumulated_text: list[str] = []

            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    yield ExecutorError(message="Timeout waiting for ACP response", retryable=True)
                    return

                # Complete only once the future is resolved AND the queue is drained,
                # so trailing chunks aren't truncated.
                if fut.done() and self._queue.empty():
                    try:
                        response = fut.result()
                    except Exception as exc:
                        logger.exception("ACP process response retrieval failed")
                        self._reset_session_state()
                        yield ExecutorError(message=f"ACP process error: {exc}", retryable=True)
                        return
                    if "error" in response:
                        error_msg = response["error"].get("message", "Unknown ACP error")
                        if "Session not found" in error_msg:
                            self._reset_session_state()
                        yield ExecutorError(message=error_msg, retryable=True)
                        return
                    result = response.get("result", {}) if isinstance(response, dict) else {}
                    usage = (
                        self._usage_with_active_model(result) if isinstance(result, dict) else None
                    )
                    yield TurnComplete(response="".join(accumulated_text), usage=usage)
                    return

                try:
                    notification = await asyncio.wait_for(
                        self._queue.get(), timeout=min(remaining, 2.0)
                    )
                except TimeoutError:
                    continue

                method = notification.get("method", "")
                params = notification.get("params", {})

                if method == _CLIENT_NOTIFICATION_SESSION_UPDATE:
                    update = params.get("update", {})
                    for event in self._handle_session_update(update):
                        if isinstance(event, TextChunk):
                            accumulated_text.append(event.text)
                        yield event
                elif notification.get("id") is not None and notification.get("method"):
                    # Server-initiated request (session/request_permission / fs/*):
                    # routes through policy + elicitation. Blocks while the human decides.
                    await self._respond_to_agent_request(notification)

                # Inbound message = progress; reset the idle deadline.
                deadline = loop.time() + _PROMPT_TIMEOUT_SECONDS
        finally:
            self._prompt_in_flight = False

    async def interrupt_session(self, session_key: str) -> bool:  # noqa: ARG002 — one ACP session per process
        """Abort the running turn via the ACP ``session/cancel`` notification.

        The agent responds by ending the in-flight ``session/prompt`` with a
        ``cancelled`` stop reason, which the ``run_turn`` loop then surfaces.
        Best-effort: a no-op (returns ``False``) if there's no live session.
        """
        if self._proc is None or self._proc.returncode is not None or self._session_id is None:
            return False
        try:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "method": _CLIENT_NOTIFICATION_SESSION_CANCEL,
                    "params": {"sessionId": self._session_id},
                }
            )
            # Duplicate interrupts share the original deadline, even during reap.
            if self._cancel_grace_deadline is None:
                self._cancel_grace_deadline = (
                    asyncio.get_running_loop().time() + ACP_CANCEL_GRACE_SECONDS
                )
            return True
        except Exception as exc:  # noqa: BLE001 — interrupt is best-effort
            logger.debug("acp[%s] session/cancel failed: %s", self._config.name, exc)
            return False

    async def close_session(self, session_key: str) -> None:
        """Close a named session (no-op; the ACP session is per-process)."""

    def close_timeout(self) -> float:
        return ACP_REAP_TIMEOUT_SECONDS

    async def close(self) -> None:
        """Allow a cancelled prompt to answer, then terminate the agent subprocess."""
        if self._cancel_grace_deadline is not None and self._active_prompt_request_id is not None:
            response = self._pending.get(self._active_prompt_request_id)
            remaining = self._cancel_grace_deadline - asyncio.get_running_loop().time()
            if response is not None and not response.done():
                # Keep the reader and stdin alive while the cancelled prompt answers.
                if remaining > 0:
                    await asyncio.wait({response}, timeout=remaining)
                if not response.done():
                    logger.debug(
                        "acp[%s] session/prompt %s cancel grace expired without a response",
                        self._config.name,
                        self._active_prompt_request_id,
                    )
        self._cancel_grace_deadline = None
        self._active_prompt_request_id = None
        self._reset_session_state()
        # Tear down the Omnigent MCP relay HTTP server + its bridge dir first.
        with contextlib.suppress(Exception):
            self._mcp.close()
        if self._reader_task:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task
            self._reader_task = None
        if self._stderr_task:
            self._stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._stderr_task
            self._stderr_task = None
        if self._os_environment is not None:
            with contextlib.suppress(Exception):
                self._os_environment.close()
            self._os_environment = None
        if self._proc:
            with contextlib.suppress(Exception):
                self._proc.stdin.close()  # type: ignore[union-attr]
            try:
                # Tree-aware: the handle is the sandbox launcher, not the
                # agent it forked. A bare terminate() orphans the agent.
                _proc.terminate_tree(self._proc)
                await asyncio.wait_for(self._proc.wait(), timeout=_ACP_TERMINATION_TIMEOUT_SECONDS)
            except asyncio.CancelledError:
                _proc.kill_tree(self._proc)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._proc.wait(), timeout=_ACP_CLEANUP_HEADROOM_SECONDS
                    )
                raise
            except Exception:  # noqa: BLE001
                with contextlib.suppress(Exception):
                    _proc.kill_tree(self._proc)
                    await asyncio.wait_for(
                        self._proc.wait(), timeout=_ACP_CLEANUP_HEADROOM_SECONDS
                    )
            finally:
                self._proc = None

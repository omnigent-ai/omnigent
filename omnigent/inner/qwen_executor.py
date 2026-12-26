"""QwenExecutor: run agents through Qwen Code's ACP mode.

Spawns Qwen (``qwen --acp``) as a subprocess and communicates via the
Agent Communication Protocol (ACP) — a JSON-RPC 2.0 protocol over
newline-delimited JSON on stdin/stdout.

Protocol flow:
  1. ``initialize``  — handshake, learn capabilities.
  2. ``session/new`` — create a session, get back the server-assigned sessionId.
  3. ``session/prompt`` — send a user turn; wait for streaming
     ``session/update`` notifications and the final response.
  4. Repeat step 3 for subsequent turns (``session/load`` or just re-use the
     same sessionId if the server keeps it alive across prompts).

Qwen manages its own agent loop, tool execution, context window, and
compaction internally.  This executor translates the ACP event stream into
Omnigent ExecutorEvents.

Requirements:
    The ``qwen`` CLI (v0.18+) must be installed and on PATH.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, Protocol, TypeAlias

from omnigent.inner import _proc
from omnigent.inner._acp_metadata import _META_INPUT_ITEM_ID
from omnigent.inner._acp_omnigent_mcp import OmnigentAcpMcp
from omnigent.inner.agent_env import clean_agent_env, declared_passthrough
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import (
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    Message,
    ReasoningChunk,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    ToolSpec,
    TurnComplete,
    describe_exception,
)
from omnigent.inner.harness_timeouts import timeout_seconds_from_env
from omnigent.inner.os_env import OSEnvironment, create_os_environment
from omnigent.llms._usage_observer import notify_from_dict as _notify_usage_from_dict
from omnigent.native.native_policy_hook import decode_json_object_arguments

from .sandbox import (
    HarnessSandboxPreparationError,
    HarnessSandboxValidationError,
    harness_sandbox_preparation,
    validate_harness_sandbox,
)

logger = logging.getLogger(__name__)

# Qwen speaks the extensible ACP JSON-RPC schema; consumers narrow fields
# before use.
_AcpJsonObject: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]


class _PolicyVerdict(Protocol):
    action: str


_PolicyEvaluator: TypeAlias = Callable[[str, _AcpJsonObject], Awaitable[_PolicyVerdict]]
_ElicitationHandler: TypeAlias = Callable[[str, _AcpJsonObject], Awaitable[bool]]
_ToolExecutor: TypeAlias = Callable[[str, _AcpJsonObject], Awaitable[_AcpJsonObject]]

# ACP error code qwen maps to a filesystem "not found" (ENOENT) when a
# delegated ``fs/read_text_file`` fails — qwen's AcpFileSystemService special-
# cases exactly this code (cli.js: ``RESOURCE_NOT_FOUND_CODE = -32002``) to
# raise an ENOENT the model understands. Any other error code surfaces raw.
_ACP_RESOURCE_NOT_FOUND_CODE = -32002

# The ~/.qwen entries a private QWEN_HOME is seeded with: provider settings, API-key
# auth and a saved Qwen OAuth login.
_QWEN_PRIVATE_STATE = (
    "settings.json",
    ".env",
    "oauth_creds.json",
    "subscription_credentials.json",
    # MCP servers and their logins and approvals, folder trust, and user agents, skills and
    # commands.
    "extensions",
    "extension-store",
    "extension-secrets-v1.json",
    "mcp-oauth-tokens.json",
    "mcp-oauth-tokens-v2.json",
    "mcpApprovals.json",
    "trustedFolders.json",
    "agents",
    "skills",
    "commands",
    # User memory and instructions.
    "QWEN.md",
    "memory.md",
    "rules",
    "workflows",
)
# The entries above that are directories, so a symlinked one may be followed.
_QWEN_PRIVATE_STATE_DIRS = (
    "extensions",
    "extension-store",
    "agents",
    "skills",
    "commands",
    "rules",
    "workflows",
)
# Logins qwen refreshes during a session, synced with the owner's ~/.qwen while the CLI
# runs and on exit: the MCP token list merges per server, the encrypted v2 token file per
# server after decryption, and the rest per top-level key.
_QWEN_ROTATED_FILES: dict[str, str | None] = {
    "mcp-oauth-tokens.json": "serverName",
    "mcp-oauth-tokens-v2.json": None,
    "oauth_creds.json": None,
    "subscription_credentials.json": None,
}
# Entries of the private home that carry credentials: when a readable one in ~/.qwen fails to
# copy, the CLI does not start rather than starting without its login. A dangling or unreadable
# one is skipped with a warning.
_QWEN_REQUIRED_STATE = (
    ".env",
    "oauth_creds.json",
    "subscription_credentials.json",
    "mcp-oauth-tokens.json",
    "mcp-oauth-tokens-v2.json",
)


class _AcpRequestError(Exception):
    """A handler failure to return as a JSON-RPC error on a server request.

    Carries the JSON-RPC ``code`` / ``message`` so the dispatch in
    :meth:`QwenExecutor._respond_to_agent_request` can build the error reply
    without each handler assembling the wire envelope itself.
    """

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _looks_like_missing_file(message: str) -> bool:
    """Heuristic: does an os_env error message indicate a missing path?

    The os_env helper returns failures as ``{"error": "<str>"}`` rather than
    typed exceptions, so the only signal that a read missed because the file is
    absent (vs. a permission / decode failure) is the message text. Used to map
    onto qwen's ENOENT code so the model sees "file not found" rather than a
    generic internal error.
    """
    lowered = message.lower()
    return (
        "no such file" in lowered
        or "errno 2" in lowered
        or "not found" in lowered
        or "does not exist" in lowered
    )


# ACP protocol constants (JSON-RPC 2.0 method names)
_AGENT_METHOD_INITIALIZE = "initialize"
_AGENT_METHOD_SESSION_NEW = "session/new"
_AGENT_METHOD_SESSION_PROMPT = "session/prompt"
_AGENT_METHOD_SESSION_CANCEL = "session/cancel"
_AGENT_METHOD_SET_CONFIG_OPTION = "session/set_config_option"

# Notifications sent *from* the agent to the client
_CLIENT_NOTIFICATION_SESSION_UPDATE = "session/update"

# session/update.update.sessionUpdate values we care about
_UPDATE_AGENT_MESSAGE_CHUNK = "agent_message_chunk"
_UPDATE_AGENT_THOUGHT_CHUNK = "agent_thought_chunk"
_UPDATE_TOOL_CALL = "tool_call"
_UPDATE_TOOL_CALL_UPDATE = "tool_call_update"

_CONFIG_OPTION_MODEL = "model"
_TOOL_STATUS_COMPLETED = "completed"
_TOOL_STATUS_FAILED = "failed"

# Idle (time-without-progress) timeout for a prompt turn, in seconds. A slow
# self-hosted model can emit nothing for minutes while it writes one large tool
# call, so operators can raise this configurable idle deadline.
_PROMPT_TIMEOUT_ENV = "HARNESS_QWEN_PROMPT_TIMEOUT_S"
_PROMPT_TIMEOUT_SECONDS = timeout_seconds_from_env(_PROMPT_TIMEOUT_ENV, 300.0)

# Idle timeout for the initial ACP handshake (initialize / session setup).
_INIT_TIMEOUT_SECONDS = 30.0

# ACP protocol version this executor targets.
_PROTOCOL_VERSION = 1


def _inline_text_file_data(file_data: object) -> str:
    """Decode a text ``input_file`` ``file_data`` data URI into inline text.

    Mirrors the codex executor: ``input_file`` blocks may carry a
    ``data:<mime>;base64,<payload>`` URI. Text files are decoded so the model
    sees their content; binary files (PDF, images) can't be inlined as text and
    return ``""`` (the caller falls back to an attachment marker). A bare,
    non-data-URI string is treated as already-inline text.

    :param file_data: The block's ``file_data`` value (or ``None``).
    :returns: Decoded text, or ``""`` when absent/binary/undecodable.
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
            return ""  # binary payloads can't be inlined as prompt text
        return base64.b64decode(b64).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 — best-effort; never break a turn on a bad URI
        return ""


def _parse_image_data_uri(data_uri: object) -> tuple[str, str] | None:
    """Split an ``image/*`` ``data:`` URI into ``(mime_type, base64_payload)``.

    ACP's ``image`` content block carries the raw base64 payload plus its media
    type separately (``{"type": "image", "mimeType": ..., "data": ...}``), so we
    peel those out of the ``data:image/png;base64,<payload>`` URI the runner
    resolves a ``file_id`` into. Returns ``None`` for anything that isn't an
    inline ``image/*`` data URI (external URLs are never fetched — SSRF).

    :param data_uri: A block's ``image_url`` / ``file_data`` value (or ``None``).
    :returns: ``(mime_type, base64_payload)`` for an image data URI, else ``None``.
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


class QwenExecutor(Executor):
    """Executor that drives Qwen Code via its ACP (``--acp``) mode.

    Spawns a ``qwen --acp`` subprocess and manages sessions through the
    ACP JSON-RPC 2.0 protocol over newline-delimited stdin/stdout.
    """

    def __init__(
        self,
        cwd: str | None = None,
        os_env: OSEnvSpec | None = None,
        model: str | None = None,
        qwen_path: str | None = None,
        gateway_base_url: str | None = None,
        gateway_auth_command: str | None = None,
    ) -> None:
        """Initialize the Qwen executor.

        :param cwd: Working directory for the qwen subprocess.  When
            ``None``, the subprocess inherits the caller's cwd.
        :param os_env: Environment / sandbox spec. When its ``sandbox`` is not
            ``"none"``, the whole ``qwen`` process tree is wrapped in the
            platform sandbox (bwrap/seatbelt) at spawn — see
            :meth:`_sandbox_launch_path` — so qwen's own file/shell tools are
            confined to the spec's read/write roots, not just gated by the
            permission policy.
        :param model: Model identifier to pass in ``session/new``.
        :param qwen_path: Absolute path to qwen CLI binary.
            Defaults to ``"qwen"`` (PATH lookup).
        :param gateway_base_url: OpenAI-compatible base URL of an Omnigent
            provider/gateway (from ``HARNESS_QWEN_GATEWAY_BASE_URL``). When set
            with *gateway_auth_command*, the executor exports ``OPENAI_BASE_URL``
            / ``OPENAI_API_KEY`` / ``OPENAI_MODEL`` into the ``qwen`` subprocess
            so the spec's ``auth:`` / ``providers:`` routing takes effect instead
            of qwen's ambient CLI auth.
        :param gateway_auth_command: Shell command that prints a bearer token to
            stdout (from ``HARNESS_QWEN_GATEWAY_AUTH_COMMAND``); run once at
            process start to snapshot ``OPENAI_API_KEY``.
        """
        self._cwd = cwd or os.getcwd()
        self._os_env = os_env
        # Whether to advertise ``clientCapabilities.fs`` so qwen delegates file
        # reads/writes back to us (executed through the Omnigent OSEnvironment,
        # which enforces the spec's sandbox read/write roots) instead of using
        # its own raw file tools. Enabled only when an os_env is configured and
        # it isn't a ``fork`` env — a forked env operates on a *copied* tree
        # whose path would diverge from the cwd the qwen subprocess actually
        # runs in, so delegating there would read/write the wrong directory.
        # When disabled, qwen falls back to its own file tools (see
        # :meth:`_ensure_initialized` / :meth:`_respond_to_agent_request`).
        self._fs_delegation: bool = os_env is not None and not bool(getattr(os_env, "fork", False))
        # Live OSEnvironment backing fs delegation, created lazily on the first
        # delegated op and torn down in :meth:`close`. ``None`` until then.
        self._os_environment: OSEnvironment | None = None
        # Private QWEN_HOME used instead of ~/.qwen when enabled.
        self._private_home: Path | None = None
        self._private_home_env: dict[str, str] = {}
        self._seeded_logins: dict[str, bytes] = {}
        self._v2_codec: Any = None
        # Keeps the logins in sync with the owner's copies while the qwen process runs.
        self._login_sync_task: asyncio.Task[None] | None = None
        self._model = model
        self._qwen_path = qwen_path or "qwen"
        self._gateway_base_url = gateway_base_url
        self._gateway_auth_command = gateway_auth_command

        # Asyncio subprocess (created on first run_turn call).
        self._proc: asyncio.subprocess.Process | None = None
        # Serializes stdin writes: run_turn (prompt / request replies) and the
        # adapter's interrupt_session() write from different tasks.
        self._write_lock = asyncio.Lock()

        # Queue fed by the stdout-reader coroutine.
        self._queue: asyncio.Queue[_AcpJsonObject] = asyncio.Queue()
        self._reader_task: asyncio.Task[None] | None = None
        # Drains qwen stderr so a chatty CLI can't fill the pipe buffer
        # (~64 KiB) and wedge the subprocess mid-turn — see _read_stderr.
        self._stderr_task: asyncio.Task[None] | None = None

        # Monotonically increasing JSON-RPC request id.
        self._rpc_id: int = 0

        # Pending RPC responses keyed by request id.
        # When _reader_task receives a response (has "id" + "result"/"error"),
        # it places it here for the awaiting coroutine.
        self._pending: dict[int, asyncio.Future[_AcpJsonObject]] = {}

        # ACP session id assigned by qwen (returned in session/new response).
        self._session_id: str | None = None

        # Whether initialize has been sent already.
        self._initialized: bool = False

        # Whether qwen accepts ``image`` prompt blocks, learned from the
        # ``initialize`` handshake (``agentCapabilities.promptCapabilities.image``).
        # When True we forward attached images as ACP ``image`` content blocks so
        # vision-capable models can see them; when False they degrade to a text
        # ``[attached image: <name>]`` marker rather than vanishing.
        self._image_supported: bool = False

        # Whether the system prompt has been folded into a turn already.
        # ACP has no dedicated system-prompt field, so we prepend it to the
        # first user turn only (subsequent turns reuse the same session and
        # qwen retains the earlier context).
        self._system_prompt_sent: bool = False

        self._config_option_ids: set[str] = set()
        self._active_model: str | None = None
        self._model_switch_supported: bool = True
        self._tool_names: dict[str, str] = {}

        # Bridges the ExecutorAdapter installs (best-effort, via
        # ``getattr(..., None) is None``) so qwen's mid-turn
        # ``session/request_permission`` routes through Omnigent's TOOL_CALL
        # policy + human-consent elicitation instead of blind auto-approve —
        # mirrors ClaudeSDKExecutor. Declared here so the install check sees
        # them and the intent is explicit. ``None`` means "no bridge wired"
        # (standalone use / unit tests), in which case permission falls back
        # to allow. See _decide_permission.
        self._policy_evaluator: _PolicyEvaluator | None = None
        self._elicitation_handler: _ElicitationHandler | None = None
        # Adapter-injected tool bridge + the Omnigent-tool MCP relay it backs.
        # Exposes Omnigent builtin tools to qwen via session/new.mcpServers (the
        # shared serve-mcp relay); qwen keeps its own built-in tool registry.
        self._tool_executor: _ToolExecutor | None = None
        self._mcp = OmnigentAcpMcp(label="qwen")
        self._omnigent_tools: list[ToolSpec] = []

        # ToolCall records for delegated fs ops; run_turn drains them onto the
        # turn stream so the I/O shows in history.
        self._fs_events: list[ExecutorEvent] = []

    # ------------------------------------------------------------------
    # Low-level ACP helpers
    # ------------------------------------------------------------------

    async def _start_process(self) -> None:
        """Start ``qwen --acp`` as an asyncio subprocess.

        The StreamReader limit is set to 16 MiB so that qwen's large
        ``session/new`` responses (which can list dozens of available
        models) don't hit the default 64 KiB per-line cap and raise
        "Separator is not found, and chunk exceed the limit".
        """
        # Reset handshake state: this may be a restart after the previous
        # subprocess died. ``_initialized`` is a one-way latch, so without
        # this the new process would skip ``initialize`` and qwen would
        # reject the subsequent ``session/new``. ``_image_supported`` is
        # derived from the initialize response, so it's stale too.
        self._initialized = False
        self._image_supported = False
        env = await self._build_spawn_env()
        # Resolve the path to spawn: the bare qwen binary, or a sandbox launcher
        # that confines the whole process tree when os_env requests it.
        launch_path = self._sandbox_launch_path(tuple(env.keys()))
        env.update(self._private_home_env)
        self._start_login_sync()
        # 16 MiB per-line limit for the stdout StreamReader.
        _STREAM_LIMIT = 16 * 1024 * 1024
        self._proc = await asyncio.create_subprocess_exec(
            launch_path,
            "--acp",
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

    def _sandbox_launch_path(self, spawn_env_names: Sequence[str]) -> str:
        """Return the path to spawn for qwen — sandbox launcher or bare binary.

        Mirrors :func:`omnigent.inner.pi_executor._try_sandbox_pi`. When
        ``os_env.sandbox`` requests confinement, wraps the qwen binary in the
        platform sandbox (``linux_bwrap`` / ``darwin_seatbelt``) so the *entire*
        qwen process tree — its built-in file tools and any shell child
        processes — runs confined to the spec's read/write roots. This is the
        OS-level guarantee the per-tool permission gate can't give: even an
        *allowed* tool call can't touch paths outside the sandbox.

        Uses the bare binary only when no sandbox is requested. Sandbox setup
        failures prevent startup.

        :param spawn_env_names: Env-var names we deliberately set on the
            subprocess ``env=``; baked into the policy so ``run_launcher``
            prunes anything else the launcher inherits (host-env leak defense).
        :returns: The path to pass as argv[0] to ``create_subprocess_exec``.
        """
        os_env = self._os_env
        if os_env is None:
            return self._qwen_path
        with harness_sandbox_preparation():
            cwd = Path(self._cwd or os.getcwd()).resolve(strict=False)
            validate_harness_sandbox(os_env, "Qwen", cwd=cwd)
            sandbox_spec = os_env.sandbox or OSEnvSandboxSpec()
            if sandbox_spec.type == "none":
                return self._qwen_path
            from .sandbox import (
                PrivateHarnessSeedError,
                cleanup_private_tmpdir,
                create_exec_launcher,
                create_private_harness_home,
                private_harness_home_enabled,
                resolve_sandbox,
                seed_private_harness_state,
                snapshot_private_files,
                with_additional_read_roots,
                with_additional_write_roots,
                with_spawn_env_allowlist,
            )

            sandbox = resolve_sandbox(os_env, cwd)
            if not sandbox.active:
                raise OSError("Qwen requires an active sandbox for the requested policy")
            # qwen is an npm CLI: it must read its own install + node_modules
            # and write its config dir (~/.qwen), or it can't start
            # inside the jail.
            qwen_dir = Path(self._qwen_path).resolve().parent.parent
            sandbox = with_additional_read_roots(sandbox, [qwen_dir])
            if private_harness_home_enabled():
                # A private copy of the auth and settings files, so the jail
                # cannot rewrite the owner's ~/.qwen.
                if self._private_home is None:
                    self._private_home = create_private_harness_home(self)
                    try:
                        seed_private_harness_state(
                            Path.home() / ".qwen",
                            self._private_home,
                            _QWEN_PRIVATE_STATE,
                            _QWEN_PRIVATE_STATE_DIRS,
                            required=_QWEN_REQUIRED_STATE,
                        )
                    except PrivateHarnessSeedError:
                        # Seed again on the next start rather than run on a partial copy.
                        cleanup_private_tmpdir(self._private_home)
                        self._private_home = None
                        raise
                    self._seeded_logins = snapshot_private_files(
                        self._private_home, list(_QWEN_ROTATED_FILES)
                    )
                self._private_home_env = {"QWEN_HOME": str(self._private_home)}
                sandbox = with_additional_write_roots(sandbox, [self._private_home])
                spawn_env_names = (*spawn_env_names, *self._private_home_env)
            else:
                sandbox = with_additional_write_roots(sandbox, [Path.home() / ".qwen"])
            sandbox = with_spawn_env_allowlist(sandbox, spawn_env_names)
            return create_exec_launcher(self._qwen_path, sandbox, cwd=str(cwd))

    async def _build_spawn_env(self) -> dict[str, str]:
        """The env handed to the qwen subprocess.

        Deny-by-default: base + qwen's own ``QWEN_``/``OPENAI_``/``DASHSCOPE_``
        families + the spec's ``env_passthrough``, then Omnigent's
        provider/gateway routing on top so the intentionally-set values override
        any ambient ones. Previously ``os.environ.copy()`` handed the qwen CLI
        every host secret (#3445).

        Kept as a named builder so the spawn-env canary can drive the real thing
        rather than a hand-copied prefix list.
        """
        env = clean_agent_env(
            allow_prefixes=("QWEN_", "OPENAI_", "DASHSCOPE_"),
            extra_allowed=declared_passthrough(self._os_env),
        )
        env.update(await self._resolve_gateway_env())
        return env

    async def _resolve_gateway_env(self) -> dict[str, str]:
        """Build the OpenAI-compatible env qwen reads from the gateway config.

        When a provider/gateway is wired (base URL + a bearer-token command),
        run the command **once** to snapshot a token and return
        ``OPENAI_BASE_URL`` / ``OPENAI_API_KEY`` / ``OPENAI_MODEL``. Returns an
        empty dict when no gateway is configured (the CLI's ambient auth path).

        The token is captured at process start; qwen has no token-refresh hook,
        so a short-lived rotating token (e.g. the Databricks gateway) can expire
        over a long session — restart the subprocess to refresh. See
        docs/QWEN_FOLLOWUPS.md.

        :returns: The OPENAI_* overrides, or ``{}`` when no gateway is wired.
        :raises RuntimeError: If the auth command fails or yields no token.
        """
        if not self._gateway_base_url or not self._gateway_auth_command:
            return {}
        proc = await asyncio.create_subprocess_exec(
            "sh",
            "-c",
            self._gateway_auth_command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            detail = err.decode("utf-8", errors="replace").strip()[:200]
            raise RuntimeError(
                f"qwen gateway auth command failed (exit {proc.returncode}): {detail}"
            )
        token = out.decode("utf-8", errors="replace").strip()
        if not token:
            raise RuntimeError("qwen gateway auth command produced an empty token")
        env: dict[str, str] = {
            "OPENAI_BASE_URL": self._gateway_base_url,
            "OPENAI_API_KEY": token,
        }
        if self._model:
            env["OPENAI_MODEL"] = self._model
        return env

    async def _read_stderr(self) -> None:
        """Continuously drain qwen stderr, logging each line at debug.

        With ``stderr=PIPE`` and no reader, a chatty ``qwen`` process can
        fill the OS pipe buffer (~64 KiB), block on its next stderr write,
        and stall the whole turn until the prompt timeout fires. Draining
        keeps the pipe clear; the lines are logged so diagnostics aren't lost.
        """
        assert self._proc and self._proc.stderr
        try:
            while True:
                raw_line = await self._proc.stderr.readline()
                if not raw_line:
                    break  # EOF — process exited
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    logger.debug("qwen stderr: %s", line)
        except asyncio.CancelledError:
            # Expected on shutdown (close() cancels this task); exit quietly.
            pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("qwen stderr reader stopped: %s", exc)

    async def _read_stdout(self) -> None:
        """Continuously read NDJSON lines from qwen stdout.

        Decoded messages are dispatched:
        - Responses (have ``"id"`` key + ``"result"``/``"error"``) are
          resolved into the matching ``_pending`` future.
        - Notifications (have ``"method"`` key, no ``"id"``) are put on
          ``_queue`` for ``run_turn`` to consume.

        Uses ``readline()`` directly instead of ``async for line in
        stdout`` to benefit from the raised StreamReader limit set at
        process creation time (the iteration protocol falls back to the
        chunk limit rather than the configured per-line limit in some
        Python versions).
        """
        assert self._proc and self._proc.stdout
        try:
            while True:
                raw_line = await self._proc.stdout.readline()
                if not raw_line:
                    # EOF — the qwen subprocess exited (a crash mid-turn
                    # surfaces here, not in the except branch). Wake any
                    # in-flight futures so run_turn fails fast instead of
                    # blocking until the idle timeout.
                    for fut in self._pending.values():
                        if not fut.done():
                            fut.set_exception(EOFError("qwen subprocess closed stdout"))
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg: _AcpJsonObject = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("qwen: non-JSON stdout line: %r", line[:200])
                    continue

                msg_id = msg.get("id")
                # Match a response by "id + no method": qwen's own requests
                # (e.g. session/request_permission) also carry an id from a
                # counter that can collide with ours, so without the method
                # check a colliding request would mis-resolve our prompt future
                # and hang the turn.
                if msg_id is not None and "method" not in msg and msg_id in self._pending:
                    # Response to one of our requests.
                    fut = self._pending.pop(msg_id)
                    if not fut.done():
                        fut.set_result(msg)
                else:
                    # Notification or server-initiated request → run_turn queue.
                    await self._queue.put(msg)
        except (asyncio.CancelledError, EOFError):
            # Expected on shutdown (close() cancels this task) or stream EOF;
            # exit quietly without surfacing an error.
            pass
        except Exception as exc:
            logger.exception("qwen stdout reader error: %s", exc)
            # Wake any pending futures with an error so callers don't block
            # forever when the process dies unexpectedly.
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(exc)
            await self._queue.put({"type": "error", "message": describe_exception(exc)})

    async def _send(self, msg: _AcpJsonObject) -> None:
        """Write one newline-terminated JSON message to qwen stdin."""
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
        """Send a JSON-RPC 2.0 request and await its response.

        :param method: RPC method name, e.g. ``"initialize"``.
        :param params: Request parameters.
        :param timeout: Maximum seconds to wait for the response.
        :returns: The full response message dict (containing ``"result"`` or
            ``"error"``).
        :raises asyncio.TimeoutError: If no response arrives within *timeout*.
        :raises RuntimeError: If the process is not running.
        """
        self._rpc_id += 1
        req_id = self._rpc_id
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[_AcpJsonObject] = loop.create_future()
        self._pending[req_id] = fut

        request: _AcpJsonObject = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }
        await self._send(request)
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            self._pending.pop(req_id, None)
            raise

    async def _notify(self, method: str, params: _AcpJsonObject) -> None:
        """Send a JSON-RPC 2.0 notification (no response expected)."""
        notification: _AcpJsonObject = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }
        await self._send(notification)

    # ------------------------------------------------------------------
    # ACP handshake helpers
    # ------------------------------------------------------------------

    async def _ensure_initialized(self) -> None:
        """Perform the ``initialize`` handshake if not already done."""
        if self._initialized:
            return
        resp = await self._rpc(
            _AGENT_METHOD_INITIALIZE,
            {
                "protocolVersion": _PROTOCOL_VERSION,
                "clientInfo": {"name": "omnigent", "version": "1.0"},
                # Advertise fs delegation so qwen routes file reads/writes back
                # to us (executed via the OSEnvironment) rather than touching
                # disk directly. qwen's AcpFileSystemService swaps in only when
                # the matching flag is true (cli.js: ``setupFileSystem``); both
                # false (no os_env / fork env) leaves qwen on its own tools.
                "clientCapabilities": {
                    "fs": {
                        "readTextFile": self._fs_delegation,
                        "writeTextFile": self._fs_delegation,
                    }
                },
            },
            timeout=_INIT_TIMEOUT_SECONDS,
        )
        if "error" in resp:
            raise RuntimeError(
                f"qwen ACP initialize failed: {resp['error'].get('message', resp['error'])}"
            )
        prompt_caps = (
            (resp.get("result") or {}).get("agentCapabilities", {}).get("promptCapabilities", {})
        )
        self._image_supported = bool(prompt_caps.get("image"))
        self._initialized = True

    async def _ensure_session(self) -> str:
        """Create (or reuse) an ACP session, returning its server-assigned id.

        :returns: The session id string assigned by qwen.
        """
        if self._session_id is not None:
            return self._session_id

        mcp_servers = self._mcp.session_new_servers(
            tools=self._omnigent_tools,
            tool_executor=getattr(self, "_tool_executor", None),
            loop=asyncio.get_event_loop(),
        )
        params: _AcpJsonObject = {
            "sessionId": secrets.token_urlsafe(16),
            "cwd": self._cwd,
            "mcpServers": mcp_servers,
        }
        resp = await self._rpc(
            _AGENT_METHOD_SESSION_NEW,
            params,
            timeout=_INIT_TIMEOUT_SECONDS,
        )
        if "error" in resp:
            raise RuntimeError(
                f"qwen ACP session/new failed: {resp['error'].get('message', resp['error'])}"
            )

        # Qwen assigns (possibly remaps) the session id — always use what
        # the server returns, not what we sent.
        result = resp.get("result", {})
        self._note_config_options(result.get("configOptions"))
        server_session_id = result.get("sessionId")
        if not server_session_id:
            raise RuntimeError(
                "qwen ACP session/new response missing sessionId: " + json.dumps(resp)[:200]
            )
        self._session_id = server_session_id
        return self._session_id

    def _note_config_options(self, options: object) -> str | None:
        """Record advertised session options and the active model."""
        if not isinstance(options, list):
            return None
        model_value: str | None = None
        for option in options:
            if not isinstance(option, dict):
                continue
            option_id = option.get("id")
            if not isinstance(option_id, str):
                continue
            self._config_option_ids.add(option_id)
            if option_id == _CONFIG_OPTION_MODEL:
                current = option.get("currentValue")
                if isinstance(current, str) and current:
                    self._active_model = current
                    model_value = current
        return model_value

    async def _apply_model_override(self, session_id: str, model: str | None) -> None:
        """Apply a model through ACP's standard session config option."""
        if not model or model == self._active_model or not self._model_switch_supported:
            return
        if self._config_option_ids and _CONFIG_OPTION_MODEL not in self._config_option_ids:
            self._model_switch_supported = False
            return
        response = await self._rpc(
            _AGENT_METHOD_SET_CONFIG_OPTION,
            {"sessionId": session_id, "configId": _CONFIG_OPTION_MODEL, "value": model},
        )
        if "error" in response:
            self._model_switch_supported = False
            logger.warning(
                "qwen model switch to %s rejected (%s); continuing on the current model",
                model,
                response["error"].get("message", response["error"]),
            )
            return
        result = response.get("result")
        echoed = (
            self._note_config_options(result.get("configOptions"))
            if isinstance(result, dict)
            else None
        )
        if echoed is None:
            self._active_model = model

    # ------------------------------------------------------------------
    # Server-initiated requests (agent → client)
    # ------------------------------------------------------------------

    async def _respond_to_agent_request(self, request: _AcpJsonObject) -> None:
        """Answer a server-initiated ACP request from qwen.

        qwen can drive the client mid-turn (e.g. permission prompts). A blanket
        ``{"result": {}}`` reply would be wrong, so we branch on the method:

        - ``session/request_permission`` — decide via Omnigent's TOOL_CALL
          policy + human-consent elicitation (:meth:`_decide_permission`),
          then select the matching allow/reject option. NOT a blind approve.
        - ``fs/read_text_file`` / ``fs/write_text_file`` — when fs delegation is
          advertised (an os_env is configured; see :attr:`_fs_delegation`), qwen
          routes its file I/O here. Executed through the Omnigent OSEnvironment
          so the spec's sandbox read/write roots are enforced at the Python
          layer and the I/O flows through Omnigent rather than qwen touching
          disk directly. With delegation off, these never arrive (qwen uses its
          own tools) and would hit the ``method not found`` branch.
        - anything else — reply with a JSON-RPC ``method not found`` error
          rather than a bogus success, so qwen fails loudly instead of acting
          on empty data.

        :param request: The decoded JSON-RPC request object (has ``id`` and
            ``method``).
        """
        req_id = request.get("id")
        method = request.get("method", "")
        params = request.get("params", {}) or {}
        # Log every server-initiated request so DEBUG reveals whether qwen
        # actually delegates permissions/fs to us (vs handling them itself).
        logger.debug("qwen agent request: method=%s id=%s", method, req_id)

        result: _AcpJsonObject | None = None
        error: _AcpJsonObject | None = None

        try:
            if method == "session/request_permission":
                allow = await self._decide_permission(params)
                result = {"outcome": self._permission_outcome(params, allow=allow)}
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
            # A handler-raised, client-facing failure (e.g. file not found):
            # forward its specific code/message so qwen maps it correctly.
            error = {"code": exc.code, "message": exc.message}
        except Exception as exc:  # noqa: BLE001
            logger.debug("qwen agent request %s failed: %s", method, exc)
            error = {"code": -32603, "message": f"{method} failed: {exc}"}

        reply: _AcpJsonObject = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            reply["error"] = error
        else:
            reply["result"] = result
        await self._send(reply)

    # ------------------------------------------------------------------
    # Filesystem delegation (qwen → client, when fs capability advertised)
    # ------------------------------------------------------------------

    async def _ensure_os_environment(self) -> OSEnvironment:
        """Lazily create the OSEnvironment backing fs delegation.

        Created on the first delegated op (not at construction) so a turn that
        never touches files pays nothing, and torn down in :meth:`close`.

        :returns: The live OSEnvironment for this executor's os_env spec.
        :raises _AcpRequestError: When no usable os_env can be created — surfaced
            to qwen as an internal error rather than crashing the turn.
        """
        if self._os_environment is None:
            env = create_os_environment(self._os_env)
            if env is None:
                raise _AcpRequestError(-32603, "omnigent: no os_env for fs delegation")
            self._os_environment = env
        return self._os_environment

    async def _fs_call_policy_denies(self, tool_name: str, args: _AcpJsonObject) -> bool:
        """Call-phase gate for a delegated fs side effect, evaluated before it runs."""
        policy_eval = getattr(self, "_policy_evaluator", None)
        if policy_eval is None:
            return False
        try:
            # A write carries the session cwd, so worktree_guard can place absolute paths.
            data: dict[str, object] = {"name": tool_name, "arguments": args}
            if tool_name == "write_text_file":
                data["cwd"] = self._cwd
            verdict = await policy_eval("PHASE_TOOL_CALL", data)
        except Exception as exc:  # noqa: BLE001 — call phase fails closed for side effects
            logger.warning("qwen TOOL_CALL policy eval failed for %s: %s", tool_name, exc)
            return True
        return getattr(verdict, "action", None) in ("POLICY_ACTION_DENY", "POLICY_ACTION_ASK")

    async def _fs_result_policy_denies(self, tool_name: str, result: Any) -> bool:
        """Result-phase check on delegated fs results before they reach the model."""
        policy_eval = getattr(self, "_policy_evaluator", None)
        if policy_eval is None:
            return False
        try:
            verdict = await policy_eval("PHASE_TOOL_RESULT", {"result": result})
        except Exception as exc:  # noqa: BLE001 — result phase fails open
            logger.warning("qwen TOOL_RESULT policy eval failed for %s: %s", tool_name, exc)
            return False
        return getattr(verdict, "action", None) == "POLICY_ACTION_DENY"

    def _record_fs_op(
        self,
        tool_name: str,
        args: _AcpJsonObject,
        *,
        status: ToolCallStatus,
        result: Any = None,
        error: str | None = None,
    ) -> None:
        """Buffer a paired ToolCallRequest + ToolCallComplete for a delegated fs op."""
        call_id = f"fsacp_{secrets.token_hex(8)}"
        self._fs_events.append(
            ToolCallRequest(name=tool_name, args=args, metadata={"call_id": call_id})
        )
        self._fs_events.append(
            ToolCallComplete(
                name=tool_name,
                status=status,
                result=result,
                error=error,
                metadata={"call_id": call_id},
            )
        )

    async def _handle_fs_read(self, params: _AcpJsonObject) -> _AcpJsonObject:
        """Serve an ACP ``fs/read_text_file`` by reading through the OSEnvironment.

        ACP params: ``{path, line?, limit?}`` where ``line`` is a 1-based start
        line and ``limit`` a max line count (both optional → whole file). Maps
        onto :meth:`OSEnvironment.read`'s ``offset`` / ``limit``. The op is
        recorded onto the turn stream. Call-phase policy gates the read by path
        before it runs, and the returned content runs through result-phase policy
        before it reaches qwen.
        """
        path = params.get("path")
        if not isinstance(path, str) or not path:
            raise _AcpRequestError(-32602, "fs/read_text_file requires a string 'path'")
        line = params.get("line")
        limit = params.get("limit")
        offset = line if isinstance(line, int) and line >= 1 else 1
        read_limit = limit if isinstance(limit, int) and limit >= 1 else None
        args: _AcpJsonObject = {"path": path}
        if line is not None:
            args["line"] = line
        if limit is not None:
            args["limit"] = limit

        if await self._fs_call_policy_denies("read_text_file", args):
            self._record_fs_op(
                "read_text_file", args, status=ToolCallStatus.BLOCKED, error="blocked by policy"
            )
            raise _AcpRequestError(-32603, f"{path}: blocked by policy")

        try:
            env = await self._ensure_os_environment()
            read_result = await env.read(path, offset=offset, limit=read_limit)
            if "error" in read_result:
                message = str(read_result["error"])
                code = (
                    _ACP_RESOURCE_NOT_FOUND_CODE if _looks_like_missing_file(message) else -32603
                )
                raise _AcpRequestError(code, message)
            if read_result.get("encoding") != "utf-8":
                raise _AcpRequestError(-32603, f"{path}: not a UTF-8 text file")
        except _AcpRequestError as exc:
            self._record_fs_op(
                "read_text_file", args, status=ToolCallStatus.ERROR, error=exc.message
            )
            raise

        content = read_result.get("content", "")
        if await self._fs_result_policy_denies("read_text_file", content):
            self._record_fs_op(
                "read_text_file",
                args,
                status=ToolCallStatus.BLOCKED,
                error="blocked by content policy",
            )
            raise _AcpRequestError(-32603, f"{path}: blocked by content policy")
        self._record_fs_op(
            "read_text_file", args, status=ToolCallStatus.SUCCESS, result={"content": content}
        )
        return {"content": content}

    async def _handle_fs_write(self, params: _AcpJsonObject) -> _AcpJsonObject:
        """Serve an ACP ``fs/write_text_file`` by writing through the OSEnvironment.

        ACP params: ``{path, content}``. The write goes through the helper, so
        the spec's sandbox write roots are enforced at the Python layer. The op
        is recorded onto the turn stream, and call-phase policy gates the write
        before it runs. Result-phase policy evaluates the write result after the
        side effect; a denial refuses the response without undoing the write.
        """
        path = params.get("path")
        content = params.get("content")
        if not isinstance(path, str) or not path:
            raise _AcpRequestError(-32602, "fs/write_text_file requires a string 'path'")
        if not isinstance(content, str):
            raise _AcpRequestError(-32602, "fs/write_text_file requires string 'content'")
        args: _AcpJsonObject = {"path": path, "content": content}

        if await self._fs_call_policy_denies("write_text_file", args):
            self._record_fs_op(
                "write_text_file",
                args,
                status=ToolCallStatus.BLOCKED,
                error="blocked by policy",
            )
            raise _AcpRequestError(-32603, f"{path}: blocked by policy")
        try:
            env = await self._ensure_os_environment()
            write_result = await env.write(path, content)
            if "error" in write_result:
                raise _AcpRequestError(-32603, str(write_result["error"]))
        except _AcpRequestError as exc:
            self._record_fs_op(
                "write_text_file", args, status=ToolCallStatus.ERROR, error=exc.message
            )
            raise
        if await self._fs_result_policy_denies("write_text_file", write_result):
            self._record_fs_op(
                "write_text_file",
                args,
                status=ToolCallStatus.BLOCKED,
                error="blocked by result policy",
            )
            raise _AcpRequestError(-32603, f"{path}: blocked by result policy")
        self._record_fs_op(
            "write_text_file", args, status=ToolCallStatus.SUCCESS, result=write_result
        )
        return {}

    @staticmethod
    def _extract_tool_call(params: _AcpJsonObject) -> tuple[str, _AcpJsonObject]:
        """Pull ``(tool_name, tool_input)`` from a ``session/request_permission``.

        Qwen's payload carries a ``toolCall`` with ``_meta.toolName`` (e.g.
        ``"run_shell_command"``) and a ``rawInput`` dict (e.g.
        ``{"command": "rm -f …", …}``). Falls back to the tool-call ``kind``
        (e.g. ``"execute"``) and an empty dict when fields are absent.
        """
        tool_call = params.get("toolCall") or {}
        meta = tool_call.get("_meta") or {}
        name = meta.get("toolName") or tool_call.get("kind") or "tool"
        args = tool_call.get("rawInput")
        if not isinstance(args, dict):
            args = {}
        return str(name), args

    async def _decide_permission(self, params: _AcpJsonObject) -> bool:
        """Decide allow/deny for a permission request — policy then elicitation.

        Mirrors ``ClaudeSDKExecutor``'s ``can_use_tool`` gate, composed of two
        independent checks read from the adapter-installed bridges:

        1. **TOOL_CALL policy** (:attr:`_policy_evaluator`): a hard
           ``POLICY_ACTION_DENY`` denies; ``POLICY_ACTION_ASK`` defers to
           elicitation (and **fails closed** — deny — when no elicitation
           handler is wired); ``ALLOW`` / unspecified falls through.
        2. **Human-consent elicitation** (:attr:`_elicitation_handler`): routes
           to the user via ``ctx.elicit`` and returns their accept/deny.

        When neither bridge is wired (standalone use / unit tests), falls back
        to allow so direct use of the executor isn't blocked. In normal runner
        operation the adapter always installs both, so destructive actions are
        gated rather than blindly approved.

        :param params: The ``session/request_permission`` params.
        :returns: ``True`` to allow the tool call, ``False`` to deny it.
        """
        tool_name, tool_input = self._extract_tool_call(params)
        handler = getattr(self, "_elicitation_handler", None)
        policy_eval = getattr(self, "_policy_evaluator", None)

        if policy_eval is not None:
            action: str | None
            try:
                verdict = await policy_eval(
                    "PHASE_TOOL_CALL",
                    {"name": tool_name, "arguments": decode_json_object_arguments(tool_input)},
                )
                action = getattr(verdict, "action", None)
            except Exception as exc:  # noqa: BLE001 — fail open to elicitation
                logger.warning("qwen TOOL_CALL policy eval failed for %s: %s", tool_name, exc)
                action = None
            if action == "POLICY_ACTION_DENY":
                logger.info("qwen permission denied by policy: tool=%s", tool_name)
                return False
            if action == "POLICY_ACTION_ASK":
                if handler is None:
                    logger.warning(
                        "qwen TOOL_CALL policy ASK with no elicitation handler; denying tool=%s",
                        tool_name,
                    )
                    return False
                allowed = bool(await handler(tool_name, tool_input))
                logger.info(
                    "qwen permission %s by user (policy ASK): tool=%s",
                    "allowed" if allowed else "denied",
                    tool_name,
                )
                return allowed
            # ALLOW / UNSPECIFIED / unknown → fall through to elicitation.

        if handler is not None:
            allowed = bool(await handler(tool_name, tool_input))
            logger.info(
                "qwen permission %s by user: tool=%s",
                "allowed" if allowed else "denied",
                tool_name,
            )
            return allowed

        # No gates wired (standalone / tests) — allow.
        logger.debug("qwen permission allowed (no policy/elicitation wired): tool=%s", tool_name)
        return True

    @staticmethod
    def _permission_outcome(params: _AcpJsonObject, *, allow: bool) -> _AcpJsonObject:
        """Map an allow/deny decision to an ACP permission ``outcome``.

        On allow, prefer a once-scoped grant (``allow_once``) over
        ``allow_always`` so we never persist a blanket "always allow". On deny,
        pick a ``reject_*`` option, or ``cancelled`` when none is offered.
        """
        options = [o for o in (params.get("options") or []) if isinstance(o, dict)]

        def _pick(*kinds: str) -> _AcpJsonObject | None:
            for kind in kinds:  # exact-kind preference order
                for opt in options:
                    if opt.get("kind") == kind:
                        return opt
            return None

        if allow:
            chosen = _pick("allow_once", "allow_always") or next(
                (o for o in options if "allow" in str(o.get("kind", ""))), None
            )
            if chosen is None:  # no allow option offered — fail safe
                return {"outcome": "cancelled"}
        else:
            chosen = _pick("reject_once", "reject_always") or next(
                (o for o in options if "reject" in str(o.get("kind", ""))), None
            )
            if chosen is None:  # no explicit reject option — cancel
                return {"outcome": "cancelled"}
        return {"outcome": "selected", "optionId": chosen.get("optionId")}

    @staticmethod
    def _accumulate_usage(acc: dict[str, int], update: _AcpJsonObject) -> None:
        """Fold a ``session/update``'s ``_meta.usage`` into the turn accumulator.

        qwen reports token usage out-of-band on an ``agent_message_chunk`` update
        whose text is empty and whose ``_meta`` carries
        ``{"usage": {"inputTokens", "outputTokens", "totalTokens",
        "thoughtTokens", "cachedReadTokens"}}`` (see qwen-code
        ``MessageEmitter.emitUsageMetadata``). A single Omnigent turn can drive
        several internal model calls (tool loops), each emitting its own usage —
        so we **sum** across the turn rather than keep only the last; each API
        call bills its own full input, so summing matches actual cost.

        qwen's ``inputTokens`` (Gemini ``promptTokenCount``) is **inclusive of
        cached tokens**, but :func:`compute_llm_cost` expects ``input_tokens`` to
        be the *non-cached* portion (cached tokens bill at a lower rate). So we
        split ``cachedReadTokens`` out into ``cache_read_input_tokens`` and keep
        only the remainder in ``input_tokens`` — mirroring the codex executor.

        :param acc: The running per-turn accumulator (wire-shape keys), mutated
            in place. Absent of any usage update it stays empty.
        :param update: The ``session/update`` ``update`` object.
        """
        meta = update.get("_meta")
        if not isinstance(meta, dict):
            return
        usage = meta.get("usage")
        if not isinstance(usage, dict):
            return

        def _int(value: object) -> int:
            return int(value) if isinstance(value, (int, float)) else 0

        cached = _int(usage.get("cachedReadTokens"))
        # Non-cached input = prompt tokens minus the cached portion; clamp so a
        # malformed cached > input never drives the running total negative.
        non_cached = max(0, _int(usage.get("inputTokens")) - cached)
        acc["input_tokens"] = acc.get("input_tokens", 0) + non_cached
        acc["output_tokens"] = acc.get("output_tokens", 0) + _int(usage.get("outputTokens"))
        acc["total_tokens"] = acc.get("total_tokens", 0) + _int(usage.get("totalTokens"))
        if cached:
            acc["cache_read_input_tokens"] = acc.get("cache_read_input_tokens", 0) + cached

    @staticmethod
    def _image_blocks_from_content(content: object) -> list[_AcpJsonObject]:
        """Build ACP ``image`` prompt blocks from a message's ``input_image`` blocks.

        The runner resolves a ``file_id`` into an inline ``image_url`` (or
        ``file_data``) ``data:image/…;base64,…`` URI before the message reaches
        us; we peel that into ACP's ``{"type": "image", "mimeType", "data"}``
        shape. External URLs and non-image payloads are skipped (they're handled
        as text / markers by :meth:`_text_from_blocks`).

        :param content: A message's ``content`` (block list, or non-list → none).
        :returns: A list of ACP image content blocks (possibly empty).
        """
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

        The harness adapter passes a content **list** (rather than a plain
        string) whenever a message carries a non-text block — e.g. a file
        attachment becomes ``[{"type": "input_text", …}, {"type":
        "input_file", …}]``. ACP's ``session/prompt`` is text-only, so we
        fold each block into text:

        - ``input_text`` / ``output_text`` / ``text`` → the text verbatim.
        - ``input_file`` → the file's inlined content (fenced with a labeled
          ``--- attached file: <name> ---`` header/footer) when the runner
          resolved it into a text ``file_data`` data URI; otherwise a
          ``[attached file: <name>]`` marker so the attachment isn't silently
          dropped. The fence keeps the action request and the file body
          separate — bare-appending raw content derails weaker models into
          narrating tool calls as prose (full file delivery via ``file_id`` and
          audio input are deferred — see docs/QWEN_FOLLOWUPS.md).
        - ``input_image`` → handled out-of-band as a real ACP ``image`` prompt
          block (:meth:`_image_blocks_from_content`); this fold emits a
          ``[attached image: <name>]`` marker only when *emit_image_marker* is
          set (qwen lacks image capability), so the image isn't silently lost.

        Crucially, the block ``type`` is ``input_text`` (not ``text``): the
        previous ``type == "text"`` filter matched nothing, dropping the whole
        message — text and file alike — whenever an attachment was present.

        :param blocks: The message ``content`` list.
        :param emit_image_marker: When ``True``, append a ``[attached image:
            …]`` marker for each ``input_image`` (used when qwen can't accept a
            real image block); when ``False``, skip images here (the caller
            forwards them as ACP image blocks).
        :returns: The concatenated prompt text (may be empty).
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
                    # Fence the content with a labeled header/footer so the model
                    # reads it as an *attachment*, not as instructions. Bare-
                    # appending the raw text derails weaker models (notably
                    # qwen3-coder:free): they lose the tool-calling thread and
                    # narrate the shell command as prose instead of emitting a
                    # structured call. Fencing keeps the action request and the
                    # file body visually separate. See docs/QWEN_FOLLOWUPS.md.
                    parts.append(
                        f"--- attached file: {name} ---\n{inlined}\n--- end of {name} ---"
                    )
                else:
                    parts.append(f"[attached file: {name}]")
            elif btype == "input_image" and emit_image_marker:
                # Only when qwen can't take a real image block (capability off):
                # leave a marker so the image isn't silently dropped. When it
                # can, the image is sent via _image_blocks_from_content instead.
                name = block.get("filename") or block.get("file_id")
                parts.append(f"[attached image: {name}]" if name else "[attached image]")
            # input_audio: no audio over the ACP text prompt yet (deferred —
            # see docs/QWEN_FOLLOWUPS.md).
        return "\n".join(parts)

    @classmethod
    def _history_prefix(cls, prior: Sequence[object]) -> str:
        """Serialize prior conversation turns into a text prefix.

        On a *fresh* ACP session (the first turn of a newly spawned/respawned
        ``qwen --acp`` process, or after a ``Session not found`` reset) qwen
        holds none of the earlier conversation — its context lived in the dead
        subprocess. Since :meth:`run_turn` normally sends only the latest user
        turn (relying on the persistent session to retain history), we'd lose
        everything before the switch. Replaying the transcript as a labeled
        ``role: content`` block restores that context, mirroring
        ``ClaudeSDKExecutor._build_prompt``. A ``/model`` switch respawns the
        subprocess (see HarnessProcessManager), so this is what keeps a
        mid-conversation model change from dropping the thread.

        :param prior: The conversation turns *before* the latest user message
            (each an inner ``Message`` dict).
        :returns: A ``"Conversation so far: …"`` text block, or ``""`` when
            there is nothing to replay.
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
                # Reuse the block folder so prior file/image turns render the
                # same way they did when first sent (fenced files, markers).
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
        """Qwen executes the tool calls represented by ACP updates."""
        return True

    async def interrupt_session(self, session_key: str) -> bool:  # noqa: ARG002
        """Cancel the active Qwen prompt, falling back to process termination."""
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return False
        if self._session_id is not None:
            try:
                await self._notify(_AGENT_METHOD_SESSION_CANCEL, {"sessionId": self._session_id})
                return True
            except Exception as exc:  # noqa: BLE001
                logger.warning("qwen session/cancel failed; falling back to SIGTERM: %s", exc)
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
            return True
        return False

    def preserves_empty_initiating_message(self) -> bool:
        """Keep the initiating item identity even when its ACP prompt is empty."""
        return True

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """Run one turn (:meth:`_run_turn_body`), then keep the logins qwen refreshed."""
        # the logins are synced while the qwen
        # process runs (see _start_login_sync), so a token another session rotated is
        # picked up before this turn's refresh can spend it. Written back after every
        # turn too, so a killed or timed-out process loses at most the current turn.
        self._refresh_logins()
        try:
            async for event in self._run_turn_body(messages, tools, system_prompt, config):
                yield event
        finally:
            self._write_back_rotated_tokens()

    async def _run_turn_body(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """Run one turn of the Qwen agent loop via ACP.

        Sends a ``session/prompt`` request and yields events until the
        turn completes (``stopReason`` present in the response) or an
        error occurs.

        :param messages: Conversation history.
        :param tools: Tool specs (not passed directly to Qwen; Qwen uses
            its own tool registry — MCP bridging is TODO).
        :param system_prompt: Instructions for the session.
        :param config: Optional executor config (model override etc.).
        """
        # Captured for the Omnigent MCP relay set up lazily at session/new.
        self._omnigent_tools = tools or []
        try:
            # Lazily boot the subprocess. A missing/unspawnable ``qwen`` binary
            # raises here (FileNotFoundError / OSError) — surface it as a clean
            # ExecutorError instead of letting it escape the generator.
            if self._proc is None or self._proc.returncode is not None:
                self._write_back_rotated_tokens()
                await self._start_process()
            await self._ensure_initialized()
            session_id = await self._ensure_session()
        except (HarnessSandboxPreparationError, HarnessSandboxValidationError):
            raise
        except Exception as exc:  # noqa: BLE001
            yield ExecutorError(message=describe_exception(exc), retryable=False)
            return

        requested_model = config.model if config is not None and config.model else self._model
        try:
            await self._apply_model_override(session_id, requested_model)
        except Exception as exc:  # noqa: BLE001
            self._model_switch_supported = False
            logger.warning("qwen model switch failed: %s", exc)

        # A fresh ACP session (first turn of a new/respawned process, or after
        # a reset) holds no prior context. Captured before we flip the latch
        # below so we know whether to replay history into this turn.
        fresh_session = not self._system_prompt_sent

        candidate_id = messages[-1].get("input_item_id") if messages else None
        input_item_id = candidate_id if isinstance(candidate_id, str) else None

        # Build the prompt payload from the most recent user message.
        user_text = ""
        image_blocks: list[_AcpJsonObject] = []
        latest_user_idx: int | None = None
        for idx in range(len(messages) - 1, -1, -1):
            msg = messages[idx]
            role = msg.get("role", "") if isinstance(msg, dict) else ""
            if role == "user":
                latest_user_idx = idx
                content = msg.get("content", "") if isinstance(msg, dict) else ""
                if isinstance(content, str):
                    user_text = content
                elif isinstance(content, list):
                    # Forward attached images as real ACP image blocks when qwen
                    # supports them (vision models can then see them); otherwise
                    # fall back to a text marker so they aren't silently dropped.
                    if self._image_supported:
                        image_blocks = self._image_blocks_from_content(content)
                    user_text = self._text_from_blocks(
                        content, emit_image_marker=not self._image_supported
                    )
                break

        # On a fresh session, replay the prior conversation so a model switch
        # (which respawns the subprocess) or a session reset doesn't drop the
        # thread — qwen otherwise only ever sees this turn's latest message.
        # Skipped when there's nothing before the latest user turn (the genuine
        # first turn of a brand-new conversation). See :meth:`_history_prefix`.
        if fresh_session and latest_user_idx is not None and latest_user_idx > 0:
            history_prefix = self._history_prefix(messages[:latest_user_idx])
            user_text = f"{history_prefix}\n\nuser: {user_text}" if user_text else history_prefix

        # ACP has no system-prompt field, so fold it into the first turn's
        # user text. Without this the agent's persona / instructions (the
        # spec ``prompt:``) never reach qwen and it runs uninstructed. The
        # latch flips on any fresh session — even with an empty system prompt —
        # so a continuing session never re-replays history or re-folds.
        if fresh_session:
            if system_prompt:
                user_text = f"{system_prompt}\n\n{user_text}" if user_text else system_prompt
            self._system_prompt_sent = True

        # Text first, then any image blocks (ACP prompt is an ordered array).
        prompt_blocks: list[_AcpJsonObject] = []
        if user_text or not image_blocks:
            prompt_blocks.append({"type": "text", "text": user_text})
        prompt_blocks.extend(image_blocks)

        # Drain stale items from a prior turn. Notifications (no ``id``) are
        # safe to drop, but a server-initiated *request* left in the queue is
        # still awaiting a reply — answer it instead of discarding it, or qwen
        # blocks forever on a response that never comes.
        while not self._queue.empty():
            try:
                stale = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if isinstance(stale, dict) and stale.get("id") is not None and stale.get("method"):
                await self._respond_to_agent_request(stale)

        # Answering a stale request above can run real fs I/O, so emit its ToolCall
        # audit events into history rather than dropping them.
        while self._fs_events:
            yield self._fs_events.pop(0)

        # Send the turn — this is a JSON-RPC *request*, so we wait for
        # both streaming notifications AND the final response.
        self._rpc_id += 1
        req_id = self._rpc_id
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[_AcpJsonObject] = loop.create_future()
        self._pending[req_id] = fut

        prompt_request: _AcpJsonObject = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": _AGENT_METHOD_SESSION_PROMPT,
            "params": {
                "sessionId": session_id,
                "prompt": prompt_blocks,
                "_meta": {_META_INPUT_ITEM_ID: input_item_id},
            },
        }
        await self._send(prompt_request)

        # Idle-based deadline: reset on every inbound message (bottom of loop),
        # so it bounds time-without-progress, not total turn length — a long
        # human approval or slow stream won't trip a spurious timeout.
        deadline = loop.time() + _PROMPT_TIMEOUT_SECONDS
        accumulated_text: list[str] = []
        # Per-turn token usage, summed across qwen's per-call usage emissions
        # (see _accumulate_usage). Stays empty when qwen reports none.
        turn_usage: dict[str, int] = {}

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                yield ExecutorError(message="Timeout waiting for qwen response", retryable=True)
                return

            # Complete only once the future is resolved AND the queue is drained.
            # The reader resolves the future directly but enqueues chunks, and
            # the response trails the chunk stream — a bare fut.done() check
            # could return with chunks still buffered, truncating the response.
            if fut.done() and self._queue.empty():
                try:
                    response = fut.result()
                except Exception as exc:
                    logger.exception("qwen process response retrieval failed")
                    # The stdout reader sets an exception on the future when the
                    # subprocess dies. Surface it as a clean retryable error
                    # rather than letting it raise out of the generator.
                    self._session_id = None
                    self._system_prompt_sent = False
                    yield ExecutorError(message=f"qwen process error: {exc}", retryable=True)
                    return
                if "error" in response:
                    error_msg = response["error"].get("message", "Unknown ACP error")
                    # If the session was lost, reset so next turn creates a new
                    # one — and re-send the system prompt into that fresh session.
                    if "Session not found" in error_msg:
                        self._session_id = None
                        self._system_prompt_sent = False
                    yield ExecutorError(message=error_msg, retryable=True)
                    return
                # Successful completion. Attach the per-turn token usage qwen
                # reported over the stream (None when it reported none) and feed
                # the cost observer, mirroring the codex executor.
                usage = turn_usage or None
                if usage is not None:
                    _notify_usage_from_dict(model=self._model, usage=usage)
                final_text = "".join(accumulated_text)
                yield TurnComplete(response=final_text if final_text else "", usage=usage)
                return

            # Otherwise consume queued notifications.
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
                update_type = update.get("sessionUpdate", "")

                if update_type == _UPDATE_AGENT_MESSAGE_CHUNK:
                    # qwen rides per-call token usage on an agent_message_chunk
                    # with empty text + a populated _meta.usage, so fold usage
                    # before the text check (the usage-bearing chunk has none).
                    self._accumulate_usage(turn_usage, update)
                    content = update.get("content", {})
                    if isinstance(content, dict):
                        text = content.get("text", "")
                    else:
                        text = ""
                    if text:
                        accumulated_text.append(text)
                        yield TextChunk(text=text)

                elif update_type == _UPDATE_AGENT_THOUGHT_CHUNK:
                    content = update.get("content", {})
                    text = content.get("text", "") if isinstance(content, dict) else ""
                    if text:
                        yield ReasoningChunk(delta=text, event_type="reasoning_text")

                elif update_type == _UPDATE_TOOL_CALL:
                    call_id = update.get("toolCallId")
                    name = str(update.get("title") or update.get("kind") or "tool")
                    raw_input = update.get("rawInput")
                    if isinstance(call_id, str) and call_id:
                        self._tool_names[call_id] = name
                        yield ToolCallRequest(
                            name=name,
                            args=raw_input if isinstance(raw_input, dict) else {},
                            metadata={"call_id": call_id},
                        )

                elif update_type == _UPDATE_TOOL_CALL_UPDATE:
                    call_id = update.get("toolCallId")
                    status = update.get("status")
                    if isinstance(call_id, str) and status in (
                        _TOOL_STATUS_COMPLETED,
                        _TOOL_STATUS_FAILED,
                    ):
                        yield ToolCallComplete(
                            name=self._tool_names.pop(call_id, "tool"),
                            status=(
                                ToolCallStatus.SUCCESS
                                if status == _TOOL_STATUS_COMPLETED
                                else ToolCallStatus.ERROR
                            ),
                            result=update.get("content") or update.get("rawOutput"),
                            metadata={"call_id": call_id},
                        )

            elif notification.get("id") is not None and notification.get("method"):
                # Server-initiated request (e.g. session/request_permission):
                # permission goes through policy + elicitation; anything else
                # gets method-not-found. Blocks while the human decides.
                await self._respond_to_agent_request(notification)
                # Surface any fs ToolCall events the handler buffered so the
                # I/O shows in history.
                while self._fs_events:
                    yield self._fs_events.pop(0)

            # Inbound message = progress; reset the idle deadline. Runs after the
            # human-approval block above so a slow approval doesn't time out.
            deadline = loop.time() + _PROMPT_TIMEOUT_SECONDS

    def _login_codecs(self) -> dict[str, Any]:
        """The encrypted token file's codec, built once and only when that file was seeded."""
        if "mcp-oauth-tokens-v2.json" not in self._seeded_logins:
            return {}
        if self._v2_codec is None:
            from .sandbox import QwenEncryptedTokens  # noqa: FlagLocalImports

            self._v2_codec = QwenEncryptedTokens()
        return {"mcp-oauth-tokens-v2.json": self._v2_codec}

    def _refresh_logins(self) -> None:
        """Take logins other sessions or the host qwen (re-)authenticated since the seed."""
        if self._private_home is None:
            return
        from .sandbox import refresh_private_files  # noqa: FlagLocalImports

        refresh_private_files(
            self._private_home,
            Path.home() / ".qwen",
            self._seeded_logins,
            _QWEN_ROTATED_FILES,
            self._login_codecs(),
            adopt=tuple(_QWEN_ROTATED_FILES),
        )

    def _start_login_sync(self) -> None:
        """Sync logins with the owner's copies until :meth:`close`, from process start."""
        if self._private_home is None or (
            self._login_sync_task and not self._login_sync_task.done()
        ):
            return
        from .sandbox import sync_logins_periodically  # noqa: FlagLocalImports

        self._login_sync_task = asyncio.create_task(
            sync_logins_periodically(self._write_back_rotated_tokens)
        )

    def _write_back_rotated_tokens(self) -> None:
        """Sync refreshed logins between qwen's private home and the owner's."""
        if self._private_home is None:
            return
        from .sandbox import write_back_rotated_files  # noqa: FlagLocalImports

        write_back_rotated_files(
            self._private_home,
            Path.home() / ".qwen",
            self._seeded_logins,
            _QWEN_ROTATED_FILES,
            self._login_codecs(),
        )
        # Then take what other sessions or the host qwen refreshed meanwhile.
        self._refresh_logins()

    async def close_session(self, session_key: str) -> None:
        """Close a named session (no-op; sessions are per-process)."""

    async def close(self) -> None:
        """Terminate the qwen subprocess and clean up."""
        with contextlib.suppress(Exception):
            self._mcp.close()
        if self._login_sync_task:
            self._login_sync_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._login_sync_task
            self._login_sync_task = None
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

        # Release the fs-delegation OSEnvironment's helper subprocess, if one
        # was spawned for a delegated file op this session.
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
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except Exception:  # noqa: BLE001
                with contextlib.suppress(Exception):
                    _proc.kill_tree(self._proc)
            finally:
                self._proc = None
        self._write_back_rotated_tokens()

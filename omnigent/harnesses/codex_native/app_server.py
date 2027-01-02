"""Codex app-server process and JSON-RPC client for native TUI sessions."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import logging
import os
import re
import shlex
import signal
import socket
import sys
import tempfile
import threading
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, TypeAlias, cast

import psutil  # type: ignore[import-untyped]
import tomlkit
import websockets
from cachetools import TTLCache
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed

from omnigent._platform import IS_POSIX
from omnigent.models import model_catalog
from omnigent.telemetry.surface import CLIENT_SURFACE_ENV_VAR
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    from omnigent.onboarding.provider_config import ProviderEntry
    from omnigent.spec.types import AgentSpec, RetryPolicy

from omnigent.cli_invocation import cli_invocation
from omnigent.debug_logging import debug_event
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.codex_egress import CertificateFailure, detect_certificate_failure
from omnigent.harnesses.codex_native.bridge import (
    clear_certificate_failure,
    mirror_applied_codex_settings,
    read_codex_config_model,
    read_codex_home_config_effort,
    read_codex_home_config_model,
    read_unmirrored_codex_settings,
    record_certificate_failure,
    write_policy_hook_config,
)
from omnigent.harnesses.codex_native.diagnostics import collect_codex_startup_diagnostics
from omnigent.harnesses.codex_native.launch_args import (
    _merge_tables,
    _write_private_config,
    absolute_codex_path,
    canonical_codex_launch_args,
    codex_config_profile,
    codex_workspace_roots,
    materialize_codex_config_profile,
    read_codex_mcp_servers,
    reject_reserved_codex_transport_args,
    validate_codex_config_profile_state,
    without_codex_add_dirs,
    without_codex_config_profile,
    without_codex_positional_prompt,
)
from omnigent.harnesses.codex_native.process_registry import (
    CodexNativeProcessOwnerLock,
    acquire_codex_native_process_owner_lock,
    codex_native_process_alive_for_state_dir,
    codex_native_session_tag_cmdline_arg,
    reconcile_codex_native_process_registry,
    register_codex_native_process,
    unregister_codex_native_process,
)
from omnigent.harnesses.codex_native.stderr_diagnostics import (
    MAX_STDERR_RECORD_BYTES,
    CodexStderrDiagnostics,
    codex_app_server_diagnostic_env,
    report_capture_start_failure,
)
from omnigent.harnesses.codex_native.timeouts import (
    APP_SERVER_READY_TIMEOUT_SECONDS as _APP_SERVER_READY_TIMEOUT_SECONDS,
)
from omnigent.inner import _proc
from omnigent.inner._subprocess_lifecycle import subprocess_exited
from omnigent.inner.codex_executor import (
    _CODEX_ROUTER_HOOK_MODULE,
    _clean_codex_env,
    _codex_cli_version,
    _codex_home_config_source_from_env,
    _databricks_codex_auth_command,
    _databricks_codex_base_url,
    _databricks_codex_config_overrides,
    _find_codex_cli,
    _populate_codex_home_config,
    _provider_codex_config_overrides,
    codex_extended_catalog_requested,
    codex_minimal_config_requested,
    codex_router_bridge_dir,
    codex_router_hooks_settings,
    codex_router_session_id,
    codex_routing_hook_skip_reason,
    materialize_codex_provider_config,
    read_codex_model_catalog,
    write_codex_hooks_file,
    write_launch_model_catalog,
)
from omnigent.inner.databricks_executor import (
    _databricks_gateway_host,
    _read_databrickscfg_host,
)
from omnigent.models.codex_model_vocabulary import codex_spawn_model
from omnigent.native import native_bridge_common, policy_allow_cache
from omnigent.native.unprompted_tools import UNPROMPTED_OMNIGENT_TOOLS
from omnigent.process_logging import (
    DATA_DIR_ENV_VAR,
    harness_stderr_capture_enabled,
    log_info_once,
    log_once,
    redact_log_text,
)
from omnigent.util.reasoning_effort import (
    CODEX_NATIVE_EFFORTS,
    EFFORT_ORDER,
    clamp_effort_for_model,
    effort_for_model_switch,
)

_logger = logging.getLogger(__name__)

CodexMessage: TypeAlias = _JsonObject
CodexParams: TypeAlias = _JsonObject
# A bound app-server JSON-RPC request coroutine (``client.request`` or the
# SDK executor's ``_request``), so the trust helpers work over either transport.
CodexRequestFn = Callable[[str, CodexParams], Awaitable[CodexMessage]]

_CONNECT_RETRY_DELAY_SECONDS = 0.05
_EFFORT_CATALOG_TIMEOUT_SECONDS = 2.0
_EFFORT_REPAIR_WRITE_TIMEOUT_SECONDS = 2.0
_EFFORT_CONNECT_TIMEOUT_SECONDS = 2.0
_EFFORT_SETTINGS_UPDATE_TIMEOUT_SECONDS = 2.0
_EFFORT_CLOSE_TIMEOUT_SECONDS = 2.0
# Longest a session close waits for codex to reap the MCP servers it stops first.
_MCP_PRESTOP_TIMEOUT_SECONDS = 1.0
_MCP_PRESTOP_POLL_SECONDS = 0.02
_MODEL_PROVIDER_READ_TIMEOUT_SECONDS = 2.0
# Model discovery is a best-effort side process whose callers fall back to a
# cached or bundled catalog, so it keeps a short readiness budget.
_CONNECT_TIMEOUT_SECONDS = 10.0
# Initialization and model/list can stall after the listener becomes ready.
_MODEL_CATALOG_PROBE_TIMEOUT_SECONDS = 30.0
# Provider attribution is best-effort on the launch path, so it shares discovery's
# readiness budget; a probe that runs out falls back to the generated config.
_PROVIDER_CONFIG_PROBE_TIMEOUT_SECONDS = _CONNECT_TIMEOUT_SECONDS
_MODEL_DISCOVERY_CACHE_SECONDS = 300.0
_MODEL_DISCOVERY_STDERR_TAIL_BYTES = 64 * 1024
_MODEL_DISCOVERY_STDERR_LINE_CHARS = 500
_STDERR_CHUNK_LIMIT = 65536
# Codex state dbs in a CODEX_HOME (the suffix is codex's schema generation).
_CODEX_STATE_DB_GLOB = "state_*.sqlite"
_UDS_WEBSOCKET_HANDSHAKE_URI = "ws://localhost/rpc"
_MAX_WEBSOCKET_MESSAGE_SIZE_BYTES = 128 << 20
# Disable local keepalive so host stalls do not tear down Codex. A live but
# deadlocked app-server will no longer time out.
_APP_SERVER_PING_INTERVAL_SECONDS: float | None = None
# hooks.json filename written into the private CODEX_HOME registering the
# Omnigent policy hook. Codex discovers it as a ``user``-layer hook
# source on every config load (see codex hooks ``discover_handlers``).
_CODEX_HOOKS_FILE = "hooks.json"
# Module the codex policy command hook runs. Also the marker used to
# identify *our* hooks in ``hooks/list`` output so the trust step never
# auto-trusts unrelated hooks that the user's symlinked ``config.toml``
# might declare.
_POLICY_HOOK_MODULE = "omnigent.harnesses.codex_native.hook"
# Codex-side timeout for the policy hook subprocess. A TOOL_CALL/LLM_REQUEST
# ASK is now resolved server-side: ``POST /policies/evaluate`` parks the gate
# (URL-based elicitation) until a human answers or the deciding policy's
# ``ask_timeout`` elapses, and the hook's own request budget
# (``_EVALUATE_POLICY_TIMEOUT_S``) is a day to match. Codex must wait at least
# as long, or it kills the hook mid-park and the tool runs before the verdict
# arrives — exactly the bug that let sub-agent tool calls slip past the cost
# gate. Held at a day so the server-side ``ask_timeout`` is the single cap,
# mirroring claude-native's ``PermissionRequest`` hook (``timeout: 86400``).
_POLICY_HOOK_TIMEOUT_SECONDS = 86400
# Hook trust statuses that allow a hook to execute (see codex
# ``hook_trust_status``). Anything else means the hook is silently
# skipped — which for a policy gate is a fail-open we must reject.
_TRUSTED_HOOK_STATUSES = frozenset({"trusted", "managed"})
# Value of ``hooks/list``'s per-hook ``source`` for hooks a plugin supplies. The
# other values Codex reports are "user" and "project". Older Codex omits the
# field, so such hooks are never classed as plugin hooks.
_PLUGIN_HOOK_SOURCE = "plugin"
# Minimum codex CLI version whose ``hooks/list`` returns the
# ``currentHash`` / ``trustStatus`` fields the trust handshake needs.
# Below this codex never exposes those fields, so the policy hook can
# never be trusted (it just stays ``untrusted`` and is silently skipped)
# — we detect the old version up front and skip registration with a loud
# warning rather than crash startup on an un-trustable hook.
_MIN_POLICY_HOOK_CODEX_VERSION = (0, 129, 0)
# ``-c`` override that keeps codex's hooks feature on. A trusted project's
# ``.codex/config.toml`` can set ``[features] hooks = false``, which hides the
# Omnigent policy hook; the trust step then fails and the session runs with no
# policy enforcement. A ``-c`` override outranks every config layer.
_HOOKS_FEATURE_OVERRIDE_PREFIX = "features.hooks="
_BARE_PROFILE_NAME = re.compile(r"[A-Za-z0-9_-]+")
_HOOKS_FEATURE_ON_OVERRIDE = _HOOKS_FEATURE_OVERRIDE_PREFIX + "true"
# Minimum codex CLI version that accepts ``--dangerously-bypass-hook-trust``.
# Older binaries exit immediately on the unknown flag, so below this floor
# (including a version we could not parse) the flag is omitted and the
# interactive trust prompt may appear instead.
_MIN_BYPASS_HOOK_TRUST_CODEX_VERSION = (0, 131, 0)
# Codex rejects permission flags on remote resume starting with this release.
_MIN_REMOTE_RESUME_PERMISSION_GUARD_CODEX_VERSION = (0, 154, 0)
# Codex refuses turns on threads recorded under a provider other than its effective one.
_MIN_MODEL_PROVIDER_CHECK_CODEX_VERSION = (0, 166, 0)
_MODEL_MIGRATION_CATALOG_TIMEOUT_SECONDS = 3.0


class CodexAppServerSilentStartTimeout(RuntimeError):
    """Readiness timed out while the app-server process was alive but never initialized.

    Carries the timeout message; ``start()`` respawns the process once and
    turns a second occurrence into a plain ``RuntimeError``.
    """

    def __init__(
        self, message: str, recent_stderr_bytes: int, last_error_type: str | None = None
    ) -> None:
        super().__init__(message)
        # Bytes in the bounded ``recent_stderr`` tail, not the total emitted.
        self.recent_stderr_bytes = recent_stderr_bytes
        # Class name of the last failed probe, e.g. ``"ConnectionRefusedError"``.
        self.last_error_type = last_error_type


class _CodexAppServerStartupResourceUnavailable(RuntimeError):
    """The app-server exited before initialization on a temporary resource refusal."""


def _startup_resource_unavailable(recent_stderr: Sequence[str]) -> bool:
    """Recognize fatal local resource errors without retrying unrelated stderr warnings."""
    for raw_line in recent_stderr:
        line = raw_line.strip()
        if line.startswith("Thread spawn failed.: Os {") and "kind: WouldBlock," in line:
            return True
        if line.startswith("Error: ") and "Resource temporarily unavailable (os error " in line:
            return True
    return False


# Codex's whole stderr line when the selected model_provider has no table.
_MISSING_MODEL_PROVIDER_LINE = re.compile(r"Error: Model provider `([^`]+)` not found")


class CodexModelProviderMissingError(OmnigentError, RuntimeError):
    """Codex's config selects a model provider that it does not define.

    Coded ``HARNESS_NOT_CONFIGURED``: the ``[model_providers.X]`` table lives
    in the person's own Codex config, so only they can restore it, and a
    terminal start failure shows this message verbatim. Subclasses
    :class:`RuntimeError`, the error ``start()`` raises for an early exit.
    """

    def __init__(self, provider: str, config_path: Path) -> None:
        """
        :param provider: Missing provider id, e.g. ``"Databricks"``.
        :param config_path: Codex config the provider is bridged from, e.g.
            ``Path.home() / ".codex" / "config.toml"``.
        """
        try:
            shown_path = f"~/{config_path.relative_to(Path.home())}"
        except ValueError:
            shown_path = str(config_path)
        super().__init__(
            f"Codex config {shown_path} has no [model_providers.{provider}] table "
            "for the selected model provider. Restore it, or pick another provider "
            "with `omnigent setup`.",
            code=ErrorCode.HARNESS_NOT_CONFIGURED,
        )
        self.provider = provider


def _missing_model_provider(stderr_lines: Sequence[str]) -> str | None:
    """
    Return the provider id Codex reported missing at startup, if any.

    Only the bare form counts: ``error loading default config after config
    error: ...`` is a legacy-profile failure with a different remedy.

    :param stderr_lines: Recent app-server stderr lines, oldest first.
    :returns: The provider id, e.g. ``"Databricks"``, or ``None``.
    """
    for line in reversed(stderr_lines):
        match = _MISSING_MODEL_PROVIDER_LINE.fullmatch(line.strip())
        if match is not None:
            return match.group(1)
    return None


@dataclass(frozen=True)
class _CodexModelDiscoveryProcess:
    """Short-lived Codex process, its bounded stderr drain and crash-reap registration."""

    process: asyncio.subprocess.Process
    stderr_tail: asyncio.Task[str]
    registry_tag: str | None = None
    owner_lock: CodexNativeProcessOwnerLock | None = None


def _string_object_dict(value: object) -> _JsonObject | None:
    """Return *value* as a string-keyed object mapping when valid."""
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        return None
    return cast("_JsonObject", value)


def _object_list(value: object) -> list[object] | None:
    """Return *value* as an object list when valid."""
    if not isinstance(value, list):
        return None
    return cast("list[object]", value)


def _format_codex_version(version: tuple[int, int, int] | None) -> str:
    """
    Render a parsed codex version tuple for log / error messages.

    :param version: Version tuple, e.g. ``(0, 129, 0)``, or ``None`` when
        the version could not be determined.
    :returns: A dotted string, e.g. ``"0.129.0"``, or ``"unknown"`` for
        ``None``.
    """
    if version is None:
        return "unknown"
    return ".".join(str(part) for part in version)


#: Pre-approve self-compaction and the unprompted Omnigent tools. Automation creates and
# updates still pass through Omnigent's server-side approval policies.
_FRAMEWORK_APPROVED_TOOLS: tuple[str, ...] = (
    "sys_session_compact",
    "sys_scheduled_task_create",
    "sys_scheduled_task_update",
    *UNPROMPTED_OMNIGENT_TOOLS,
)

#: Additionally pre-approved for an auto-harness Smart Routing session, whose
#: spawns the router may move onto the counterpart harness family: these four
#: carry out that cross-harness redirect end to end — discover the agent, start
#: the routed child, deliver the task, collect its result. Without the last one
#: the redirect stalls on an approval prompt nobody is watching. A plain or
#: pinned session can never receive a redirect, so it gets none of them and its
#: approval surface stays a plain codex session's. Mirrors the claude-native
#: ``_ROUTED_SPAWN_ALLOWED_TOOLS`` gate.
_ROUTED_SPAWN_APPROVED_TOOLS: tuple[str, ...] = (
    "sys_session_create",
    "sys_agent_list",
    "sys_session_send",
    "sys_read_inbox",
)


def framework_approved_tools(*, routed_spawns: bool) -> tuple[str, ...]:
    """
    Name the Omnigent tools this session pre-approves in codex.

    :param routed_spawns: ``True`` for an auto-harness Smart Routing session,
        which also needs the cross-harness redirect toolkit.
    :returns: Tool names, each once, in the order their approval tables are written.
    """
    if not routed_spawns:
        return _FRAMEWORK_APPROVED_TOOLS
    # Codex rejects a config that defines one tool's table twice.
    return tuple(dict.fromkeys((*_FRAMEWORK_APPROVED_TOOLS, *_ROUTED_SPAWN_APPROVED_TOOLS)))


def _user_prompted_tools(mcp_servers: _JsonObject) -> frozenset[str]:
    """
    Return the unprompted Omnigent tools the user's Codex config sets to ``prompt``.

    No Omnigent release wrote such a setting into the user's config, so it is the user's
    own choice rather than a stale generated table, which the generated config replaces.

    :param mcp_servers: Source MCP inventory, e.g. ``{"omnigent": {"tools":
        {"sys_timer_set": {"approval_mode": "prompt"}}}}``.
    :returns: Tool names, e.g. ``frozenset({"sys_timer_set"})``.
    """
    server = mcp_servers.get("omnigent")
    tools = server.get("tools") if isinstance(server, dict) else None
    if not isinstance(tools, dict):
        return frozenset()
    return frozenset(
        name
        for name in UNPROMPTED_OMNIGENT_TOOLS
        if isinstance(tools.get(name), dict) and tools[name].get("approval_mode") == "prompt"
    )


def _codex_mcp_server_config_section(
    bridge_dir: Path,
    python_executable: str | None = None,
    *,
    routed_spawns: bool = False,
    prompted: Collection[str] = (),
) -> str:
    """
    Build the generated Codex MCP server TOML section.

    :param bridge_dir: Bridge directory containing ``bridge.json`` and
        ``tool_relay.json``.
    :param python_executable: Python executable for serve-mcp, e.g.
        ``"/path/to/.venv/bin/python"``. ``None`` uses
        :data:`sys.executable`.
    :param routed_spawns: ``True`` for an auto-harness Smart Routing session,
        which pre-approves the cross-harness redirect tools too.
    :param prompted: Tools to keep at ``prompt``, from :func:`_user_prompted_tools`.
    :returns: TOML text for ``[mcp_servers.omnigent]`` and its
        framework-managed tool approvals.
    """
    python = python_executable or sys.executable
    args = [
        "-I",
        "-m",
        "omnigent.harnesses.claude_native.bridge",
        "serve-mcp",
        "--bridge-dir",
        str(bridge_dir),
    ]
    args_toml = ", ".join(json.dumps(a) for a in args)
    approvals = "\n".join(
        f"[mcp_servers.omnigent.tools.{tool}]\n"
        f'approval_mode = "{"prompt" if tool in prompted else "approve"}"\n'
        for tool in framework_approved_tools(routed_spawns=routed_spawns)
    )
    relay_data_dir = native_bridge_common.native_bridge_data_dir()
    return (
        f"[mcp_servers.omnigent]\n"
        f"command = {json.dumps(python)}\n"
        f"args = [{args_toml}]\n"
        f"env = {{ {DATA_DIR_ENV_VAR} = {json.dumps(str(relay_data_dir))} }}\n\n"
        f"{approvals}"
    )


# Top-level ``model_reasoning_effort = "<value>"`` line, capturing the value so
# it can be clamped to one the pinned model accepts. Tolerates a trailing comment.
_EFFORT_KEY_RE = re.compile(r'^(\s*model_reasoning_effort\s*=\s*")([^"]*)("\s*(?:#.*)?)$')


def _pin_codex_config_model(codex_home: Path, model: str) -> None:
    """
    Write *model* as the top-level ``model`` key in the session config.toml.

    The per-session ``config.toml`` starts as a copy of the user's shared
    one, so its ``model`` line is whatever the user last ran — NOT this
    session's launch model. The forwarder mirrors that file into
    ``model_override`` and the cost gate's hook reads it, so without this
    seed a per-dispatch model override is silently misreported (live-caught:
    a child launched on ``databricks-gpt-5-4-mini`` was mirrored back as the
    shared file's stale ``gpt-5.5``). An in-TUI ``/model`` later overwrites
    the same line, so user switches still win.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param model: Validated model id to pin.
    """
    from omnigent.util.reasoning_effort import clamp_effort_for_model

    config_path = codex_home / "config.toml"
    _materialize_config_symlink(config_path)
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    pin_line = f"model = {json.dumps(model)}"
    lines = existing.splitlines()
    replaced = False
    for i, line in enumerate(lines):
        if line.startswith("["):
            break
        if re.match(r"^model\s*=", line):
            lines[i] = pin_line
            replaced = True
            continue
        # The config copies the user's default effort (e.g. xhigh), which the
        # pinned model may reject (GLM has no xhigh). Clamp it to a value the
        # model accepts rather than 400 the turn.
        effort_match = _EFFORT_KEY_RE.match(line)
        if effort_match:
            clamped = clamp_effort_for_model(effort_match.group(2), model)
            if clamped and clamped != effort_match.group(2):
                lines[i] = f"{effort_match.group(1)}{clamped}{effort_match.group(3)}"
    if not replaced:
        lines.insert(0, pin_line)
    config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _pin_codex_config_effort(codex_home: Path, effort: str, model: str | None) -> None:
    """
    Write *effort* as the top-level ``model_reasoning_effort`` in the session config.

    Like the model line, the copied ``model_reasoning_effort`` is whatever the
    user last ran — NOT this session's persisted effort. Both the app-server
    and the ``--remote`` TUI read this file when the thread is created, so
    without the seed a session created or forked with an explicit effort runs
    (and its TUI footer reports) the shared default until a web turn re-applies
    it via ``thread/settings/update``. An in-TUI ``/effort`` later overwrites
    the same line, so user switches still win.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param effort: Validated effort to pin, e.g. ``"ultra"``.
    :param model: Pinned model id, or ``None``; the effort is clamped to a
        level that model accepts (GLM has no ``xhigh``).
    """
    from omnigent.util.reasoning_effort import clamp_effort_for_model

    config_path = codex_home / "config.toml"
    _materialize_config_symlink(config_path)
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    clamped = clamp_effort_for_model(effort, model) or effort
    pin_line = f"model_reasoning_effort = {json.dumps(clamped)}"
    lines = existing.splitlines()
    replaced = False
    for i, line in enumerate(lines):
        if line.startswith("["):
            break
        # Rewrite the value in place so the line's indentation and trailing
        # comment survive, as the model pin's clamp does; a value the regex
        # cannot parse (e.g. single-quoted) is replaced wholesale.
        effort_match = _EFFORT_KEY_RE.match(line)
        if effort_match:
            lines[i] = f"{effort_match.group(1)}{clamped}{effort_match.group(3)}"
            replaced = True
            break
        if re.match(r"^\s*model_reasoning_effort\s*=", line):
            lines[i] = pin_line
            replaced = True
            break
    if not replaced:
        lines.insert(0, pin_line)
    config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _materialize_config_symlink(config_path: Path) -> None:
    """
    Replace a symlinked session ``config.toml`` with a private copy.

    Same dance as the MCP injection: never edit the user's real config.toml
    through the link.

    :param config_path: The session config path, e.g. ``CODEX_HOME/config.toml``.
    """
    if not config_path.is_symlink():
        return
    target = config_path.resolve()
    config_path.unlink()
    if target.is_file():
        import shutil

        shutil.copy2(target, config_path)


_NO_INSTRUCTION_BASE_OVERRIDE = object()


def _sync_codex_developer_instructions(
    codex_home: Path,
    instructions: str | None,
    *,
    use_current_base: bool = False,
    preserve_current_edit: bool = False,
    base_override: object = _NO_INSTRUCTION_BASE_OVERRIDE,
    previous_instructions: str | None = None,
) -> None:
    """Synchronize the agent's authored instructions in the private Codex config.

    Codex's top-level ``developer_instructions`` setting is additive to its
    built-in operating instructions. The collaboration-mode field is not: a
    non-null value replaces the mode's defaults. The private session config
    therefore stores the user's original value in a sidecar, then derives the
    active value from that base on every launch. A launch that carries agent
    instructions appends them to that base; a launch without them restores the
    base alone.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param instructions: The agent's raw authored instructions
        (``AgentSpec.instructions``) for this launch, or ``None``.
    :param use_current_base: Compose from the current config value without
        replacing the saved user base. Profile startup uses this after
        materializing the selected profile layer.
    :param preserve_current_edit: If the current value differs from the last
        value written by this helper, promote it to the saved user base before
        restoring that base. Profile startup uses this before changing layers.
    :param base_override: Migrated user base to journal atomically with the
        config update. Ignored once an instruction journal exists.
    :param previous_instructions: Agent instructions expected in a legacy
        pre-journal value while restoring its user base.
    :returns: None.
    """
    addition = instructions.strip() if instructions else ""
    previous_addition = previous_instructions.strip() if previous_instructions else addition
    config_path = codex_home / "config.toml"
    state_path = codex_home / ".omnigent-developer-instructions-state.toml"
    legacy_base_path = codex_home / ".omnigent-developer-instructions-base"
    if config_path.is_symlink():
        target = config_path.resolve()
        config_path.unlink()
        if target.is_file():
            import shutil

            shutil.copy2(target, config_path)
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    try:
        document = tomlkit.parse(existing) if existing else tomlkit.document()
    except Exception:
        _logger.warning(
            "Could not synchronize native Codex agent instructions: invalid private config",
            exc_info=True,
        )
        return
    current = document.get("developer_instructions")
    if current is not None and not isinstance(current, str):
        _logger.warning(
            "Could not synchronize native Codex agent instructions: "
            "developer_instructions is not a string"
        )
        return
    current_base = current.strip() if isinstance(current, str) else ""
    if state_path.exists():
        try:
            state = tomlkit.parse(state_path.read_text()).unwrap()
        except tomlkit.exceptions.TOMLKitError as error:
            raise ValueError(f"Invalid Codex developer-instruction state: {state_path}") from error
        if not all(isinstance(state.get(key), str) for key in ("base", "applied")):
            raise ValueError(f"Invalid Codex developer-instruction state: {state_path}")
        base = state["base"]
        if "pending" in state:
            if not isinstance(state["pending"], str):
                raise ValueError(f"Invalid Codex developer-instruction state: {state_path}")
            if current_base not in (state["applied"], state["pending"]):
                raise ValueError(
                    "Codex developer instructions changed during an incomplete update: "
                    f"{state_path}"
                )
        elif preserve_current_edit and current_base != state["applied"]:
            applied = state["applied"]
            if applied and current_base.startswith(f"{applied}\n\n"):
                appended = current_base[len(applied) :].strip()
                base = f"{base}\n\n{appended}" if base else appended
            else:
                base = current_base
    elif base_override is not _NO_INSTRUCTION_BASE_OVERRIDE:
        if not isinstance(base_override, str):
            raise TypeError("Codex developer-instruction base override must be a string")
        base = base_override
    elif legacy_base_path.exists():
        base = legacy_base_path.read_text(encoding="utf-8")
        if preserve_current_edit:
            generated_active = (
                f"{base}\n\n{previous_addition}"
                if base and previous_addition
                else base or previous_addition
            )
            if generated_active and current_base.startswith(f"{generated_active}\n\n"):
                appended = current_base[len(generated_active) :].strip()
                base = f"{base}\n\n{appended}" if base else appended
            elif current_base not in {base, generated_active}:
                base = current_base
    else:
        base = current_base
        # A previous Omnigent build may have appended the same instructions
        # without writing the sidecar. Recover the user-authored
        # prefix instead of permanently capturing the combined value as base.
        if addition and base == addition:
            base = ""
        elif addition and base.endswith(f"\n\n{addition}"):
            base = base[: -len(addition)].rstrip()
    composition_base = current_base if use_current_base else base
    active = (
        f"{composition_base}\n\n{addition}"
        if composition_base and addition
        else composition_base or addition
    )
    if active:
        document["developer_instructions"] = active
    elif "developer_instructions" in document:
        del document["developer_instructions"]
    pending_state = tomlkit.dumps({"base": base, "applied": current_base, "pending": active})
    final_state = tomlkit.dumps({"base": base, "applied": active})
    _write_private_config(state_path, pending_state)
    _write_private_config(config_path, tomlkit.dumps(document))
    _write_private_config(state_path, final_state)


def _migrate_profile_instruction_base(
    codex_home: Path,
    source_home: Path,
    state: dict[str, object],
    agent_instructions: str | None,
) -> object:
    """Move developer instructions out of profile state written by older builds."""
    base = state.get("base")
    applied = state.get("applied")
    if not isinstance(base, dict) or not isinstance(applied, dict):
        return _NO_INSTRUCTION_BASE_OVERRIDE
    old_base = base.get("developer_instructions")
    old_applied = applied.get("developer_instructions")
    if "developer_instructions" not in applied:
        return _NO_INSTRUCTION_BASE_OVERRIDE
    base_path = codex_home / ".omnigent-developer-instructions-base"
    saved_base = base_path.read_text(encoding="utf-8") if base_path.exists() else ""
    config_path = codex_home / "config.toml"
    document = tomlkit.parse(config_path.read_text()) if config_path.exists() else {}
    current = document.get("developer_instructions")
    current_instructions = current.strip() if isinstance(current, str) else ""
    candidate = old_base.strip() if isinstance(old_base, str) else ""
    applied_instructions = old_applied.strip() if isinstance(old_applied, str) else ""
    addition = agent_instructions.strip() if agent_instructions else ""
    generated_values = {applied_instructions, saved_base}
    generated_active_values: set[str] = set()
    if addition:
        generated_active_values = {
            f"{value}\n\n{addition}" if value else addition
            for value in (applied_instructions, saved_base)
        }
        generated_values.update(generated_active_values)
    generated = current_instructions in generated_values
    appended_edit = next(
        (
            current_instructions[len(value) :].strip()
            for value in generated_active_values
            if value and current_instructions.startswith(f"{value}\n\n")
        ),
        "",
    )
    if (
        (generated or appended_edit)
        and saved_base
        and (candidate == saved_base or candidate.startswith(f"{saved_base}\n\n"))
    ):
        source_path = source_home / "config.toml"
        try:
            source = tomlkit.parse(source_path.read_text()) if source_path.exists() else {}
        except (OSError, tomlkit.exceptions.TOMLKitError) as error:
            raise ValueError(
                f"Cannot migrate Codex profile instructions from {source_path}"
            ) from error
        else:
            source_instructions = source.get("developer_instructions")
            candidate = source_instructions.strip() if isinstance(source_instructions, str) else ""
    if appended_edit:
        candidate = f"{candidate}\n\n{appended_edit}" if candidate else appended_edit
    elif not generated:
        candidate = current_instructions
    return candidate


_NO_PROFILE_INSTRUCTIONS = object()


def _selected_profile_instructions(
    source_home: Path,
    profile: str | None,
    codex_version: tuple[int, int, int] | None,
) -> object:
    """Read a selected profile's instruction value for interrupted-start recovery."""
    if profile is None:
        return _NO_PROFILE_INSTRUCTIONS
    if codex_version is None or codex_version >= (0, 134, 0):
        document = tomlkit.parse((source_home / f"{profile}.config.toml").read_text()).unwrap()
    else:
        source_path = source_home / "config.toml"
        source = tomlkit.parse(source_path.read_text()).unwrap() if source_path.exists() else {}
        profiles = source.get("profiles")
        document = profiles.get(profile) if isinstance(profiles, dict) else None
        if not isinstance(document, dict):
            raise ValueError(f"Codex config profile {profile!r} does not exist")
    if not isinstance(document, dict):
        return _NO_PROFILE_INSTRUCTIONS
    value = document.get("developer_instructions", _NO_PROFILE_INSTRUCTIONS)
    return value.strip() if isinstance(value, str) else value


def _materialize_codex_profile_for_start(
    codex_home: Path,
    source_home: Path,
    profile: str | None,
    *,
    codex_version: tuple[int, int, int] | None,
    agent_instructions: str | None = None,
) -> bool:
    """Materialize one profile after restoring the prior instruction base.

    The profile and developer-instruction sidecars both derive ``config.toml``.
    Restore the previous instruction base before changing profile layers, then
    tell the caller to capture the newly selected layer before appending this
    launch's agent instructions.

    :returns: Whether agent instructions should compose from the materialized
        profile layer while retaining the separately saved user base.
    """
    profile_state_path = codex_home / ".omnigent-config-profile.toml"
    profile_state_exists = profile_state_path.exists()
    compose_profile_instructions = profile is not None or profile_state_exists
    selected_instructions = _selected_profile_instructions(source_home, profile, codex_version)
    migrated_instruction_base: object = _NO_INSTRUCTION_BASE_OVERRIDE
    if profile_state_exists:
        validate_codex_config_profile_state(codex_home)
        try:
            state = tomlkit.parse(profile_state_path.read_text()).unwrap()
        except tomlkit.exceptions.TOMLKitError:
            state = None
        if isinstance(state, dict):
            state_is_valid = all(
                isinstance(state.get(key), dict) for key in ("base", "applied")
            ) and ("pending" not in state or isinstance(state["pending"], dict))
            if state_is_valid:
                migrated_instruction_base = _migrate_profile_instruction_base(
                    codex_home, source_home, state, agent_instructions
                )
    if compose_profile_instructions:
        config_path = codex_home / "config.toml"
        try:
            current_config = tomlkit.parse(config_path.read_text()) if config_path.exists() else {}
        except tomlkit.exceptions.TOMLKitError:
            current_config = {}
        current_instructions = current_config.get("developer_instructions")
        current_matches_profile = isinstance(current_instructions, str) and (
            current_instructions.strip() == selected_instructions
        )
        _sync_codex_developer_instructions(
            codex_home,
            None,
            preserve_current_edit=(
                migrated_instruction_base is _NO_INSTRUCTION_BASE_OVERRIDE
                and not current_matches_profile
            ),
            base_override=migrated_instruction_base,
            previous_instructions=agent_instructions,
        )
    materialize_codex_config_profile(
        codex_home,
        source_home,
        profile,
        codex_version=codex_version,
    )
    return compose_profile_instructions


def _codex_model_catalog_entry(catalog: object, model: str) -> dict[str, object] | None:
    """Return the catalog entry naming *model*, across both Codex schemas."""
    if isinstance(catalog, dict):
        models = catalog.get("models")
    else:
        models = catalog
    if not isinstance(models, list):
        return None
    from omnigent.models.codex_model_vocabulary import comparable_model_id

    model_key = comparable_model_id(model)
    for entry in models:
        if not isinstance(entry, dict):
            continue
        names = (entry.get("slug"), entry.get("id"), entry.get("model"))
        if not any(
            isinstance(name, str) and comparable_model_id(name) == model_key for name in names
        ):
            continue
        return entry
    return None


def _codex_model_upgrade_target(catalog: object, model: str) -> str | None:
    """Return Codex's replacement for *model*, when the catalog declares one."""
    entry = _codex_model_catalog_entry(catalog, model)
    if entry is None:
        return None
    upgrade_info = entry.get("upgradeInfo")
    if isinstance(upgrade_info, dict):
        target = upgrade_info.get("model") or upgrade_info.get("id")
    else:
        upgrade = entry.get("upgrade")
        if isinstance(upgrade, dict):
            target = upgrade.get("model") or upgrade.get("id")
        else:
            target = upgrade
    if not isinstance(target, str):
        return None
    from omnigent.models.codex_model_vocabulary import comparable_model_id

    if target and comparable_model_id(target) != comparable_model_id(model):
        return target
    return None


def clamp_codex_effort_for_model(
    effort: str | None, model: str | None, catalog: object
) -> str | None:
    """Apply gateway caps, then choose the nearest advertised effort, with ties downward.

    Codex's catalog cannot lift a deployment's backend restrictions. Accept
    both ``model/list`` and ``codex debug models`` catalogs; missing or unusable
    capabilities retain the gateway-capped effort, never another model's ladder.
    """
    effort = clamp_effort_for_model(effort, model)
    if effort is None or model is None:
        return effort
    entry = _codex_model_catalog_entry(catalog, model)
    if entry is None:
        return effort
    levels = entry.get("supportedReasoningEfforts", entry.get("supported_reasoning_levels"))
    if not isinstance(levels, list):
        return effort
    advertised = [
        level.get("reasoningEffort", level.get("effort"))
        for level in levels
        if isinstance(level, dict)
    ]
    supported = [
        value
        for value in EFFORT_ORDER
        if value in advertised and clamp_effort_for_model(value, model) == value
    ]
    if not supported or effort in supported or effort not in EFFORT_ORDER:
        return effort
    target = EFFORT_ORDER.index(effort)
    resolved = min(supported, key=lambda value: abs(EFFORT_ORDER.index(value) - target))
    log_once(
        _logger,
        logging.INFO,
        "Adjusted Codex reasoning effort for model %s: %s -> %s",
        model,
        effort,
        resolved,
    )
    return resolved


_effort_catalog_cache: TTLCache[str, list[_JsonObject]] = TTLCache(maxsize=128, ttl=60.0)
# Models a fresh catalog lacked, so an unlisted model does not refetch on every turn.
_effort_catalog_misses: TTLCache[str, set[str]] = TTLCache(maxsize=128, ttl=60.0)


async def resolve_codex_effort_for_model(
    client: CodexAppServerClient,
    effort: str | None,
    model: str | None,
    *,
    transport: str | None = None,
) -> str:
    """Resolve against live capabilities, reusing successful discovery for one minute.

    A transport key lets successive turn clients share the catalog for their
    app-server. New server transports and expired entries fetch fresh rows;
    discovery failures are never cached. Explicit levels retain the gateway
    fallback; resets raise without a discoverable model default because Codex
    treats a null effort in ``thread/settings/update`` as unchanged.
    """
    catalog = _effort_catalog_cache.get(transport) if transport is not None else None
    if (
        catalog is not None
        and transport is not None
        and model
        and _codex_model_catalog_entry(catalog, model) is None
        and model not in _effort_catalog_misses.get(transport, ())
    ):
        catalog = None  # The cached rows may predate this model, so refetch them.
    if model and catalog is None:
        try:
            catalog = await asyncio.wait_for(
                list_codex_model_options(client, include_hidden=True),
                timeout=_EFFORT_CATALOG_TIMEOUT_SECONDS,
            )
            # Empty startup catalogs can recover; retry instead of hiding later metadata.
            if transport is not None and catalog:
                _effort_catalog_cache[transport] = catalog
                if _codex_model_catalog_entry(catalog, model) is None:
                    _effort_catalog_misses.setdefault(transport, set()).add(model)
        except Exception:  # noqa: BLE001 — discovery must not prevent a turn
            log_once(
                _logger,
                logging.WARNING,
                "Could not read Codex model capabilities for effort validation (transport=%s)",
                transport,
                exc_info=True,
            )
    if effort is None:
        entry = _codex_model_catalog_entry(catalog, model) if model else None
        if entry is None:
            # Name the cause, since an unreachable server and an unlisted model differ.
            raise ValueError(
                "Could not read the Codex model catalog to resolve the default effort"
                if model and catalog is None
                else f"Codex model capabilities unavailable for {model!r}"
            )
        default = entry.get("defaultReasoningEffort", entry.get("default_reasoning_level"))
        if not isinstance(default, str) or not default:
            raise ValueError("Codex model catalog did not provide a default reasoning effort")
        effort = default
    return clamp_codex_effort_for_model(effort, model, catalog) or effort


def _codex_model_upgrade_metadata_is_malformed(entry: dict[str, object]) -> bool:
    """Return whether declared migration metadata lacks a usable target."""
    upgrade_info = entry.get("upgradeInfo")
    if upgrade_info is not None:
        if not isinstance(upgrade_info, dict):
            return True
        target = upgrade_info.get("model") or upgrade_info.get("id")
        return not isinstance(target, str) or not target

    upgrade = entry.get("upgrade")
    if upgrade is None:
        return False
    if isinstance(upgrade, str):
        return not upgrade
    if isinstance(upgrade, dict):
        target = upgrade.get("model") or upgrade.get("id")
        return not isinstance(target, str) or not target
    return True


def _acknowledge_codex_model_migration(codex_home: Path, model: str, target: str) -> None:
    """Suppress one model-migration prompt in a private runner-owned config."""
    config_path = codex_home / "config.toml"
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    document = tomlkit.parse(existing) if existing else tomlkit.document()
    notice = document.get("notice")
    if notice is None:
        notice = tomlkit.table()
        document["notice"] = notice
    migrations = notice.get("model_migrations")
    if migrations is None:
        migrations = tomlkit.table()
        notice["model_migrations"] = migrations
    migrations[model] = target
    config_path.write_text(tomlkit.dumps(document), encoding="utf-8")


def _inject_mcp_server_config(
    codex_home: Path,
    bridge_dir: Path,
    python_executable: str | None = None,
    *,
    mcp_servers: _JsonObject,
    routed_spawns: bool = False,
) -> None:
    """
    Refresh user MCPs and inject Omnigent's relay into the private config.

    Writes a ``[mcp_servers.omnigent]`` section that points Codex
    at the ``serve-mcp`` subprocess. This supplements the ``-c``
    overrides (which ``codex app-server`` may not honor) by writing
    directly to the config file. The write is idempotent so terminal
    relaunches do not corrupt TOML with duplicate table headers.

    :param codex_home: Private per-session CODEX_HOME directory.
    :param bridge_dir: Bridge directory containing ``bridge.json``
        and ``tool_relay.json``.
    :param python_executable: Python executable for serve-mcp.
        ``None`` uses :data:`sys.executable`.
    :param mcp_servers: Current source-owned MCP inventory, including profile overrides.
    :param routed_spawns: ``True`` for an auto-harness Smart Routing session,
        which pre-approves the cross-harness redirect tools too.
    :returns: None.
    """
    config_path = codex_home / "config.toml"
    document = (
        tomlkit.parse(config_path.read_text(encoding="utf-8"))
        if config_path.exists()
        else tomlkit.document()
    )
    # Replace, rather than merge, so deleted servers and fields do not survive.
    servers = {name: config for name, config in mcp_servers.items() if name != "omnigent"}
    document.pop("mcp_servers", None)
    if servers:
        document["mcp_servers"] = servers
    updated = tomlkit.dumps(document).rstrip()
    section = _codex_mcp_server_config_section(
        bridge_dir,
        python_executable,
        routed_spawns=routed_spawns,
        prompted=_user_prompted_tools(mcp_servers),
    )
    rendered = f"{updated}\n\n{section}" if updated else section
    _write_private_config(config_path, rendered)


class CodexAppServerResponseError(RuntimeError):
    """Structured JSON-RPC error returned by the Codex app-server."""

    def __init__(self, error: object) -> None:
        """Preserve the JSON-RPC code and message while remaining a RuntimeError."""
        self.error = error
        self.code: int | None = None
        self.message: str | None = None
        if isinstance(error, dict):
            code = error.get("code")
            message = error.get("message")
            self.code = code if isinstance(code, int) else None
            self.message = message if isinstance(message, str) else None
        super().__init__(str(error))


#: Codex ``-32600`` messages for a thread with no active turn at all. The
#: superseded-turn rejection (``expected active turn id ... but found ...``) is
#: separate because a newer turn is still live there.
_NO_ACTIVE_TURN_MESSAGES = frozenset({"no active turn to steer", "no active turn to interrupt"})


def is_stale_active_turn_error(error: CodexAppServerResponseError) -> bool:
    """Whether Codex rejected a turn id that ended or was replaced.

    Codex 0.154.0 returns ``-32600`` with no ``data`` for these errors, so this
    depends on its steer/interrupt message wording, including quoted turn ids.

    :param error: Structured JSON-RPC response error.
    :returns: ``True`` only for an ended or superseded active turn.
    """
    if error.code != -32600 or error.message is None:
        return False
    message = error.message.strip().casefold()
    return message in _NO_ACTIVE_TURN_MESSAGES or (
        "expected active turn id" in message and "but found" in message
    )


def is_no_active_turn_error(error: CodexAppServerResponseError) -> bool:
    """Whether Codex rejected because the thread has no active turn at all.

    This is the subset of :func:`is_stale_active_turn_error` where the turn
    genuinely ended. It excludes the superseded-turn rejection (``expected
    active turn id ... but found ...``), where a newer turn is still live.

    :param error: Structured JSON-RPC response error.
    :returns: ``True`` only when no turn is currently active.
    """
    if error.code != -32600 or error.message is None:
        return False
    message = error.message.strip().casefold()
    return message in _NO_ACTIVE_TURN_MESSAGES


#: JSON-RPC internal-error code codex returns when its thread-store fails.
_CODEX_INTERNAL_ERROR_CODE = -32603

#: JSON-RPC invalid-request code codex returns for protocol-level rejections.
_CODEX_INVALID_REQUEST_CODE = -32600
_CODEX_INVALID_PARAMS_CODE = -32602

#: Substring in codex's ``-32603`` message when its thread-store cannot
#: load/resume a thread's rollout — stable across the wrapper phrasings
#: different codex versions use (``failed to read thread: …`` vs
#: ``error resuming thread: …``).
_CODEX_THREAD_STORE_ERROR = "thread-store internal error"

#: Substring in codex's ``-32600`` message when a thread's paginated-history
#: lineage points at a source rollout in the older, non-paginated format.
_CODEX_PAGINATED_LINEAGE_ERROR = "source rollout is not paginated"


#: Substring in codex's ``-32600`` message when ``thread/resume`` finds no
#: rollout for the thread id.
_CODEX_NO_ROLLOUT_ERROR = "no rollout found for thread id"


def is_missing_rollout_error(exc: BaseException) -> bool:
    """
    Whether a ``thread/resume`` failure says codex found no rollout for the thread.

    The runner writes the rollout before resuming, so this is either codex not
    having indexed the file yet or codex skipping a file it cannot read.

    :param exc: The exception raised by the resume request.
    :returns: ``True`` for codex's ``-32600 no rollout found`` refusal.
    """
    return (
        isinstance(exc, CodexAppServerResponseError)
        and exc.code == _CODEX_INVALID_REQUEST_CODE
        and exc.message is not None
        and _CODEX_NO_ROLLOUT_ERROR in exc.message
    )


#: Substring in codex's ``-32600`` message when another app-server still holds
#: the thread being resumed.
_CODEX_ACTIVE_WRITER_ERROR = "already has an active writer"


def is_active_writer_error(exc: BaseException) -> bool:
    """
    Whether a ``thread/resume`` failure says another app-server holds the thread.

    A runner replaced moments ago may still be starting its own app-server for
    the same session, so the conflict clears once that process is reaped.

    :param exc: The exception raised by the resume request.
    :returns: ``True`` for codex's ``-32600 … already has an active writer``.
    """
    return (
        isinstance(exc, CodexAppServerResponseError)
        and exc.code == _CODEX_INVALID_REQUEST_CODE
        and exc.message is not None
        and _CODEX_ACTIVE_WRITER_ERROR in exc.message
    )


#: Provider refusals naming the provider Codex requires, keyed by ``data.type``.
_CODEX_REQUIRED_MODEL_PROVIDER_FIELDS = {
    "modelProviderMismatch": "currentModelProvider",
    "modelProviderPolicyConflict": "requiredModelProvider",
}


def codex_resume_required_model_provider(exc: BaseException) -> str | None:
    """
    Return the provider Codex requires after a ``thread/resume`` provider refusal.

    Codex 0.166+ resumes a thread only under its effective provider, and a
    managed config layer can outrank the launch's ``-c model_provider`` pin.
    Codex 0.166+ also refuses a thread whose provider an organization policy
    does not allow.

    :param exc: The exception raised by the resume request.
    :returns: The provider Codex requires, e.g. ``"Databricks"``, or ``None``
        for any other failure.
    """
    if not isinstance(exc, CodexAppServerResponseError) or exc.code != _CODEX_INVALID_REQUEST_CODE:
        return None
    data = exc.error.get("data") if isinstance(exc.error, dict) else None
    if not isinstance(data, dict):
        return None
    field = _CODEX_REQUIRED_MODEL_PROVIDER_FIELDS.get(str(data.get("type")))
    required = data.get(field) if field is not None else None
    return required if isinstance(required, str) and required else None


def codex_resume_unconfigured_model_provider(exc: BaseException) -> str | None:
    """
    Return the thread's provider when ``thread/resume`` refuses it as unconfigured.

    Codex 0.166+ refuses a thread whose recorded provider has no
    ``[model_providers.X]`` table, even when the resume names a configured
    provider — e.g. a thread started under ``Databricks`` resumed after the
    host switched to ``omnigent_databricks``.

    :param exc: The exception raised by the resume request.
    :returns: The thread's unconfigured provider, e.g. ``"Databricks"``, or
        ``None`` for any other failure.
    """
    if not isinstance(exc, CodexAppServerResponseError) or exc.code != _CODEX_INVALID_REQUEST_CODE:
        return None
    data = exc.error.get("data") if isinstance(exc.error, dict) else None
    if not isinstance(data, dict) or data.get("type") != "modelProviderNotConfigured":
        return None
    missing = data.get("modelProvider")
    return missing if isinstance(missing, str) and missing else None


def is_project_hooks_config_refusal(exc: BaseException) -> bool:
    """Identify a project hooks path failure from Codex's pre-input config check."""
    return (
        isinstance(exc, CodexAppServerResponseError)
        and exc.code == _CODEX_INVALID_REQUEST_CODE
        and exc.message is not None
        and exc.message.startswith(
            "failed to load configuration: Failed to read project hooks config file "
        )
        and exc.message.endswith("/.codex/config.toml: Not a directory (os error 20)")
    )


async def _codex_effective_model_provider(client: CodexAppServerClient, cwd: Path) -> str | None:
    """
    Read the provider Codex runs for *cwd*, or ``None`` when it cannot be read.

    :param client: Connected app-server client.
    :param cwd: Working directory whose config layers apply.
    :returns: The effective provider id, e.g. ``"omnigent_databricks"``.
    """
    try:
        response = await asyncio.wait_for(
            client.request("config/read", {"includeLayers": False, "cwd": str(cwd)}),
            timeout=_MODEL_PROVIDER_READ_TIMEOUT_SECONDS,
        )
    except (CodexAppServerResponseError, OSError, TimeoutError):
        _logger.warning("Could not read Codex's effective model provider", exc_info=True)
        return None
    result = response.get("result")
    config = result.get("config") if isinstance(result, dict) else None
    effective = config.get("model_provider") if isinstance(config, dict) else None
    return effective if isinstance(effective, str) and effective else None


def is_server_draining_error(error: CodexAppServerResponseError) -> bool:
    """Whether Codex explicitly refused this RPC before submitting its input."""
    return (
        error.code == _CODEX_INVALID_REQUEST_CODE
        and error.message == "Server is draining; retry after reconnecting"
    )


def input_too_large_limits(error: CodexAppServerResponseError) -> tuple[int, int] | None:
    """Read the sizes when Codex refused turn input as too large to accept.

    Codex validates ``turn/start`` and ``turn/steer`` input before submitting
    it, answering ``-32602`` with ``data.input_error_code == "input_too_large"``,
    so nothing reached the thread.

    :param error: Structured JSON-RPC response error.
    :returns: ``(actual_chars, max_chars)`` for that refusal, ``(0, 0)`` when it
        omits the sizes, or ``None`` for any other error.
    """
    if error.code != _CODEX_INVALID_PARAMS_CODE:
        return None
    data = error.error.get("data") if isinstance(error.error, dict) else None
    if not isinstance(data, dict) or data.get("input_error_code") != "input_too_large":
        return None
    actual = data.get("actual_chars")
    limit = data.get("max_chars")
    if isinstance(actual, int) and isinstance(limit, int):
        return actual, limit
    return 0, 0


def is_compaction_steer_refusal(error: CodexAppServerResponseError) -> bool:
    """Whether Codex refused input because its active task is compaction."""
    if error.code != _CODEX_INVALID_REQUEST_CODE or error.message != "cannot steer a compact turn":
        return False
    data = error.error.get("data") if isinstance(error.error, dict) else None
    info = data.get("codexErrorInfo") if isinstance(data, dict) else None
    refusal = info.get("activeTurnNotSteerable") if isinstance(info, dict) else None
    return isinstance(refusal, dict) and refusal.get("turnKind") == "compact"


def is_unreadable_thread_error(exc: BaseException) -> bool:
    """
    Whether a ``thread/resume`` failure means codex cannot load the thread.

    Codex answers ``-32603`` with a ``thread-store internal error`` when it
    cannot load or resume a thread's rollout JSONL — e.g. a large transcript
    whose multibyte character straddles a read-buffer boundary is rejected as
    invalid UTF-8 (``failed to read thread: …``), or a rollout record it
    cannot resume (``error resuming thread: …``). It answers ``-32600`` with
    ``source rollout is not paginated`` when the thread's paginated-history
    lineage points at a rollout in the older format. Retrying never resumes
    such a thread, unlike any other refused resume (``-32600``, e.g. another
    writer holds the thread) that clears once the holder exits.

    :param exc: The exception raised by the resume request, e.g. a
        :class:`CodexAppServerResponseError`.
    :returns: ``True`` when only a fresh thread can carry the session on.
    """
    if not isinstance(exc, CodexAppServerResponseError) or exc.message is None:
        return False
    if exc.code == _CODEX_INTERNAL_ERROR_CODE:
        return _CODEX_THREAD_STORE_ERROR in exc.message
    if exc.code == _CODEX_INVALID_REQUEST_CODE:
        return _CODEX_PAGINATED_LINEAGE_ERROR in exc.message
    return False


class CodexAppServerClient:
    """JSON-RPC client for a Codex app-server.

    Connects via Unix socket (``socket_path``) or TCP websocket
    (``ws_url``). Exactly one must be provided.

    :param socket_path: App-server Unix socket path, e.g.
        ``"/tmp/codex.sock"``.
    :param ws_url: App-server WebSocket URL, e.g.
        ``"ws://127.0.0.1:9876"``.
    :param client_name: App-server client name for the initialize
        handshake, e.g. ``"omnigent-codex-native"``.
    """

    def __init__(
        self,
        socket_path: Path | None = None,
        *,
        ws_url: str | None = None,
        client_name: str = "omnigent",
    ) -> None:
        if socket_path is None and ws_url is None:
            raise ValueError("CodexAppServerClient requires socket_path or ws_url")
        self._socket_path = socket_path
        self._ws_url = ws_url
        self._client_name = client_name
        self._ws: ClientConnection | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._pending_requests: dict[int, asyncio.Future[CodexMessage]] = {}
        # ``None`` marks the end of the event stream (reader exited).
        self._events: asyncio.Queue[CodexMessage | None] = asyncio.Queue()
        self._next_id = 1
        self._subscribed_thread_ids: set[str] = set()

    async def connect(self) -> None:
        """
        Connect to the app-server and run the initialize handshake.

        :returns: None.
        """
        if self._ws_url is not None:
            self._ws = await websockets.connect(
                self._ws_url,
                max_size=_MAX_WEBSOCKET_MESSAGE_SIZE_BYTES,
                compression=None,
                ping_interval=_APP_SERVER_PING_INTERVAL_SECONDS,
            )
        else:
            self._ws = await websockets.unix_connect(
                path=str(self._socket_path),
                uri=_UDS_WEBSOCKET_HANDSHAKE_URI,
                max_size=_MAX_WEBSOCKET_MESSAGE_SIZE_BYTES,
                compression=None,
                ping_interval=_APP_SERVER_PING_INTERVAL_SECONDS,
            )
        # Fresh queue per connection so a previous stream's end marker
        # cannot end this connection's consumers.
        self._events = asyncio.Queue()
        self._subscribed_thread_ids = set()
        self._reader_task = asyncio.create_task(
            self._reader_loop(),
            name="codex-native-app-server-reader",
        )
        await self.request(
            "initialize",
            {
                "clientInfo": {
                    "name": self._client_name,
                    "version": "0.1",
                },
                "capabilities": {
                    "experimentalApi": True,
                },
            },
        )
        await self.notify("initialized")

    def discard_transport(self) -> None:
        """Abort this client's failed transport without waiting for a close handshake."""
        if self._ws is not None:
            self._ws.transport.abort()

    async def close(self) -> None:
        """
        Close the app-server client connection.

        :returns: None.
        """
        try:
            if self._reader_task is not None:
                self._reader_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, ConnectionClosed):
                    await self._reader_task
        finally:
            for future in self._pending_requests.values():
                if not future.done():
                    future.cancel()
            self._pending_requests.clear()
            try:
                if self._ws is not None:
                    await self._ws.close()
            finally:
                self._ws = None
                self._reader_task = None

    async def request(self, method: str, params: CodexParams) -> CodexMessage:
        """
        Send one JSON-RPC request and wait for its response.

        :param method: App-server method, e.g. ``"thread/start"``.
        :param params: JSON-serializable method parameters.
        :returns: Decoded response envelope.
        :raises CodexAppServerResponseError: If the app-server returns an error.
        """
        if self._ws is None:
            raise RuntimeError("Codex app-server client is not connected")
        request_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        future: asyncio.Future[CodexMessage] = loop.create_future()
        self._pending_requests[request_id] = future
        rpc_identity = f"Codex app-server RPC: method={method} request_id={request_id}"
        try:
            try:
                await self._ws.send(
                    json.dumps(
                        {
                            "id": request_id,
                            "method": method,
                            "params": params,
                        }
                    )
                )
            except (OSError, ConnectionClosed) as send_error:
                send_error.add_note(f"{rpc_identity} phase=send")
                raise
            if self._reader_task is not None:
                await asyncio.wait(
                    (future, self._reader_task), return_when=asyncio.FIRST_COMPLETED
                )
                if not future.done():
                    raise self._disconnected_before_response(method, rpc_identity)
            response = await future
        finally:
            self._pending_requests.pop(request_id, None)
            future.cancel()
        error = response.get("error")
        if error:
            exc = CodexAppServerResponseError(error)
            exc.add_note(rpc_identity)
            raise exc
        if method in {"thread/start", "thread/resume"}:
            result = response.get("result")
            thread = result.get("thread") if isinstance(result, dict) else None
            thread_id = thread.get("id") if isinstance(thread, dict) else params.get("threadId")
            if isinstance(thread_id, str) and thread_id:
                self._subscribed_thread_ids.add(thread_id)
        return response

    def _disconnected_before_response(self, method: str, rpc_identity: str) -> ConnectionError:
        """
        Build the error for an RPC whose reader exited before its response.

        The reader's own failure becomes the cause, and the note records the
        websocket close code without addresses, close reasons or payloads.

        :param method: App-server method, e.g. ``"turn/start"``.
        :param rpc_identity: Method and request id note, e.g.
            ``"Codex app-server RPC: method=turn/start request_id=2"``.
        :returns: Connection error chained to the reader's failure, if any.
        """
        reader = self._reader_task
        reader_error = (
            reader.exception() if reader is not None and not reader.cancelled() else None
        )
        close_code = self._ws.close_code if self._ws is not None else None
        error = ConnectionError(f"Codex app-server disconnected before responding to {method}")
        error.__cause__ = reader_error
        error.add_note(f"{rpc_identity} phase=response close_code={close_code}")
        return error

    def is_subscribed_to_thread(self, thread_id: str) -> bool:
        """
        Return whether this connection already receives a thread's notifications.

        Codex sends turn and item notifications only to connections that
        started or resumed the thread.

        :param thread_id: Codex thread id, e.g. ``"thread_123"``.
        :returns: ``True`` after a successful ``thread/start`` or
            ``thread/resume`` for the thread on this connection.
        """
        return thread_id in self._subscribed_thread_ids

    async def notify(self, method: str, params: CodexParams | None = None) -> None:
        """
        Send one JSON-RPC notification.

        :param method: App-server notification method, e.g.
            ``"initialized"``.
        :param params: Optional JSON-serializable notification params.
        :returns: None.
        """
        if self._ws is None:
            raise RuntimeError("Codex app-server client is not connected")
        message: CodexMessage = {"method": method}
        if params is not None:
            message["params"] = params
        await self._ws.send(json.dumps(message))

    async def respond(self, request_id: int | str, result: CodexParams) -> None:
        """
        Send one JSON-RPC result for an app-server request.

        Codex app-server can send server-to-client requests on the
        same websocket, such as ``mcpServer/elicitation/request``.
        The forwarder handles those requests through Omnigent and replies
        with this method using Codex's original request id.

        :param request_id: JSON-RPC id from the Codex request, e.g.
            ``7`` or ``"7"``.
        :param result: JSON-serializable result payload for that
            request.
        :returns: None.
        :raises RuntimeError: If the app-server client is not
            connected.
        """
        if self._ws is None:
            raise RuntimeError("Codex app-server client is not connected")
        await self._ws.send(json.dumps({"id": request_id, "result": result}))

    async def iter_events(self) -> AsyncIterator[CodexMessage]:
        """
        Yield app-server notifications until the connection closes.

        Delivers notifications buffered before the stream ended, then
        terminates once the reader is gone (disconnect, reader failure,
        or client close), so waiting consumers wake instead of blocking
        forever on events that can no longer arrive.

        :returns: Async iterator of notification envelopes.
        """
        while True:
            message = await self._events.get()
            if message is None:
                # Re-signal so every other waiting or future consumer ends too.
                self._events.put_nowait(None)
                return
            yield message

    async def _reader_loop(self) -> None:
        """
        Read messages from the websocket and route responses/events.

        :returns: None.
        """
        ws = self._ws
        assert ws is not None
        cancelled = False
        failure: Exception | None = None
        try:
            async for raw in ws:
                if not isinstance(raw, str):
                    continue
                decoded: object = json.loads(raw)
                message = _string_object_dict(decoded)
                if message is None:
                    _logger.warning("Ignoring non-object Codex app-server message")
                    continue
                if (
                    "id" in message
                    and "method" not in message
                    and ("result" in message or "error" in message)
                ):
                    raw_id = message["id"]
                    request_id: int | None = None
                    if isinstance(raw_id, int):
                        request_id = raw_id
                    elif isinstance(raw_id, str):
                        with contextlib.suppress(ValueError):
                            request_id = int(raw_id)
                    future = (
                        self._pending_requests.pop(request_id, None)
                        if request_id is not None
                        else None
                    )
                    if future is not None and not future.done():
                        future.set_result(message)
                    continue
                await self._events.put(message)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except ConnectionClosed:
            raise
        except Exception as exc:
            failure = exc
            raise
        finally:
            # Cancellation is our own close(); anything else ends the forwarder,
            # so record why the stream stopped.
            if failure is not None:
                _logger.warning(
                    "Codex app-server reader failed with the socket still open",
                    exc_info=(type(failure), failure, failure.__traceback__),
                    extra=debug_event("codex_app_server_reader_failed"),
                )
            elif not cancelled:
                _logger.warning(
                    "Codex app-server connection closed: code=%s reason=%r",
                    ws.close_code,
                    ws.close_reason,
                    extra=debug_event(
                        "codex_app_server_connection_closed",
                        close_code=ws.close_code,
                        close_reason=ws.close_reason,
                    ),
                )
            # Wake iter_events() consumers: no further events can arrive.
            self._events.put_nowait(None)


def _codex_rejects_request_field(exc: CodexAppServerResponseError, field: str) -> bool:
    """Recognize both JSON-RPC and serde errors from older parameter schemas."""
    return exc.code == -32602 or (
        exc.code == -32600 and f"unknown field `{field}`" in (exc.message or "")
    )


def codex_rejects_request_method(exc: CodexAppServerResponseError, method: str) -> bool:
    """Recognize JSON-RPC and serde errors from an app-server that lacks ``method``.

    :param exc: Structured JSON-RPC error returned for the request.
    :param method: App-server method the request used, e.g. ``"thread/goal/get"``.
    :returns: ``True`` when the server does not implement the method.
    """
    return exc.code == -32601 or (
        exc.code == -32600 and f"unknown variant `{method}`" in (exc.message or "")
    )


# Newer turns may follow the turn a caller looks up.
_RECENT_TURN_LOOKUP_LIMIT = 4


async def read_turn_user_message_client_ids(
    client: CodexAppServerClient, *, thread_id: str, turn_id: str
) -> set[str] | None:
    """
    Read the client ids of the user messages Codex recorded in one recent turn.

    :param client: Connected app-server client.
    :param thread_id: Thread holding the turn, e.g. ``"thread_abc123"``.
    :param turn_id: Turn to inspect, e.g. ``"turn_abc123"``.
    :returns: Its ``userMessage.clientId`` values, or ``None`` when the turn or
        its items are not among the thread's latest turns.
    """
    response = await client.request(
        "thread/turns/list",
        {
            "threadId": thread_id,
            "limit": _RECENT_TURN_LOOKUP_LIMIT,
            "sortDirection": "desc",
            "itemsView": "full",
        },
    )
    result = response.get("result")
    turns = result.get("data") if isinstance(result, dict) else None
    for turn in turns if isinstance(turns, list) else []:
        if not isinstance(turn, dict) or turn.get("id") != turn_id:
            continue
        items = turn.get("items")
        if not isinstance(items, list):
            return None
        return {
            item["clientId"]
            for item in items
            if isinstance(item, dict)
            and item.get("type") == "userMessage"
            and isinstance(item.get("clientId"), str)
        }
    return None


async def list_codex_model_options(
    client: CodexAppServerClient, *, include_hidden: bool = False
) -> list[_JsonObject]:
    """Read models from an initialized Codex app-server client.

    :param client: Connected Codex app-server client.
    :param include_hidden: Include models omitted from the picker but still runnable.
    :returns: Raw ``model/list`` rows in Codex preference order.
    :raises ValueError: When Codex returns a malformed response.
    """
    options: list[_JsonObject] = []
    cursor: str | None = None
    include_hidden_supported = True
    while True:
        params: CodexParams = {"includeHidden": include_hidden} if include_hidden_supported else {}
        if cursor is not None:
            params["cursor"] = cursor
        try:
            response = await client.request("model/list", params)
        except CodexAppServerResponseError as exc:
            if not include_hidden_supported or not _codex_rejects_request_field(
                exc, "includeHidden"
            ):
                raise
            # Older servers list visible models by default but reject this field.
            include_hidden_supported = False
            if include_hidden:
                log_once(
                    _logger,
                    logging.INFO,
                    "Codex model/list rejected includeHidden; hidden model capabilities "
                    "are unavailable from this server",
                )
            continue
        result = response.get("result")
        if not isinstance(result, dict):
            raise ValueError("Codex model/list result must be an object")
        data = result.get("data")
        if not isinstance(data, list):
            raise ValueError("Codex model/list data must be a list")
        for raw_model in data:
            if not isinstance(raw_model, dict):
                raise ValueError("Codex model/list item must be an object")
            options.append(raw_model)
        next_cursor = result.get("nextCursor")
        if next_cursor is None:
            return options
        if not isinstance(next_cursor, str) or not next_cursor:
            raise ValueError("Codex model/list nextCursor must be a string or null")
        cursor = next_cursor


_model_discovery_cache: TTLCache[str, tuple[_JsonObject, ...]] = TTLCache(
    maxsize=8,
    ttl=_MODEL_DISCOVERY_CACHE_SECONDS,
)


async def discover_codex_model_options(*, codex_path: str | None = None) -> list[_JsonObject]:
    """Query the installed Codex CLI's credential-free compatibility catalog.

    Starts a short-lived app-server with an empty private ``CODEX_HOME`` and
    no provider overrides. The resulting ``model/list`` is Codex's own curated
    compatibility set; callers can intersect it with a provider's live
    availability without exposing provider credentials to the subprocess.

    :param codex_path: Optional Codex executable override.
    :returns: Raw visible ``model/list`` rows in Codex preference order.
    :raises ImportError: When the Codex CLI is unavailable.
    :raises RuntimeError: When the discovery app-server exits before connecting.
    :raises TimeoutError: When the discovery app-server does not become ready.
    """
    resolved_codex = codex_path or _find_codex_cli()
    if not resolved_codex:
        raise ImportError("Native Codex model discovery requires the 'codex' CLI on PATH.")
    cached = _model_discovery_cache.get(resolved_codex)
    if cached is not None:
        return [dict(option) for option in cached]

    with tempfile.TemporaryDirectory(prefix="omnigent-codex-model-discovery-") as raw_dir:
        root = Path(raw_dir)
        codex_home = root / "codex-home"
        codex_home.mkdir(mode=0o700)
        env = _clean_codex_env()
        for name in tuple(env):
            if name.startswith("OPENAI_") or name in {
                "DATABRICKS_BEARER",
                "DATABRICKS_CODEX_TOKEN",
            }:
                env.pop(name)
        env["CODEX_HOME"] = str(codex_home)
        async with _discovery_app_server_client(
            codex_path=resolved_codex,
            env=env,
            cwd=root,
            client_name="omnigent-codex-model-discovery",
        ) as client:
            options = await list_codex_model_options(client)

    _model_discovery_cache[resolved_codex] = tuple(dict(option) for option in options)
    return options


@contextlib.asynccontextmanager
async def _discovery_app_server_client(
    *,
    codex_path: str,
    env: dict[str, str],
    cwd: Path,
    client_name: str,
    config_overrides: Sequence[str] = (),
    launch_args: Sequence[str] = (),
) -> AsyncIterator[CodexAppServerClient]:
    """Run a short-lived loopback app-server and yield a connected client.

    :raises RuntimeError: When the app-server exits before connecting.
    :raises TimeoutError: When the app-server does not become ready.
    """
    port = _allocate_loopback_port()
    listen_url = f"ws://127.0.0.1:{port}"
    discovery = await _start_codex_model_discovery_process(
        codex_path=codex_path,
        listen_url=listen_url,
        env=env,
        cwd=cwd,
        config_overrides=config_overrides,
        launch_args=launch_args,
    )
    client: CodexAppServerClient | None = None
    try:
        await _wait_for_discovery_listener(discovery, port)
        client = CodexAppServerClient(ws_url=listen_url, client_name=client_name)
        await client.connect()
        yield client
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()
        await _stop_codex_model_discovery_process(discovery)


async def _start_codex_model_discovery_process(
    *,
    codex_path: str,
    listen_url: str,
    env: dict[str, str],
    cwd: Path,
    config_overrides: Sequence[str] = (),
    launch_args: Sequence[str] = (),
) -> _CodexModelDiscoveryProcess:
    """Start the isolated Codex process used only for model discovery."""
    registry_tag = f"codex-model-probe-{uuid.uuid4().hex}"
    argv = _build_native_codex_app_server_argv(
        tagged_argv0=_tagged_codex_argv0(codex_path, registry_tag),
        listen_url=listen_url,
        config_overrides=config_overrides,
        launch_args=launch_args,
    )
    # Registered like a session app-server so a Host that dies mid-probe leaves
    # an entry the next reconcile can reap.
    owner_lock = acquire_codex_native_process_owner_lock()
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=str(cwd),
            executable=codex_path,
            **_proc.spawn_kwargs(),
        )
    except BaseException:
        if owner_lock is not None:
            owner_lock.close()
        raise
    if owner_lock is not None:
        register_codex_native_process(
            pid=process.pid,
            pgid=_process_group_id(process),
            session_tag=registry_tag,
            owner_lock_path=owner_lock.path,
        )
    assert process.stderr is not None
    stderr_tail = asyncio.create_task(
        _capture_codex_discovery_stderr_tail(process.stderr),
        name="codex-model-discovery-stderr",
    )
    return _CodexModelDiscoveryProcess(
        process=process,
        stderr_tail=stderr_tail,
        registry_tag=registry_tag,
        owner_lock=owner_lock,
    )


async def _capture_codex_discovery_stderr_tail(
    stderr: asyncio.StreamReader,
    *,
    byte_limit: int = _MODEL_DISCOVERY_STDERR_TAIL_BYTES,
) -> str:
    """Drain stderr while retaining only a redacted final line in memory."""
    tail = bytearray()
    try:
        while chunk := await stderr.read(8192):
            if len(chunk) >= byte_limit:
                tail = bytearray(chunk[-byte_limit:])
                continue
            overflow = len(tail) + len(chunk) - byte_limit
            if overflow > 0:
                del tail[:overflow]
            tail.extend(chunk)
    except OSError:
        return ""
    text = tail.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    return redact_log_text(text.splitlines()[-1].strip())[:_MODEL_DISCOVERY_STDERR_LINE_CHARS]


async def _stop_codex_model_discovery_process(discovery: _CodexModelDiscoveryProcess) -> None:
    """Terminate a discovery process, drain its stderr and drop its registration."""
    process = discovery.process
    try:
        _proc.terminate_tree(process)
        try:
            await asyncio.wait_for(process.wait(), timeout=5.0)
        except TimeoutError:
            _proc.kill_tree(process)
            await process.wait()
        await discovery.stderr_tail
    finally:
        # Keep the entry while the child may still be alive so reconcile can
        # reap it; the released lock is what marks it as abandoned.
        if discovery.registry_tag is not None and process.returncode is not None:
            unregister_codex_native_process(discovery.registry_tag)
        if discovery.owner_lock is not None:
            discovery.owner_lock.close()


def _allocate_loopback_port() -> int:
    """Return an ephemeral TCP port on loopback for model discovery."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


async def _wait_for_discovery_listener(
    discovery: _CodexModelDiscoveryProcess,
    port: int,
) -> None:
    """Wait until a discovery app-server accepts loopback connections."""
    process = discovery.process
    deadline = asyncio.get_running_loop().time() + _CONNECT_TIMEOUT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        if process.returncode is not None:
            message = f"Codex model discovery exited early ({process.returncode})"
            detail = await discovery.stderr_tail
            if detail:
                message = f"{message}: {detail}"
            raise RuntimeError(message)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(_CONNECT_RETRY_DELAY_SECONDS)
            continue
        writer.close()
        await writer.wait_closed()
        del reader
        return
    raise TimeoutError("Timed out waiting for Codex model discovery app-server")


def _codex_config_identity(source_home: Path) -> tuple[object, ...]:
    """Invalidate cached CLI answers when configuration or its catalog changes."""
    from omnigent.models.model_catalog_store import binary_identity

    picker_config = _codex_picker_config(source_home)
    return (
        str(source_home.resolve()),
        binary_identity(str(source_home / "config.toml")),
        binary_identity(picker_config.get("model_catalog_json")),
        binary_identity(str(source_home / "auth.json")),
    )


def _codex_picker_config(source_home: Path) -> dict[str, str]:
    """Read the CLI settings needed to reproduce its model picker.

    ``profile`` rides along because the minimal bridge copies profile
    definitions without the active selector, and an active profile's
    ``model`` decides the CLI's effective default.
    """
    try:
        config = tomlkit.parse((source_home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    picker = {
        key: str(value)
        for key in ("model", "model_catalog_json", "profile")
        if isinstance(value := config.get(key), str) and value
    }
    if catalog := picker.get("model_catalog_json"):
        path = Path(catalog).expanduser()
        picker["model_catalog_json"] = str(
            path if path.is_absolute() else (source_home / path).resolve()
        )
    return picker


def _probe_codex_home(config_overrides: Sequence[str]) -> Path:
    """
    Persistent probe ``CODEX_HOME`` for one provider configuration.

    Persistent (unlike the hermetic discovery's temp dir) so Codex's own
    ``models_cache.json`` ETag handling makes repeat probes cheap; keyed by
    the override set so a provider change never replays another provider's
    cache.

    Materialized by the same bridge a session launch uses, in its minimal
    shape. Both halves matter: the credential decides which models the
    account's catalog lists (login-gated entries, the account default), and
    the provider tables decide whether Codex loads its config at all, since
    an override naming a ``model_provider`` the home does not define fails
    config load outright. Minimal keeps the probe from starting the user's
    MCPs, hooks and plugins.

    :param config_overrides: The probe's ``-c`` overrides.
    :returns: The created ``CODEX_HOME`` directory.
    """
    # The source home joins the key so switching accounts (a different
    # ``CODEX_HOME``) never reuses another source's bridged ``auth.json``
    # symlink or account-specific cached state under identical overrides.
    source_home = _codex_home_config_source_from_env()
    key = hashlib.sha256(
        "\n".join((str(source_home.resolve()), *config_overrides)).encode("utf-8")
    ).hexdigest()[:12]
    home = native_bridge_common.native_bridge_data_dir() / "cache" / "codex-model-probe" / key
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The bridge skips files that already exist, and config.toml is copied
    # (not symlinked), so drop the copy to re-read an edited source config.
    with contextlib.suppress(OSError):
        (home / "config.toml").unlink(missing_ok=True)
    # The probe drives the same native codex binary as a session launch, so
    # keep the full native effort ladder instead of clamping max/ultra.
    _populate_codex_home_config(
        home,
        source_home,
        minimal_config=True,
        supported_efforts=CODEX_NATIVE_EFFORTS,
    )
    # A custom catalog replaces Codex's built-in choices, including visibility.
    picker_config = _codex_picker_config(source_home)
    if picker_config:
        config_path = home / "config.toml"
        document = (
            tomlkit.parse(config_path.read_text()) if config_path.exists() else tomlkit.document()
        )
        document.update(picker_config)
        config_path.write_text(tomlkit.dumps(document), encoding="utf-8")
    return home


def mark_launch_default(rows: list[_JsonObject], pinned_model: str | None) -> list[_JsonObject]:
    """
    Reduce ``model/list`` rows to exactly one ``isDefault`` marker.

    The launch-pinned model wins when a row names it (either spelling).
    A pinned model no visible row names (a hidden configured default is
    explicitly supported) marks NO default: crowning a different visible
    model would let the launch path pin a model the configuration never
    selected. Without a pin, keep Codex's own first default: that is the
    model an unpinned Codex launch runs. Rows are otherwise verbatim.

    :param rows: Raw ``model/list`` rows.
    :param pinned_model: The model the session runs, or ``None``.
    :returns: The rows with a single default marked.
    """
    from omnigent.models.codex_model_vocabulary import comparable_model_id

    codex_default_index: int | None = None
    pinned_index: int | None = None
    pinned_key = comparable_model_id(pinned_model) if pinned_model else None
    marked: list[_JsonObject] = []
    for index, row in enumerate(rows):
        cleaned = {key: value for key, value in row.items() if key != "isDefault"}
        marked.append(cleaned)
        if codex_default_index is None and row.get("isDefault") is True:
            codex_default_index = index
        if pinned_index is None and pinned_key is not None:
            for spelling in (row.get("id"), row.get("model")):
                if isinstance(spelling, str) and comparable_model_id(spelling) == pinned_key:
                    pinned_index = index
                    break
    if pinned_key is not None:
        # The effective model is authoritative even when hidden from the
        # visible rows; never substitute a model the config did not select.
        default_index = pinned_index
    else:
        default_index = codex_default_index
    if default_index is not None:
        marked[default_index]["isDefault"] = True
    return marked


async def probe_codex_model_options(
    *, codex_path: str | None = None, launch: NativeCodexLaunch | None = None
) -> list[_JsonObject]:
    """
    Ask a session-configured Codex app-server for its own model list.

    The persistent probe home bridges credentials, provider settings and
    the configured catalog/default. Codex's model/list determines visible
    choices; config/read resolves the effective default under the session's
    provider overrides. No thread is started.

    :param codex_path: Optional Codex executable override.
    :param launch: An already-resolved ``model=None`` launch shape. When
        omitted, resolve the host's default shape.
    :returns: The probe rows with a single default marked.
    :raises ImportError: When the Codex CLI is unavailable.
    :raises OSError: When a Databricks profile resolves no workspace host.
    :raises RuntimeError: When the probe app-server exits before connecting.
    :raises TimeoutError: When the probe app-server does not become ready.
    """
    if launch is None:
        launch = await asyncio.to_thread(resolve_native_codex_launch, model=None)
    resolved_codex = codex_path or _find_codex_cli()
    if not resolved_codex:
        raise ImportError("Native Codex model probing requires the 'codex' CLI on PATH.")
    config_overrides = list(launch.config_overrides)
    pinned_model = launch.model
    env = _clean_codex_env()
    if launch.profile is not None:
        databricks = await asyncio.to_thread(
            _databricks_launch_materialization,
            model=launch.model,
            profile=launch.profile,
        )
        config_overrides.extend(databricks.config_overrides)
        env["DATABRICKS_HOST"] = databricks.host
        pinned_model = databricks.model
    codex_home = await asyncio.to_thread(_probe_codex_home, config_overrides)
    env["CODEX_HOME"] = str(codex_home)
    # model/list may call the provider, so the probe starts Codex the way sessions do.
    configured = await asyncio.to_thread(_configured_app_server_command)
    executable, *launch_args = configured or (resolved_codex,)
    async with _discovery_app_server_client(
        codex_path=executable,
        env=env,
        cwd=codex_home,
        client_name="omnigent-codex-model-probe",
        config_overrides=config_overrides,
        launch_args=launch_args,
    ) as client:
        rows = await list_codex_model_options(client)
        if pinned_model is None:
            pinned_model = await _read_codex_probe_default(client)
    return mark_launch_default(rows, pinned_model)


async def prepare_codex_provider_config(
    codex_home: Path,
    config_overrides: Iterable[str],
    *,
    codex_path: str,
    cwd: Path,
    env: Mapping[str, str],
    retry_policy: RetryPolicy | None = None,
    source_home: Path | None = None,
    client_surface: str | None = None,
    app_server_command: tuple[str, ...] = (),
    allow_discovery: bool = True,
) -> list[str]:
    """Materialize provider config, attributing gateway providers Codex inherits.

    Credentials are materialized first so they stay out of process arguments. Codex
    resolves inherited providers itself only when Omnigent didn't pick the provider.

    :param allow_discovery: Whether the prepared worker permits the loopback probe.
    """
    overrides = materialize_codex_provider_config(
        codex_home,
        config_overrides,
        retry_policy=retry_policy,
        source_home=source_home,
        client_surface=client_surface,
    )
    if not _codex_may_inherit_provider(overrides, app_server_command):
        return overrides
    if not allow_discovery:
        _logger.info("Codex provider attribution skipped: discovery requires loopback access")
        return overrides
    executable, *launch_args = app_server_command or (codex_path,)
    try:
        async with (
            asyncio.timeout(_PROVIDER_CONFIG_PROBE_TIMEOUT_SECONDS),
            _discovery_app_server_client(
                codex_path=executable,
                env={**env, "CODEX_HOME": str(codex_home)},
                cwd=cwd,
                client_name="omnigent-codex-config-probe",
                config_overrides=overrides,
                launch_args=launch_args,
            ) as client,
        ):
            response = await client.request(
                "config/read", {"includeLayers": False, "cwd": str(cwd)}
            )
    except Exception as exc:  # noqa: BLE001 - attribution must not prevent a launch
        _logger.info(
            "Codex provider attribution skipped: config/read probe failed (%s)",
            type(exc).__name__,
        )
        return overrides
    result = response.get("result")
    config = result.get("config") if isinstance(result, dict) else None
    providers = config.get("model_providers") if isinstance(config, dict) else None
    if not isinstance(providers, dict) or not providers:
        return overrides
    return materialize_codex_provider_config(
        codex_home,
        overrides,
        retry_policy=retry_policy,
        source_home=source_home,
        client_surface=client_surface,
        effective_providers=providers,
    )


def _codex_may_inherit_provider(
    overrides: Sequence[str], app_server_command: Sequence[str]
) -> bool:
    """Whether Codex may route through a provider Omnigent didn't write.

    An explicit ``model_provider`` names a built-in or a generated, already
    attributed provider, unless a launcher wrapper can still inject its own.
    """
    return bool(app_server_command) or not any(
        override.startswith(_MODEL_PROVIDER_OVERRIDE_PREFIX) for override in overrides
    )


async def _read_codex_probe_default(client: CodexAppServerClient) -> str | None:
    """Read Codex's effective explicit default; older servers defer to catalog shaping."""
    try:
        try:
            response = await client.request("config/read", {"includeLayers": False})
        except CodexAppServerResponseError as exc:
            if not _codex_rejects_request_field(exc, "includeLayers"):
                raise
            response = await client.request("config/read", {})
    except CodexAppServerResponseError as exc:
        if exc.code not in {-32601, -32602} and not (
            exc.code == -32600 and "unknown variant `config/read`" in (exc.message or "")
        ):
            raise
        _logger.info("Codex config/read unavailable; deferring to catalog default shaping")
        return None
    result = response.get("result")
    config = result.get("config") if isinstance(result, dict) else None
    model = config.get("model") if isinstance(config, dict) else None
    return model if isinstance(model, str) and model else None


def codex_catalog_fingerprint(launch: NativeCodexLaunch, *, codex_path: str | None = None) -> str:
    """The launch fingerprint keying codex's shared model catalog.

    One formula for every consumer (host boot probe, runner launch, live
    write-back), so they read and write the same catalog file. Callers
    fingerprint the SHAPE — a ``model=None`` resolution — so per-session
    picks never fragment the catalog.

    The Codex executable is part of the key. The catalog holds that
    binary's own answer, so an upgraded CLI must re-probe instead of
    serving model names the previous release printed. The binary is
    resolved the same way the probe launches it. Databricks profile keys also
    include the locally configured host, so repointing a profile is a miss.
    The configured app-server wrapper is part of the key too: the probe starts
    Codex through it, and the wrapper can change what model/list returns.

    :param launch: The resolved launch (``resolve_native_codex_launch``).
    :param codex_path: Optional Codex executable override, matching the
        one the caller's probe would launch.
    :returns: A stable fingerprint string.
    """
    from omnigent.models.model_catalog_store import binary_identity, fingerprint_of

    profile_host = _read_databrickscfg_host(launch.profile) if launch.profile is not None else None
    return fingerprint_of(
        "codex-native",
        "isolated-picker-v5",
        _codex_config_identity(_codex_home_config_source_from_env()),
        (launch.profile, (profile_host or "").rstrip("/")) if launch.profile is not None else None,
        launch.model,
        tuple(launch.config_overrides),
        binary_identity(codex_path or _find_codex_cli()),
        _configured_app_server_command(),
    )


def fresh_codex_launch_catalog(
    *, codex_path: str | None = None, launch: NativeCodexLaunch
) -> list[_JsonObject] | None:
    """Return a fresh persisted catalog for one launch shape, without probing."""
    from omnigent.models import model_catalog_store

    fingerprint = codex_catalog_fingerprint(launch, codex_path=codex_path)
    rows = model_catalog_store.read_catalog("codex-native", fingerprint)
    if rows is None or model_catalog_store.catalog_is_stale("codex-native", fingerprint):
        return None
    return rows


async def _codex_launch_catalog(
    *, codex_path: str | None, launch: NativeCodexLaunch | None, reprobe: bool
) -> list[_JsonObject] | None:
    """Read or refresh one launch shape without resolving a different probe shape."""
    from omnigent.models import model_catalog_store

    try:
        if launch is None:
            launch = await asyncio.to_thread(resolve_native_codex_launch, model=None)
    except Exception:
        _logger.warning("codex catalog: launch shape resolution failed", exc_info=True)
        return None
    fingerprint = codex_catalog_fingerprint(launch, codex_path=codex_path)

    async def _probe(*, allow_empty: bool) -> list[_JsonObject] | None:
        try:
            rows = await asyncio.wait_for(
                probe_codex_model_options(codex_path=codex_path, launch=launch),
                timeout=_MODEL_CATALOG_PROBE_TIMEOUT_SECONDS,
            )
        except Exception:  # noqa: BLE001 — probe failure means "no catalog", never a crash
            # Best-effort probe re-run on every catalog fetch; log once so a
            # persistently failing probe doesn't flood the logs.
            log_once(_logger, logging.WARNING, "codex catalog probe failed", exc_info=True)
            return None
        if rows or allow_empty:
            return rows
        # The probe answered empty while the store already holds a useful
        # answer. A hidden-only custom catalog is a real (empty, cacheable)
        # answer on cold discovery, but an empty refresh must not erase a
        # previously useful stored answer — the runner treats it as a failed
        # re-probe and keeps serving the stored rows.
        return None

    # Empty answers are cacheable when they confirm what is known: cold
    # discovery (no entry) and a refresh of an already-empty entry persist
    # [], advancing the timestamp so stale reads stop re-probing. Only a
    # refresh of a previously useful NONEMPTY answer treats empty as a
    # failed re-probe, leaving the stored rows serving.
    allow_empty = not model_catalog_store.read_catalog("codex-native", fingerprint)
    read = model_catalog_store.reprobe_catalog if reprobe else model_catalog_store.ensure_catalog
    return await read("codex-native", fingerprint, lambda: _probe(allow_empty=allow_empty))


async def codex_launch_catalog(
    *, codex_path: str | None = None, launch: NativeCodexLaunch | None = None
) -> list[_JsonObject] | None:
    """
    The shared codex catalog for a launch shape: store, then probe.

    Reads the on-disk catalog for the ``model=None`` launch shape; a miss
    pays one session-shaped probe (real auth linked in) and persists the
    answer — including a hidden-only catalog's honest empty answer — for
    every later consumer.

    :param codex_path: Optional Codex executable override.
    :param launch: An already-resolved ``model=None`` launch shape. When
        omitted, resolve the host's default shape.
    :returns: Catalog rows, or ``None`` when no catalog could be obtained.
    """
    return await _codex_launch_catalog(codex_path=codex_path, launch=launch, reprobe=False)


async def codex_reprobed_launch_catalog(
    *, codex_path: str | None = None, launch: NativeCodexLaunch | None = None
) -> list[_JsonObject] | None:
    """
    Await a fresh catalog for one launch shape, joining an in-flight probe.

    Failed or empty probes leave the stored catalog untouched; stale rows
    are never returned as the result of the refresh.

    :param codex_path: Optional Codex executable override.
    :param launch: An already-resolved ``model=None`` launch shape. When
        omitted, resolve the host's default shape.
    :returns: Fresh probe rows, or ``None`` when the probe failed.
    """
    return await _codex_launch_catalog(codex_path=codex_path, launch=launch, reprobe=True)


async def codex_launch_catalog_is_stale(
    *, codex_path: str | None = None, launch: NativeCodexLaunch | None = None
) -> bool:
    """
    Whether a launch shape's stored catalog is past the TTL.

    :param codex_path: Optional Codex executable override, matching the
        one :func:`codex_launch_catalog` would probe with.
    :param launch: An already-resolved ``model=None`` launch shape. When
        omitted, resolve the host's default shape.
    :returns: ``True`` when the store holds only a stale entry; ``False``
        when it is fresh, absent, or the launch shape cannot resolve.
    """
    from omnigent.models import model_catalog_store

    try:
        if launch is None:
            launch = await asyncio.to_thread(resolve_native_codex_launch, model=None)
    except Exception:  # noqa: BLE001 — a broken provider config means no catalog
        return False
    return model_catalog_store.catalog_is_stale(
        "codex-native", codex_catalog_fingerprint(launch, codex_path=codex_path)
    )


@dataclass(frozen=True)
class CodexLaunchModels:
    """
    The model list one Codex launch shape validates a pick against.

    :param rows: ``model/list``-shaped rows with one default marked, e.g.
        ``[{"id": "gpt-5.6-sol", "model": "gpt-5.6-sol", "isDefault": True}]``.
    :param stale: Whether the rows came from a stored catalog past its TTL.
    :param cached_fallback: Whether the rows are ucode's cached workspace
        listing, read because live discovery failed. That copy can predate a
        newly served model, so a pick it lacks is unknown rather than missing.
    """

    rows: list[_JsonObject]
    stale: bool
    cached_fallback: bool = False


async def codex_launch_models(
    *, codex_path: str | None = None, launch: NativeCodexLaunch, reload: bool = False
) -> CodexLaunchModels | None:
    """
    Resolve the models one launch shape can run.

    A Databricks profile launch runs what its workspace serves, so the
    workspace listing decides, default first; ucode's cached copy stands in,
    marked as a fallback, when live discovery fails. Every other shape uses
    Codex's own ``model/list`` from the shared store.

    :param codex_path: Optional Codex executable override.
    :param launch: An already-resolved ``model=None`` launch shape.
    :param reload: Await a fresh Codex catalog instead of reading the store.
    :returns: The shape's models, or ``None`` when the list is unknown
        (it failed or came back empty).
    """
    if launch.profile is not None:
        listing = await asyncio.to_thread(databricks_profile_codex_models, launch.profile)
        if not listing.ids:
            return None
        rows: list[_JsonObject] = [{"id": model, "model": model} for model in listing.ids]
        rows[0]["isDefault"] = True
        return CodexLaunchModels(rows=rows, stale=False, cached_fallback=listing.cached)
    if reload:
        fresh = await codex_reprobed_launch_catalog(codex_path=codex_path, launch=launch)
        return CodexLaunchModels(rows=fresh, stale=False) if fresh else None
    # Read staleness before the fetch can start a background probe.
    stale = await codex_launch_catalog_is_stale(codex_path=codex_path, launch=launch)
    stored = await codex_launch_catalog(codex_path=codex_path, launch=launch)
    return CodexLaunchModels(rows=stored, stale=stale) if stored else None


def _backfill_lease_is_running(db_path: Path) -> bool:
    """
    Report whether *db_path*'s backfill row holds a ``running`` lease.

    :param db_path: Codex state db, e.g. ``.../codex-home/state_5.sqlite``.
    :returns: ``True`` only when a ``running`` lease is confirmed; an
        unreadable db or a missing table reads ``False`` so startup
        proceeds unchanged.
    """
    try:
        # Lazy import: some Python builds lack ``_sqlite3``, and the host still
        # imports this module; without it the lease check is skipped.
        import sqlite3
    except ImportError:
        return False
    try:
        with contextlib.closing(sqlite3.connect(db_path, timeout=1.0)) as conn:
            row = conn.execute(
                "select count(*) from backfill_state where status = 'running'"
            ).fetchone()
    except sqlite3.Error:
        _logger.warning(
            "Could not inspect the codex state db %s for a backfill lease",
            db_path,
            exc_info=True,
        )
        return False
    return bool(row and row[0])


def _recover_orphaned_codex_backfill_lease(codex_home: Path, state_dir: Path) -> bool:
    """
    Expire a dead-owner ``running`` state-db backfill lease before launch.

    Codex's app-server refuses to start while the state db's backfill
    lease reads ``running``: it waits ~30s for the holder to finish, then
    exits 1 — inside the readiness budget, so the session terminal never
    comes up, and every relaunch fails the same way until the lease
    expires on its own (~15 minutes). A launch killed mid-backfill leaves
    exactly that lease behind. The CODEX_HOME here is private to one
    session, so once no live codex app-server is bound to the session's
    state dir the lease is provably orphaned; aging it past expiry makes
    codex's own reclaim path resume the backfill from its persisted
    watermark — no history is deleted.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param state_dir: Session state dir named on any live app-server's
        command line, e.g. ``~/.omnigent/codex-native/<hash>``.
    :returns: Whether an orphaned lease was expired.
    """
    try:
        leased = [
            db_path
            for db_path in sorted(codex_home.glob(_CODEX_STATE_DB_GLOB))
            if _backfill_lease_is_running(db_path)
        ]
    except OSError:
        return False
    if not leased:
        return False
    import sqlite3  # Importable: the lease check above needed it.

    if codex_native_process_alive_for_state_dir(state_dir):
        _logger.info(
            "Codex state-db backfill lease in %s is held by a live app-server; leaving it",
            codex_home,
        )
        return False
    expired = False
    for db_path in leased:
        try:
            with contextlib.closing(sqlite3.connect(db_path, timeout=1.0)) as conn, conn:
                # updated_at=0 reads as expired under any lease length codex picks.
                conn.execute("update backfill_state set updated_at = 0 where status = 'running'")
        except sqlite3.Error:
            _logger.warning(
                "Could not expire the orphaned codex backfill lease in %s",
                db_path,
                exc_info=True,
            )
            continue
        expired = True
        _logger.warning("Expired an orphaned codex state-db backfill lease in %s", db_path)
    return expired


def _configured_app_server_command() -> tuple[str, ...]:
    """The configured app-server wrapper, ``harness.codex-native.app_server``, or ``()``."""
    from omnigent.config import load_effective_config
    from omnigent.harness_startup_config import resolve_codex_app_server_command

    return resolve_codex_app_server_command(load_effective_config())


def _tagged_codex_argv0(codex_path: str, registry_tag: str) -> str:
    """Return the argv[0] carrying the crash-reap tag for a registered app-server."""
    return f"{Path(codex_path).name} {codex_native_session_tag_cmdline_arg(registry_tag)}"


def _build_native_codex_app_server_argv(
    *,
    tagged_argv0: str,
    listen_url: str,
    config_overrides: Sequence[str],
    launch_args: Sequence[str] = (),
) -> list[str]:
    """Build argv for the native Codex app-server subprocess.

    The ``-c`` overrides go before ``app-server``: Codex ignores top-level ``-c``
    once the subcommand has its own, so a wrapper that passes its own top-level
    ``-c`` (e.g. ucode) keeps it only if these join that group.

    :param launch_args: Args of a configured app-server wrapper, placed before
        everything else (see :func:`_configured_app_server_command`).
    """
    overrides = [arg for override in config_overrides for arg in ("-c", override)]
    return [tagged_argv0, *launch_args, *overrides, "app-server", "--listen", listen_url]


@dataclass
class CodexNativeAppServer:
    """
    Running native Codex app-server subprocess.

    :param codex_path: Executable path for the Codex CLI, e.g.
        ``"/usr/local/bin/codex"``.
    :param socket_path: Codex app-server Unix socket path.
    :param codex_home: Private per-session ``CODEX_HOME`` path.
    :param env: Environment for the app-server subprocess.
    :param config_overrides: Codex ``-c`` config override values. After
        :meth:`start`, a ``model_provider`` pin names the provider Codex
        actually runs, which a managed config layer can force.
    :param developer_instructions: Optional raw ``AgentSpec.instructions``
        (author-supplied, not framework-composed) appended to the private
        session config before app-server startup.
    :param cwd: Working directory for the app-server process.
    :param bridge_dir: Native Codex bridge directory, e.g.
        ``Path("~/.omnigent/codex-native/<hash>")``. The policy hook
        subprocess is pointed at it via ``--bridge-dir`` and reads the
        session id + Omnigent coordinates from it.
    :param ap_server_url: Omnigent server base URL the policy hook POSTs tool
        calls to, e.g. ``"http://127.0.0.1:8787"``. ``None`` registers
        and trusts the hook but writes no Omnigent coordinates, so the hook
        no-ops (no enforcement) until coordinates exist.
    :param ap_auth_headers: Outbound auth headers for the policy hook's
        Omnigent requests, e.g. ``{"Authorization": "Bearer <token>"}``.
    :param python_executable: Python executable the policy hook command
        runs, e.g. ``"/path/to/.venv/bin/python"``. ``None`` uses
        :data:`sys.executable`.
    :param policy_hook_disabled_reason: Runtime field set by
        :meth:`start`: ``None`` when the tool-call policy hook is active
        (registered + trusted), or a human-readable reason string when it
        is NOT enforced for this session — codex too old, or the trust
        handshake failed. Hook problems are non-fatal (fail-open): the
        session still starts and this reason is surfaced as a web-UI
        notice rather than blocking session creation. Not a constructor
        input — defaults ``None`` until ``start``.
    :param pinned_model: Session-pinned model id written into the
        per-session ``config.toml`` at start, or ``None``. Keeps the
        forwarder's config.toml model mirror (and the cost gate's hook
        read) consistent with what the session was launched to run.
    :param pinned_effort: Session-persisted reasoning effort written as
        ``model_reasoning_effort`` into the per-session ``config.toml`` at
        start, or ``None`` to keep the copied config's value.
    :param model_catalog_rows: Fresh rows from the shared, launch-shaped
        ``model/list`` catalog. When present, startup derives migration
        acknowledgements locally instead of spawning ``codex debug models``.
    :param trust_project: Whether to trust :attr:`cwd` in the private
        session config before startup. Runner-owned headless sessions set
        this because nobody can answer Codex's project-trust TUI prompt.
        Interactive CLI sessions leave it disabled.
    :param trust_all_hooks: Whether to persist trust for every merged hook
        (user hooks included) during :meth:`start`. Runner-owned headless
        sessions set this because codex ignores their
        ``--dangerously-bypass-hook-trust`` flag for the startup
        hook-review screen on a persistent ``resume`` attach; persisted
        trust keeps that interactive screen from stranding a resumed web
        session (see :func:`trust_all_codex_hooks`). Interactive CLI
        sessions leave it disabled so a human reviews their own hooks.
    :param policy_notice_pending: One-shot flag: ``True`` once a degrade
        reason is recorded, until the runner's terminal-ensure handler
        surfaces it to Omnigent (which posts a single durable banner). Prevents
        re-posting the same notice on every subsequent ensure. Not a
        constructor input.
    :param reconcile_process_registry: Whether startup synchronously performs
        host-global crash registry maintenance. Runner-owned launches delegate
        it to the host janitor; standalone callers keep the safe default.
    :param config_profile: Codex user config-file profile materialized into
        the private user layer before app-server and terminal startup.
    :param writable_roots: Absolute ``--add-dir`` directories from the launch
        args, added to the private config's workspace-write roots at start
        because a ``--remote`` TUI cannot carry them.
    """

    codex_path: str
    socket_path: Path
    codex_home: Path
    env: dict[str, str]
    config_overrides: list[str]
    cwd: Path
    bridge_dir: Path
    developer_instructions: str | None = None
    ap_server_url: str | None = None
    ap_auth_headers: dict[str, str] | None = None
    python_executable: str | None = None
    listen_url: str | None = None
    proc: asyncio.subprocess.Process | None = None
    stderr_task: asyncio.Task[None] | None = None
    recent_stderr: list[str] | None = None
    policy_hook_disabled_reason: str | None = None
    policy_notice_pending: bool = False
    pinned_model: str | None = None
    pinned_effort: str | None = None
    model_catalog_rows: list[_JsonObject] | None = None
    process_registry_tag: str | None = None
    process_owner_lock: CodexNativeProcessOwnerLock | None = None
    codex_cli_version: tuple[int, int, int] | None = None
    trust_project: bool = False
    trust_all_hooks: bool = False
    router_hooks_registered: bool = False
    policy_hook_registered: bool = False
    reconcile_process_registry: bool = True
    config_profile: str | None = None
    session_id: str | None = None
    writable_roots: tuple[str, ...] = ()
    app_server_command: tuple[str, ...] = ()
    active_harnesses: Collection[str] | None = None
    stderr_capture_error_type: str | None = field(default=None, init=False)
    # First TLS certificate failure the launcher printed; mirrored into the
    # bridge so the forwarder can fail a stuck turn with the cause.
    certificate_failure: CertificateFailure | None = field(default=None, init=False)
    # Set when the session is closing for good: close() then stops codex's MCP servers first.
    stop_mcp_servers_on_close: bool = field(default=False, init=False)
    _stderr_diagnostics: CodexStderrDiagnostics | None = field(default=None, init=False)

    def _mcp_launch_context(self) -> tuple[Sequence[str], Path]:
        """Resolve only supported strict-mode commands before inspecting CLI config."""
        from omnigent.config import global_config_path
        from omnigent.host.harness_startup import (
            env_wrapper_chdir,
            env_wrapper_command,
            env_wrapper_environment,
        )
        from omnigent.mcp_disabled_servers import McpStrictModeError
        from omnigent.mcp_inheritance import resolve_mcp_inheritance

        configured = self.app_server_command or (self.codex_path,)
        executable = configured[0]
        args = list(configured[1:])
        cwd = self.cwd
        if resolve_mcp_inheritance("codex-native").inherit:
            return tuple(args), cwd

        def refuse() -> NoReturn:
            raise McpStrictModeError(
                "codex-native",
                global_config_path(),
                "unresolved app-server launch context",
                problem=(
                    "strict MCP discovery requires Codex directly or a supported env wrapper "
                    "that preserves the session's private CODEX_HOME"
                ),
            )

        if Path(executable).name == "env":
            env = {**self.env, "CODEX_HOME": str(self.codex_home)}
            wrapper = env_wrapper_environment(executable, args, env)
            command = env_wrapper_command(executable, args, env)
            if wrapper is None or command is None:
                refuse()
            changed = env_wrapper_chdir(executable, args, env)
            if changed is not None:
                cwd = (cwd / changed).resolve()
            effective = dict(env) if wrapper.inherit else {}
            for name in wrapper.unset:
                effective.pop(name, None)
            effective.update(wrapper.variables)
            home = effective.get("CODEX_HOME")
            if not home or (cwd / home).resolve() != self.codex_home.resolve():
                refuse()
            executable, args = command
        if Path(executable).name != "codex" and executable != self.codex_path:
            refuse()
        return tuple(args), codex_workspace_roots(args, cwd)[0]

    async def _spawn_app_server_process(self, resolved_listen: str) -> None:
        """
        Spawn one app-server attempt, for the initial launch or a silent-start respawn.

        :param resolved_listen: Resolved listen URL (unix:// or ws://).
        :returns: None.
        """
        self.process_registry_tag = f"codex-native-{uuid.uuid4().hex}"
        executable, *launch_args = self.app_server_command or (self.codex_path,)
        if self.policy_hook_registered:
            launch_args = _without_hooks_feature_disable(launch_args)
        argv = _build_native_codex_app_server_argv(
            tagged_argv0=_tagged_codex_argv0(executable, self.process_registry_tag),
            listen_url=resolved_listen,
            config_overrides=self.config_overrides,
            launch_args=launch_args,
        )
        proc_env = codex_app_server_diagnostic_env(
            {**self.env, "CODEX_HOME": str(self.codex_home)}
        )
        self.process_owner_lock = acquire_codex_native_process_owner_lock()
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=proc_env,
                cwd=str(self.cwd),
                executable=executable,
                **_proc.spawn_kwargs(),
            )
        except BaseException:
            if self.process_owner_lock is not None:
                self.process_owner_lock.close()
                self.process_owner_lock = None
            raise
        if self.process_owner_lock is not None:
            register_codex_native_process(
                pid=self.proc.pid,
                pgid=_process_group_id(self.proc),
                session_tag=self.process_registry_tag,
                owner_lock_path=self.process_owner_lock.path,
            )
        self.recent_stderr = []
        self.stderr_task = asyncio.create_task(
            self._stderr_loop(),
            name="codex-native-app-server-stderr",
        )

    async def start(self) -> None:
        """
        Start the Codex app-server and wait for the socket.

        :returns: None.
        :raises OmnigentError: ``WORKSPACE_MISSING`` when the session's working
            directory was removed, e.g. a deleted git worktree.
        """
        if not self.cwd.is_dir():
            # Spawning in it would only fail with a bare ENOENT; name the cause.
            raise OmnigentError(
                "The session workspace is no longer available.", code=ErrorCode.WORKSPACE_MISSING
            )
        config_source = _codex_home_config_source_from_env()
        if self.codex_home.resolve() == config_source.resolve():
            raise ValueError(
                "Omnigent could not isolate this session's Codex configuration. "
                "Startup was stopped to protect your shared config. Please report this as a bug."
            )
        self.codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.codex_home, 0o700)
        # A previous launch's certificate record must not fail this launch's turns.
        clear_certificate_failure(self.bridge_dir)
        if self.listen_url is None or self.listen_url.startswith("unix://"):
            with contextlib.suppress(FileNotFoundError):
                self.socket_path.unlink()
        # Native policy enforcement needs codex's hook-trust protocol
        # (``currentHash`` / ``trustStatus`` in ``hooks/list``), added in
        # codex 0.129. Below that the hook can never be trusted, so
        # registering it would only fail at the trust gate. Probed before
        # the home is populated: on an unsupported codex no hooks file is
        # generated at all, so the user's hooks.json must still be
        # symlinked in rather than left missing. A version we cannot parse
        # (``None``) is treated as supported so a flaky probe never
        # silently disables enforcement — a genuine trust failure is then
        # caught below.
        codex_version = await _codex_cli_version(self.codex_path)
        self.codex_cli_version = codex_version
        policy_hooks_supported = (
            codex_version is None or codex_version >= _MIN_POLICY_HOOK_CODEX_VERSION
        )
        # When the runner advertises a route-subagent endpoint, the generated
        # hooks file owns hooks.json, so the user's copy is merged in rather
        # than symlinked over. The runner advertises it for auto-harness Smart
        # Routing sessions only, so its presence is also this session class's
        # signature — see ``ensure_session_router_quietly``.
        router_bridge_dir = codex_router_bridge_dir(self.env)
        if router_bridge_dir is not None:
            # A CLI too old for the spawn gate gets no routing hooks at all, so
            # routing no-ops instead of blocking the launch. Everything keyed
            # off the advertisement below (generated hooks.json, the routed-spawn
            # tool pre-approvals) then falls back to the plain shape.
            skip_reason = codex_routing_hook_skip_reason(codex_version)
            if skip_reason is not None:
                _logger.warning("%s", skip_reason)
                router_bridge_dir = None
        self.router_hooks_registered = router_bridge_dir is not None and policy_hooks_supported
        routed_spawns = router_bridge_dir is not None
        minimal_config = codex_minimal_config_requested()
        mcp_servers = read_codex_mcp_servers(
            config_source,
            self.config_profile,
            codex_version=codex_version,
            minimal_config=minimal_config,
        )
        model_migration_target: str | None = None
        catalog: object = self.model_catalog_rows
        if self.trust_project and self.pinned_model:
            catalog_entry = _codex_model_catalog_entry(catalog, self.pinned_model)
            # ``model/list`` excludes hidden rows. A selected legacy model may
            # therefore be absent even from a fresh snapshot. A present row
            # with malformed migration metadata is also unsafe to trust.
            if catalog_entry is None or _codex_model_upgrade_metadata_is_malformed(catalog_entry):
                catalog = await asyncio.to_thread(
                    read_codex_model_catalog,
                    self.codex_path,
                    config_source,
                    timeout=_MODEL_MIGRATION_CATALOG_TIMEOUT_SECONDS,
                )
            model_migration_target = _codex_model_upgrade_target(catalog, self.pinned_model)
        # Off the loop: this copies/symlinks a home AND (on a Smart Routing
        # session) shells out to ``codex debug models`` with a 10s timeout. Run
        # inline it stalled every other session sharing this event loop for that
        # long — which is also why a plain session must never reach the probe.
        await asyncio.to_thread(
            _populate_codex_home_config,
            self.codex_home,
            config_source,
            inject_hooks=self.router_hooks_registered,
            extend_model_catalog=codex_extended_catalog_requested(self.env),
            supported_efforts=CODEX_NATIVE_EFFORTS,
            minimal_config=minimal_config,
        )
        compose_profile_instructions = _materialize_codex_profile_for_start(
            self.codex_home,
            config_source,
            self.config_profile,
            codex_version=codex_version,
            agent_instructions=self.developer_instructions,
        )
        if self.trust_project:
            _trust_codex_project(self.codex_home, self.cwd)
        _add_codex_writable_roots(self.codex_home, self.writable_roots)
        # Write the MCP server config into config.toml so the app-server
        # discovers it at config load. The -c overrides may not be honored
        # by `codex app-server`, so we write directly to the file.
        _inject_mcp_server_config(
            self.codex_home,
            self.bridge_dir,
            self.python_executable,
            mcp_servers=mcp_servers,
            routed_spawns=routed_spawns,
        )
        if self.pinned_model:
            _pin_codex_config_model(self.codex_home, self.pinned_model)
            if model_migration_target is not None:
                _acknowledge_codex_model_migration(
                    self.codex_home,
                    self.pinned_model,
                    model_migration_target,
                )
        effective_model = self.pinned_model or read_codex_home_config_model(self.codex_home)
        requested_effort = self.pinned_effort or read_codex_home_config_effort(self.codex_home)
        effective_effort = clamp_codex_effort_for_model(requested_effort, effective_model, catalog)
        if effective_effort and (self.pinned_effort or effective_effort != requested_effort):
            _pin_codex_config_effort(self.codex_home, effective_effort, effective_model)
        _sync_codex_developer_instructions(
            self.codex_home,
            self.developer_instructions,
            use_current_base=compose_profile_instructions,
        )
        self.config_overrides = await prepare_codex_provider_config(
            self.codex_home,
            self.config_overrides,
            source_home=config_source,
            codex_path=self.codex_path,
            cwd=self.cwd,
            env=self.env,
            client_surface=self.env.get(CLIENT_SURFACE_ENV_VAR),
            app_server_command=self.app_server_command,
        )
        await self._prepare_launch_model_catalog(effective_model)
        policy_hook_registered = False
        if codex_version is not None and not policy_hooks_supported:
            self._disable_policy_hook(
                f"Codex CLI {_format_codex_version(codex_version)} is older than "
                f"{_format_codex_version(_MIN_POLICY_HOOK_CODEX_VERSION)}; upgrade "
                "codex to enforce tool-call policies."
            )
        else:
            # Register the Omnigent policy hook in this private CODEX_HOME
            # *before* launching the app-server so codex discovers it at
            # config load. The Omnigent coordinates the hook subprocess
            # needs go in the bridge dir's policy_hook.json; without
            # ap_server_url the hook is still registered + trusted but
            # no-ops.
            _write_codex_policy_hooks_file(
                self.codex_home,
                self.bridge_dir,
                self.python_executable,
                router_bridge_dir=router_bridge_dir,
                router_session_id=codex_router_session_id(self.env),
                user_hooks_source=config_source / _CODEX_HOOKS_FILE,
                # The runner only advertises a route-turn endpoint for a
                # session that launched with Smart Routing on, so its presence
                # is the switch for the first-message routing hook. Same
                # rendezvous-as-switch shape as the subagent router above.
                turn_routing=_turn_router_advertised(self.bridge_dir),
            )
            if self.ap_server_url:
                write_policy_hook_config(
                    self.bridge_dir,
                    ap_server_url=self.ap_server_url,
                    ap_auth_headers=self.ap_auth_headers or {},
                )
            policy_hook_registered = True
        self.policy_hook_registered = policy_hook_registered
        if self.reconcile_process_registry:
            reconcile_codex_native_process_registry()
        # Off the loop: sqlite reads plus, only when a lease is found, one
        # machine-wide ps scan.
        await asyncio.to_thread(
            _recover_orphaned_codex_backfill_lease,
            self.codex_home,
            self.bridge_dir,
        )
        resolved_listen = self.listen_url or f"unix://{self.socket_path}"
        effort_catalog_transport = self.listen_url or str(self.socket_path)
        _effort_catalog_cache.pop(effort_catalog_transport, None)
        _effort_catalog_misses.pop(effort_catalog_transport, None)
        from omnigent.mcp_disabled_servers import (
            RELAUNCH_WITHOUT_OVERRIDES_EVENT,
            plan_codex_launch,
        )

        mcp_launch_args, mcp_launch_cwd = self._mcp_launch_context()
        mcp_plan = plan_codex_launch(
            self.config_overrides,
            executor="codex-native",
            active_harnesses=self.active_harnesses,
            codex_home=self.codex_home,
            cwd=mcp_launch_cwd,
            launch_args=mcp_launch_args,
        )
        self.config_overrides = list(mcp_plan.config_overrides)
        if policy_hook_registered:
            self.config_overrides = _pin_codex_hooks_feature(
                self.config_overrides, self.config_profile
            )
        await self._spawn_app_server_process(resolved_listen)
        # Ordering invariant: hooks.json is written before the spawn above,
        # and the trust handshake must complete before the first turn — codex
        # resolves trust when it dispatches a hook, so trust landing after the
        # spawn is fine, but a turn started before it runs unhooked. The
        # handshake cannot precede the spawn (``hooks/list`` is an app-server
        # RPC), so callers must not launch the TUI or dispatch a turn until
        # ``start()`` returns.
        # Readiness failure (the app-server never came up) is fatal and
        # tears down the subprocess so it is not orphaned. Policy-hook
        # trust, by contrast, is best-effort: a trust failure degrades the
        # session to "no enforcement" with a surfaced reason rather than
        # blocking session creation (fail-open). ``BaseException`` on the
        # outer guard so a cancellation mid-trust still tears down.
        try:
            try:
                try:
                    startup_client = await self._wait_until_ready()
                except _CodexAppServerStartupResourceUnavailable:
                    raise
                except Exception:
                    fallback = mcp_plan.overrides_after_early_exit()
                    if (
                        fallback is None
                        or self.proc is None
                        or not await subprocess_exited(self.proc)
                    ):
                        raise
                    _logger.warning(RELAUNCH_WITHOUT_OVERRIDES_EVENT)
                    await self.close()
                    self.certificate_failure = None
                    clear_certificate_failure(self.bridge_dir)
                    self.config_overrides = list(fallback)
                    if policy_hook_registered:
                        # The fallback was captured before the pin, so the respawn needs it again.
                        self.config_overrides = _pin_codex_hooks_feature(
                            self.config_overrides, self.config_profile
                        )
                    if resolved_listen.startswith("unix://"):
                        self.socket_path.unlink(missing_ok=True)
                    await self._spawn_app_server_process(resolved_listen)
                    startup_client = await self._wait_until_ready()
            except (
                CodexAppServerSilentStartTimeout,
                _CodexAppServerStartupResourceUnavailable,
            ) as transient:
                silent = isinstance(transient, CodexAppServerSilentStartTimeout)
                retry_details: dict[str, object] = {
                    "recent_stderr_bytes": sum(
                        len(line.encode("utf-8")) for line in (self.recent_stderr or [])
                    )
                }
                if isinstance(transient, CodexAppServerSilentStartTimeout):
                    retry_details.update(
                        recent_stderr_bytes=transient.recent_stderr_bytes,
                        last_error_type=transient.last_error_type,
                    )
                # No caller can start a turn before initialization. Keep the
                # transport callers already captured when replacing this child.
                with contextlib.suppress(Exception):  # diagnostics never block recovery
                    _logger.warning(
                        "%s (recent_stderr_bytes=%d); respawning it once on the same transport",
                        "Codex app-server never initialized and is still running"
                        if silent
                        else "Codex app-server exited while startup resources were unavailable",
                        retry_details["recent_stderr_bytes"],
                        extra=self._startup_snapshot_event(
                            "codex_app_server_silent_start_respawn"
                            if silent
                            else "codex_app_server_resource_start_respawn",
                            transient,
                            **retry_details,
                        ),
                    )
                await self.close()
                # Diagnostics from a process that never served must not fail
                # the replacement's turns.
                self.certificate_failure = None
                clear_certificate_failure(self.bridge_dir)
                if resolved_listen.startswith("unix://"):
                    with contextlib.suppress(FileNotFoundError):
                        self.socket_path.unlink()
                if not silent:
                    await asyncio.sleep(0.5)
                await self._spawn_app_server_process(resolved_listen)
                # The replacement gets a full readiness budget; another
                # retryable failure is final, even if its cause differs.
                try:
                    startup_client = await self._wait_until_ready()
                except (
                    CodexAppServerSilentStartTimeout,
                    _CodexAppServerStartupResourceUnavailable,
                ) as second:
                    raise RuntimeError(str(second)) from second
            try:
                # Standalone CLI launches may have no shared catalog snapshot.
                # Correct their copied defaults before a TUI creates its thread.
                if (
                    effective_model
                    and effective_effort
                    and _codex_model_catalog_entry(catalog, effective_model) is None
                ):
                    resolved_effort = effective_effort
                    try:
                        resolved_effort = await resolve_codex_effort_for_model(
                            startup_client,
                            effective_effort,
                            effective_model,
                            transport=effort_catalog_transport,
                        )
                        if resolved_effort != effective_effort:
                            await asyncio.wait_for(
                                startup_client.request(
                                    "config/batchWrite",
                                    {
                                        "filePath": str(self.codex_home / "config.toml"),
                                        "edits": [
                                            {
                                                "keyPath": "model_reasoning_effort",
                                                "value": resolved_effort,
                                                "mergeStrategy": "replace",
                                            }
                                        ],
                                    },
                                ),
                                timeout=_EFFORT_REPAIR_WRITE_TIMEOUT_SECONDS,
                            )
                    except Exception:
                        _logger.warning(
                            "Could not persist supported Codex reasoning effort at startup",
                            exc_info=True,
                        )
                        if resolved_effort != effective_effort:
                            # The app-server and TUI read this file when the thread is created.
                            # If it cannot be written either, stop rather than launch the pair.
                            _pin_codex_config_effort(
                                self.codex_home, resolved_effort, effective_model
                            )
                await self._pin_effective_model_provider(startup_client)
                if self.policy_hook_disabled_reason is None:
                    try:
                        await self._trust_policy_hooks(client=startup_client)
                    except Exception as exc:  # noqa: BLE001 - classified below
                        if policy_hook_registered:
                            # The session would run ungated: degrade and count it.
                            _logger.warning(
                                "Codex policy hook could not be established (outcome %s): %s",
                                "would_refuse",
                                exc,
                                extra=debug_event(
                                    "codex_policy_hook_fail_closed",
                                    site="startup_trust",
                                    outcome="would_refuse",
                                ),
                            )
                        self._disable_policy_hook(f"Codex policy hook could not be trusted: {exc}")
            finally:
                try:
                    await startup_client.close()
                except Exception:
                    _logger.warning("Could not close Codex startup client", exc_info=True)
        except BaseException as exc:
            if isinstance(exc, Exception):
                self._log_startup_failure_snapshot(exc)
            await self.close()
            raise

    def _startup_snapshot_event(
        self, event_name: str, exc: Exception, **attributes: object
    ) -> dict[str, object]:
        """Build a debug event carrying the owned child's state before ``close()`` discards it."""
        diagnostics: dict[str, object]
        try:
            diagnostics = collect_codex_startup_diagnostics(self)
        except Exception as diagnostics_error:  # noqa: BLE001 - never replace the startup error
            diagnostics = {"diagnostics_error_type": type(diagnostics_error).__name__}
        event = debug_event(event_name, session_id=self.session_id)
        event["attributes"] = {
            "harness": "codex-native",
            "phase": "app_server_startup",
            "exception_type": type(exc).__name__,
            **diagnostics,
            **attributes,
        }
        return event

    def _log_startup_failure_snapshot(self, exc: Exception) -> None:
        """Record the owned child's state before ``close()`` discards it."""
        with contextlib.suppress(Exception):
            _logger.warning(
                "Codex app-server startup failed before cleanup",
                extra=self._startup_snapshot_event("codex_app_server_start_failed", exc),
            )

    async def _prepare_launch_model_catalog(self, model: str | None) -> None:
        # Codex binary, not the launcher: a wrapper may be slow or lack `debug models`.
        # But with a configured launcher, skip the probe entirely: a wrapper injects
        # its own launch-only `model_catalog_json` with live models, and our later
        # `-c` override would replace (not merge) it with a persisted-config-derived
        # catalog, dropping those live-only models.
        if not model or self.app_server_command:
            return
        launch_catalog = await asyncio.to_thread(
            write_launch_model_catalog,
            self.codex_home,
            model,
            command=[
                self.codex_path,
                *(arg for override in self.config_overrides for arg in ("-c", override)),
            ],
            env=self.env,
            cwd=self.cwd,
        )
        if launch_catalog is not None:
            self.config_overrides.append(f"model_catalog_json={json.dumps(str(launch_catalog))}")

    async def _pin_effective_model_provider(self, client: CodexAppServerClient) -> None:
        """
        Persist Codex's effective provider attribution and ``model_provider`` pin.

        A managed config layer outranks ``-c model_provider``, but a ``--remote``
        TUI still starts its thread under the pinned provider, and Codex 0.166+
        then refuses every turn on that thread.

        :param client: Initialized startup client.
        :returns: None.
        """
        check_model_provider = (
            self.codex_cli_version is None
            or self.codex_cli_version >= _MIN_MODEL_PROVIDER_CHECK_CODEX_VERSION
        ) and any(
            override.startswith(_MODEL_PROVIDER_OVERRIDE_PREFIX)
            for override in self.config_overrides
        )
        refresh_attribution = bool(self.app_server_command)
        if not refresh_attribution and not check_model_provider:
            return
        try:
            response = await asyncio.wait_for(
                client.request("config/read", {"includeLayers": False, "cwd": str(self.cwd)}),
                timeout=_MODEL_PROVIDER_READ_TIMEOUT_SECONDS,
            )
        except Exception:  # the launch's own pin is still usable
            _logger.warning("Could not read Codex's effective model provider", exc_info=True)
            return
        result = response.get("result")
        config = result.get("config") if isinstance(result, dict) else None
        providers = config.get("model_providers") if isinstance(config, dict) else None
        if refresh_attribution and isinstance(providers, dict) and providers:
            # Wrappers add launch-only attribution that is absent from their saved layer.
            try:
                self.config_overrides = materialize_codex_provider_config(
                    self.codex_home,
                    self.config_overrides,
                    client_surface=self.env.get(CLIENT_SURFACE_ENV_VAR),
                    effective_providers=providers,
                )
            except Exception:
                _logger.warning(
                    "Could not persist Codex's effective provider attribution", exc_info=True
                )
        if not check_model_provider:
            return
        effective = config.get("model_provider") if isinstance(config, dict) else None
        if not isinstance(effective, str) or not effective:
            return
        pin = f"{_MODEL_PROVIDER_OVERRIDE_PREFIX}{json.dumps(effective)}"
        overrides = [
            pin if override.startswith(_MODEL_PROVIDER_OVERRIDE_PREFIX) else override
            for override in self.config_overrides
        ]
        if overrides != self.config_overrides:
            _logger.warning(
                "Codex runs model provider %r over this launch's pin (likely a managed "
                "config); the terminal uses it too",
                effective,
            )
            self.config_overrides = overrides

    async def _trust_policy_hooks(self, *, client: CodexAppServerClient | None = None) -> None:
        """
        Mark the registered Omnigent policy hook as trusted.

        A freshly-written non-managed hook is ``untrusted`` and codex
        silently skips untrusted hooks — for a policy gate that is a
        fail-open. It reuses the initialized startup client when supplied;
        direct callers get a transient client. The same ``hooks/list`` →
        ``config/batchWrite`` trust flow codex's own TUI uses then verifies
        the hook is trusted. ``--listen`` may be a unix socket (local CLI) or
        a loopback websocket (host runner); both transports are handled.

        :returns: None.
        :raises RuntimeError: If the policy hook is missing from the
            discovered set or remains untrusted after the trust write —
            either condition means enforcement would silently not run.
            The message is augmented with codex's captured configuration
            error (see :meth:`_codex_config_error_hint`) when present.
        """
        owns_client = client is None
        if client is None:
            client = self._transient_trust_client()
        try:
            if owns_client:
                await client.connect()
            await trust_native_policy_hooks(client, cwd=str(self.cwd))
            # Routing hooks live in the same generated file but under a
            # different module, so they need their own trust pass. Best
            # effort: a routing-trust failure must not disable the policy
            # gate, so it is logged instead of raised.
            if self.router_hooks_registered:
                try:
                    await trust_codex_router_hooks(client.request, cwd=str(self.cwd))
                except Exception:
                    _logger.warning(
                        "codex subagent-routing hook trust failed; routing will not be enforced",
                        exc_info=True,
                    )
            # Runner-owned sessions launch the TUI with
            # ``--dangerously-bypass-hook-trust``, but codex ignores that flag
            # for the startup hook-review screen on a persistent ``resume``
            # attach, stranding a resumed web session behind the interactive
            # "Hooks need review" prompt. Persist trust for every merged hook so
            # the review finds nothing to review. Best effort: a failure only
            # risks the review screen reappearing, never blocks startup.
            if self.trust_all_hooks:
                try:
                    still_untrusted = await trust_all_codex_hooks(
                        client.request, cwd=str(self.cwd)
                    )
                    if still_untrusted:
                        _logger.warning(
                            "codex hook trust-all left %d hook(s) untrusted; the startup "
                            "hook-review screen may still appear on resume: %s",
                            len(still_untrusted),
                            ", ".join(still_untrusted),
                        )
                except Exception:
                    _logger.warning(
                        "codex hook trust-all failed; the startup hook-review screen "
                        "may appear on resume",
                        exc_info=True,
                    )
        except RuntimeError as exc:
            raise RuntimeError(f"{exc}{self._codex_config_error_hint()}") from exc
        finally:
            if owns_client:
                await client.close()

    def _transient_trust_client(self) -> CodexAppServerClient:
        """
        Return an unconnected client for this app-server's listener.

        ``--listen`` may be a loopback websocket (host runner) or a unix socket
        (local CLI); both transports are handled.
        """
        if self.listen_url and self.listen_url.startswith("ws://"):
            return CodexAppServerClient(
                ws_url=self.listen_url,
                client_name="omnigent-policy-trust",
            )
        return CodexAppServerClient(
            self.socket_path,
            client_name="omnigent-policy-trust",
        )

    async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str] | None:
        """
        Re-run trust for plugin hooks that appeared after startup.

        A plugin refresh can add hooks after the startup pass, and Codex then
        raises its review screen. The hook-review mirror calls this before it
        posts a card. Only plugin-sourced hooks are trusted; see
        :func:`trust_plugin_codex_hooks`. It opens a transient client, as
        :meth:`_trust_policy_hooks` does for direct callers.

        :param review_hook_count: How many hooks Codex's review counts, or ``None``.
        :returns: Keys of hooks still untrusted, from any source; empty when every
            hook is trusted; ``None`` when the listing can't account for the review.
        :raises Exception: If the app-server cannot be reached or the trust
            write fails; the caller decides the fallback.
        """
        client = self._transient_trust_client()
        try:
            await client.connect()
            return await trust_plugin_codex_hooks(
                client.request, cwd=str(self.cwd), review_hook_count=review_hook_count
            )
        finally:
            await client.close()

    def _codex_config_error_hint(self) -> str:
        """
        Return a hint drawn from codex stderr when policy-hook trust fails.

        Codex logs ``Invalid configuration; using defaults`` when the
        per-session ``config.toml`` is not valid TOML, then loads zero
        hooks — the most common cause of a "not discovered" failure.
        Surfacing the captured stderr line (which the trust handshake
        otherwise never sees) turns an opaque failure into a
        self-diagnosing error pointing at the offending config file.

        :returns: A space-prefixed hint string, or ``""`` when codex
            reported no configuration problem.
        """
        config_errors = [
            line for line in (self.recent_stderr or []) if "Invalid configuration" in line
        ]
        if not config_errors:
            return ""
        joined = " | ".join(config_errors[-3:])
        return (
            f" Codex reported a configuration problem (the per-session config "
            f"{self.codex_home / 'config.toml'} is likely invalid TOML, so codex "
            f"loaded no hooks): {joined}"
        )

    def _disable_policy_hook(self, reason: str) -> None:
        """
        Record that tool-call policy enforcement is inactive (fail-open).

        Single entry point used by :meth:`start` for both degrade paths
        (codex too old, trust handshake failed). Stores the reason, flags
        a one-shot web-UI notice for the runner's ensure handler to
        surface, and logs (see :meth:`_warn_policy_hook_disabled`).

        :param reason: Human-readable cause, e.g. ``"Codex CLI 0.128.0 is
            older than 0.129.0; upgrade codex to enforce tool-call
            policies."``.
        :returns: None.
        """
        self.policy_hook_disabled_reason = reason
        self.policy_notice_pending = True
        self._warn_policy_hook_disabled()

    def _warn_policy_hook_disabled(self) -> None:
        """
        Log that tool-call policy enforcement is inactive for this session.

        Called by :meth:`start` when it degrades the session to "no
        enforcement" — either codex is too old to trust the hook, or the
        trust handshake failed. The reason is in
        :attr:`policy_hook_disabled_reason`. When Omnigent coordinates are
        present (``ap_server_url`` set) enforcement was intended, so this
        is a loud ``warning``; otherwise nothing would have been enforced
        anyway and it is an ``info``.

        :returns: None.
        """
        message = "Native tool-call policy enforcement is NOT active for this session: %s"
        if self.ap_server_url:
            _logger.warning(message, self.policy_hook_disabled_reason)
        else:
            _logger.info(message, self.policy_hook_disabled_reason)

    async def close(self) -> None:
        """
        Stop the app-server subprocess.

        :returns: None.
        """
        if self.proc is not None and self.proc.returncode is None:
            try:
                if self.stop_mcp_servers_on_close:
                    listen = self.listen_url or f"unix://{self.socket_path}"
                    await _stop_codex_mcp_servers(self.proc.pid, listen)
            finally:
                # Even a cancelled or failed pre-stop must not leave codex running.
                _terminate_process_tree(self.proc)
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=5.0)
            except TimeoutError:
                _kill_process_tree(self.proc)
                await self.proc.wait()
        if self.process_registry_tag is not None:
            unregister_codex_native_process(self.process_registry_tag)
        if self.process_owner_lock is not None:
            self.process_owner_lock.close()
        try:
            if self.stderr_task is not None and self._stderr_diagnostics is not None:
                # The process has exited; allow buffered output to reach EOF.
                # A descendant can still hold the pipe open, so bound the wait.
                await asyncio.wait({self.stderr_task}, timeout=1.0)
        finally:
            try:
                if self.stderr_task is not None:
                    self.stderr_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await self.stderr_task
            finally:
                diagnostics, self._stderr_diagnostics = self._stderr_diagnostics, None
                self.proc = None
                self.stderr_task = None
                self.process_registry_tag = None
                self.process_owner_lock = None
                if diagnostics is not None:
                    diagnostics.finish()
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(diagnostics.close)

    async def _wait_until_ready(self) -> CodexAppServerClient:
        """
        Wait until the app-server socket accepts an initialized
        client, and return that connection for startup RPCs.

        The budget bounds both connection retries and the initialize handshake.

        :returns: Connected app-server client. The caller owns it.
        :raises CodexAppServerSilentStartTimeout: If the budget expires while
            the process is still alive and never initialized; ``start()``
            respawns it once.
        :raises CodexModelProviderMissingError: If the app-server exits because
            its config selects an undefined model provider.
        :raises _CodexAppServerStartupResourceUnavailable: If initialization
            exits on an explicit temporary resource refusal.
        :raises RuntimeError: If the app-server exits early.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _APP_SERVER_READY_TIMEOUT_SECONDS
        last_error: Exception | None = None
        while loop.time() < deadline:
            if self.proc is not None and self.proc.returncode is not None:
                if self.stderr_task is not None:
                    # Buffered fatal output may still be waiting in the pipe.
                    await asyncio.wait({self.stderr_task}, timeout=1.0)
                recent_stderr = self.recent_stderr or []
                provider = _missing_model_provider(recent_stderr)
                if provider is not None:
                    raise CodexModelProviderMissingError(
                        provider, _codex_home_config_source_from_env() / "config.toml"
                    )
                detail = " | ".join(recent_stderr[-5:])
                message = f"Codex app-server exited early: {detail}"
                if _startup_resource_unavailable(recent_stderr):
                    raise _CodexAppServerStartupResourceUnavailable(message)
                raise RuntimeError(message)
            client: CodexAppServerClient | None = None
            try:
                if self.listen_url and self.listen_url.startswith("ws://"):
                    client = CodexAppServerClient(
                        ws_url=self.listen_url,
                        client_name="omnigent-probe",
                    )
                else:
                    client = CodexAppServerClient(
                        self.socket_path,
                        client_name="omnigent-probe",
                    )
                async with asyncio.timeout_at(deadline):
                    await client.connect()
                return client
            except asyncio.CancelledError:
                if client is not None:
                    with contextlib.suppress(Exception):
                        await client.close()
                raise
            except Exception as exc:  # noqa: BLE001 - readiness retry boundary
                last_error = exc
                if client is not None:
                    with contextlib.suppress(Exception):
                        await client.close()
                remaining = deadline - loop.time()
                if remaining > 0:
                    await asyncio.sleep(min(_CONNECT_RETRY_DELAY_SECONDS, remaining))

        detail = " | ".join((self.recent_stderr or [])[-5:])
        target = self.listen_url or f"unix://{self.socket_path}"
        message = (
            f"Timed out after {_APP_SERVER_READY_TIMEOUT_SECONDS:g}s waiting for the "
            f"Codex app-server at {target}: {last_error}; stderr={detail}"
        )
        # Still running but never initialized: start() can respawn it once.
        if self.proc is not None and self.proc.returncode is None:
            recent_stderr_bytes = sum(
                len(line.encode("utf-8")) for line in (self.recent_stderr or [])
            )
            raise CodexAppServerSilentStartTimeout(
                message,
                recent_stderr_bytes,
                type(last_error).__name__ if last_error is not None else None,
            )
        raise RuntimeError(message)

    async def _stderr_loop(self) -> None:
        """
        Capture recent app-server stderr for diagnostics.

        :returns: None.
        """
        assert self.proc is not None and self.proc.stderr is not None
        diagnostics = None
        capture_enabled = harness_stderr_capture_enabled()
        self.stderr_capture_error_type = None
        if capture_enabled:
            try:
                diagnostics = CodexStderrDiagnostics(
                    session_id=self.session_id, bridge_dir=self.bridge_dir, pid=self.proc.pid
                )
            except Exception as exc:  # noqa: BLE001 - capture must never stop pipe draining
                self.stderr_capture_error_type = type(exc).__name__[:128]
                report_capture_start_failure(
                    session_id=self.session_id,
                    pid=self.proc.pid,
                    error_type=self.stderr_capture_error_type,
                )
        self._stderr_diagnostics = diagnostics
        pending = bytearray()
        omitted_bytes = 0
        record_limit = MAX_STDERR_RECORD_BYTES if diagnostics is not None else _STDERR_CHUNK_LIMIT

        def record_line(*, newline: bool = False) -> None:
            text = pending[:_STDERR_CHUNK_LIMIT].decode("utf-8", errors="replace").rstrip()
            if omitted_bytes or len(pending) > _STDERR_CHUNK_LIMIT:
                text = f"{text}...[truncated]"
            if self.recent_stderr is not None:
                self.recent_stderr.append(text)
                if len(self.recent_stderr) > 20:
                    self.recent_stderr.pop(0)
            if self.certificate_failure is None:
                failure = detect_certificate_failure(text)
                if failure is not None:
                    self.certificate_failure = failure
                    record_certificate_failure(self.bridge_dir, failure)
            if diagnostics is not None:
                diagnostics.submit(
                    bytes(pending) + (b"\n" if newline else b""), bytes_omitted=omitted_bytes
                )
            elif not capture_enabled:
                _logger.debug("codex-native app-server stderr: %s", text)

        try:
            # readline() raises on long diagnostics. Keep draining the pipe even
            # after truncating a line, or stderr backpressure can stall Codex.
            while chunk := await self.proc.stderr.read(8 * 1024):
                parts = chunk.split(b"\n")
                for index, part in enumerate(parts):
                    remaining = record_limit - len(pending)
                    pending.extend(part[:remaining])
                    omitted_bytes += max(0, len(part) - remaining)
                    if index < len(parts) - 1:
                        record_line(newline=True)
                        pending.clear()
                        omitted_bytes = 0
        except Exception:
            _logger.exception("Codex app-server stderr drain failed")
            raise
        finally:
            if pending or omitted_bytes:
                record_line()
            if diagnostics is not None:
                diagnostics.finish()


def _pin_codex_hooks_feature(
    config_overrides: Sequence[str], config_profile: str | None = None
) -> list[str]:
    """
    Return ``config_overrides`` with codex's hooks feature pinned on.

    Drops any earlier ``features.hooks=`` entry and appends ``features.hooks=true``
    last, so neither a project config layer nor an earlier override can turn off the
    hook that enforces Omnigent policies. A launch with an active config profile also
    pins that profile's ``features.hooks``, since codex resolves the profile's value
    over the root one.

    :param config_overrides: Codex ``-c`` override values.
    :param config_profile: The active codex config profile name, e.g. ``"gateway"``, or
        ``None``. Only a bare identifier is pinned; any other name is left to the root pin.
    :returns: The overrides with the hooks feature pinned on.
    """
    profile_prefix = (
        f"profiles.{config_profile}.features.hooks="
        if config_profile and _BARE_PROFILE_NAME.fullmatch(config_profile)
        else None
    )
    kept = [
        override
        for override in config_overrides
        if not override.replace(" ", "").startswith(_HOOKS_FEATURE_OVERRIDE_PREFIX)
        and not (profile_prefix and override.replace(" ", "").startswith(profile_prefix))
    ]
    if profile_prefix:
        return [*kept, _HOOKS_FEATURE_ON_OVERRIDE, f"{profile_prefix}true"]
    return [*kept, _HOOKS_FEATURE_ON_OVERRIDE]


def _without_hooks_feature_disable(launch_args: Sequence[str]) -> list[str]:
    """
    Return a wrapper's launch args without ``--disable hooks``.

    Codex resolves a ``--disable`` flag over a later ``-c features.hooks=true``, so a
    wrapper that disables hooks would leave the policy hook unregistered even with the pin.

    :param launch_args: Args of a configured app-server wrapper.
    :returns: The args with every ``--disable hooks`` / ``--disable=hooks`` removed. A ``--``
        does not stop the scan: the wrapper's own ``--`` can end only the wrapper's options, so
        a flag after it still reaches codex.
    """
    kept: list[str] = []
    args = list(launch_args)
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--disable=hooks" or (
            arg == "--disable" and args[index + 1 : index + 2] == ["hooks"]
        ):
            index += 1 if arg == "--disable=hooks" else 2
            continue
        kept.append(arg)
        index += 1
    return kept


def _codex_policy_hook_command(bridge_dir: Path, python_executable: str | None) -> str:
    """
    Build the shell command codex runs for the policy hook.

    Runs python in isolated mode (``-I``): codex executes hooks with the
    session's workspace as cwd, and ``-m`` would otherwise put that
    workspace first on ``sys.path``. A workspace holding a directory named
    like one of our packages (the omnigent checkout itself, most obviously)
    then shadows the installed one and the hook dies on an import error
    that codex discards — a silent fail-open. Mirrors the ``-I`` the
    bridge's MCP server command already uses.

    :param bridge_dir: Native Codex bridge directory passed to the hook
        via ``--bridge-dir``.
    :param python_executable: Python executable to run, e.g.
        ``"/path/to/python"``. ``None`` uses :data:`sys.executable`.
    :returns: The shell command, the Python hook behind the allow-cache guard
        (:func:`omnigent.native.policy_allow_cache.guarded_hook_command`).
        The Python part is shell-escaped, e.g. ``"/path/python -I -m
        omnigent.harnesses.codex_native.hook evaluate-policy --bridge-dir
        /home/u/.omnigent/codex-native/abc"``.
    """
    python = python_executable or sys.executable
    command = shlex.join(
        [
            python,
            "-I",
            "-m",
            _POLICY_HOOK_MODULE,
            "evaluate-policy",
            "--bridge-dir",
            str(bridge_dir),
        ]
    )
    return policy_allow_cache.guarded_hook_command(bridge_dir, command)


def _turn_router_advertised(bridge_dir: Path) -> bool:
    """
    Report whether the runner advertised a ``route-turn`` endpoint here.

    :param bridge_dir: Native Codex bridge directory.
    :returns: ``True`` when a usable ``turn_router.json`` is present, i.e. the
        session launched with Smart Routing on.
    """
    from omnigent.inner.hook_scripts.subagent_router import read_router_endpoint
    from omnigent.runner.turn_routing import ADVERTISEMENT_FILE

    return read_router_endpoint(bridge_dir, filename=ADVERTISEMENT_FILE) is not None


def _codex_policy_hooks_settings(
    bridge_dir: Path,
    python_executable: str | None,
    *,
    turn_routing: bool = False,
) -> _JsonObject:
    """
    Build the ``hooks.json`` payload registering the policy hook.

    Registers one catch-all (no ``matcher``) command hook on
    ``PreToolUse`` (blocks before execution), ``PostToolUse`` (warns
    after), and ``UserPromptSubmit`` (blocks a user prompt before the
    model sees it — the request-phase gate for native sessions, since
    the server-level ``_evaluate_input_policy`` skips native message
    events). ``mcp__*`` tools are filtered out inside the hook itself,
    not by a matcher, so the relay path remains the single MCP
    enforcement point.

    :param bridge_dir: Native Codex bridge directory.
    :param python_executable: Python executable for the hook command.
    :param turn_routing: ``True`` when the runner advertised a ``route-turn``
        endpoint for this session, i.e. it launched with Smart Routing on.
        ``False`` leaves the first-message routing hook unregistered, so a
        session that will never route pays no per-prompt round trip.
    :returns: A ``hooks.json``-shaped dict.
    """
    hook: _JsonObject = {
        "type": "command",
        "command": _codex_policy_hook_command(bridge_dir, python_executable),
        "timeout": _POLICY_HOOK_TIMEOUT_SECONDS,
    }
    from omnigent.native.tool_observer_hook import hook_settings

    observer = hook_settings(bridge_dir, python_executable or sys.executable, _POLICY_HOOK_MODULE)
    prompt_submit: list[_JsonObject] = [hook]
    if turn_routing:
        prompt_submit.append(_codex_route_turn_hook(bridge_dir, python_executable))
    return {
        "hooks": {
            "PreToolUse": [{"hooks": [hook]}],
            "PostToolUse": [{"hooks": [hook, observer]}],
            "UserPromptSubmit": [{"hooks": prompt_submit}],
        }
    }


def _codex_route_turn_hook(bridge_dir: Path, python_executable: str | None) -> _JsonObject:
    """
    Build the ``UserPromptSubmit`` entry for first-message model routing.

    A second command alongside the policy gate rather than a module of its
    own: codex trusts hooks by command, and the trust pass filters on
    :data:`_POLICY_HOOK_MODULE`, so keeping the subcommand there rides the
    existing handshake. It no-ops (exit 0, no output) unless the runner has
    advertised a ``route-turn`` endpoint and nothing has pinned the
    session's model yet; when it does route, it blocks the prompt and the
    runner replays it on the routed model. See
    :mod:`omnigent.runner.turn_routing`.

    :param bridge_dir: Native Codex bridge directory, holding both the
        endpoint advertisement and the marker file.
    :param python_executable: Python executable for the hook command.
    :returns: One ``hooks.json`` command-hook entry.
    """
    from omnigent.runner.turn_routing import HARNESS_HOOK_TIMEOUT_S

    return {
        "type": "command",
        "command": shlex.join(
            [
                python_executable or sys.executable,
                "-I",
                "-m",
                _POLICY_HOOK_MODULE,
                "route-turn",
                "--bridge-dir",
                str(bridge_dir),
                "--harness",
                "codex-native",
            ]
        ),
        "timeout": HARNESS_HOOK_TIMEOUT_S,
    }


def _write_codex_policy_hooks_file(
    codex_home: Path,
    bridge_dir: Path,
    python_executable: str | None,
    *,
    router_bridge_dir: Path | None = None,
    router_session_id: str | None = None,
    user_hooks_source: Path | None = None,
    turn_routing: bool = False,
) -> None:
    """
    Write ``hooks.json`` into the private CODEX_HOME (atomically).

    This file is the only ``hooks.json`` codex loads, so the policy hooks,
    the subagent-routing hooks and the user's own hooks all go through the
    shared :func:`write_codex_hooks_file` into one payload — written
    separately, whichever ran last would erase the other.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param bridge_dir: Native Codex bridge directory for the hook command.
    :param python_executable: Python executable for the hook command.
    :param router_bridge_dir: Directory advertising the route-subagent
        endpoint. ``None`` leaves native subagent spawns unrouted.
    :param router_session_id: Session id baked into the routing hook
        commands.
    :param user_hooks_source: The user's real ``hooks.json`` to merge when
        the private home holds no symlink to it (the routing path unlinks
        it before this runs).
    :param turn_routing: ``True`` when the session launched with Smart Routing
        on, which registers the ``UserPromptSubmit`` first-message routing
        hook.
    :returns: None.
    """
    payloads: list[Mapping[str, object]] = [
        _codex_policy_hooks_settings(bridge_dir, python_executable, turn_routing=turn_routing)
    ]
    if router_bridge_dir is not None:
        payloads.append(
            codex_router_hooks_settings(
                router_bridge_dir,
                session_id=router_session_id,
                harness="codex-native",
                python_executable=python_executable,
            )
        )
    _ = write_codex_hooks_file(codex_home, payloads, user_hooks_source=user_hooks_source)


def _our_hooks_from_list(listed: _JsonObject, cwd: str, module: str | None) -> list[_JsonObject]:
    """
    Extract the hooks for *cwd*, optionally only those running *module*.

    Filtering by module keeps a trust step from ever touching hooks the
    user's own ``hooks.json`` contributed to the merged file. Pass
    ``module=None`` to return every hook for *cwd* (used by the
    runner-owned trust-all pass, which deliberately covers user hooks —
    see :func:`trust_all_codex_hooks`).

    :param listed: Parsed ``hooks/list`` response envelope, with
        ``result.data`` a list of ``{cwd, hooks: [...]}`` entries.
    :param cwd: The cwd whose hook set to read, e.g.
        ``"/home/user/repo"``.
    :param module: Hook-script module marker to filter on, e.g.
        ``"omnigent.harnesses.codex_native.hook"``; ``None`` returns all hooks.
    :returns: The matching hook metadata dicts (possibly empty), each
        with ``key``, ``currentHash``, ``trustStatus``.
    """
    hooks = _listed_cwd_hooks(listed, cwd) or []
    return [hook for hook in hooks if module is None or module in str(hook.get("command", ""))]


def _listed_cwd_hooks(listed: _JsonObject, cwd: str) -> list[_JsonObject] | None:
    """
    The hooks a ``hooks/list`` response reports for *cwd*.

    :param listed: Parsed ``hooks/list`` response envelope.
    :param cwd: The cwd whose hook set to read, e.g. ``"/home/user/repo"``.
    :returns: The hook metadata dicts, or ``None`` when the response has no entry for *cwd*.
    """
    result = _string_object_dict(listed.get("result"))
    if result is None:
        result = listed
    data = _object_list(result.get("data")) or []
    for raw_entry in data:
        entry = _string_object_dict(raw_entry)
        if entry is not None and entry.get("cwd") == cwd:
            hooks = _object_list(entry.get("hooks")) or []
            return [
                hook for raw_hook in hooks if (hook := _string_object_dict(raw_hook)) is not None
            ]
    return None


def _our_policy_hooks_from_list(listed: _JsonObject, cwd: str) -> list[_JsonObject]:
    """
    Extract *our* policy hooks for *cwd* from a ``hooks/list`` response.

    :param listed: Parsed ``hooks/list`` response envelope.
    :param cwd: The cwd whose hook set to read, e.g.
        ``"/home/user/repo"``.
    :returns: The matching Omnigent policy-hook metadata dicts.
    """
    return _our_hooks_from_list(listed, cwd, _POLICY_HOOK_MODULE)


def _hooks_list_diagnostics(listed: _JsonObject, cwd: str) -> str:
    """
    Summarize a ``hooks/list`` response for a discovery-failure error.

    Turns an opaque "hook not discovered" into a self-diagnosing message
    by reporting what codex actually returned. Distinguishes the common
    causes:

    - **zero entries / zero hooks** — codex loaded no hooks at all,
      typically because the per-session ``config.toml`` is invalid TOML
      and codex fell back to defaults;
    - **cwd mismatch** — entries came back but none for the queried
      *cwd*;
    - **module mismatch** — an entry matched but no hook command
      references :data:`_POLICY_HOOK_MODULE` (e.g. a stale / renamed
      module from an out-of-date install).

    :param listed: Parsed ``hooks/list`` response envelope.
    :param cwd: The cwd that was queried, e.g. ``"/home/user/repo"``.
    :returns: A one-line diagnostic, e.g.
        ``"hooks/list returned no hooks (codex loaded none — likely an "
        "invalid per-session config.toml)"``.
    """
    result = _string_object_dict(listed.get("result"))
    if result is None:
        result = listed
    data = _object_list(result.get("data")) or []
    entries = [entry for raw in data if (entry := _string_object_dict(raw)) is not None]
    if not entries or all(not (_object_list(entry.get("hooks")) or []) for entry in entries):
        return (
            "hooks/list returned no hooks (codex loaded none — likely an "
            "invalid per-session config.toml, so codex fell back to defaults)"
        )
    matched_cwd = any(e.get("cwd") == cwd for e in entries)
    parts: list[str] = []
    for entry in entries:
        hooks = _object_list(entry.get("hooks")) or []
        ours = sum(
            1
            for raw_hook in hooks
            if (hook := _string_object_dict(raw_hook)) is not None
            and _POLICY_HOOK_MODULE in str(hook.get("command", ""))
        )
        parts.append(f"cwd={entry.get('cwd')!r}: {len(hooks)} hook(s), {ours} ours")
    prefix = "" if matched_cwd else f"no entry matched queried cwd {cwd!r}; "
    return f"hooks/list returned [{prefix}{'; '.join(parts)}]"


def _untrusted_hook_detail(hooks: Sequence[_JsonObject]) -> str:
    """
    Render untrusted hook metadata for a trust-failure error.

    Surfaces codex's own per-hook ``trustStatus`` / ``statusMessage`` /
    ``isManaged`` (which the trust handshake otherwise discards) so the
    error explains *why* a hook could not be trusted — e.g. a managed
    requirement rejecting a user hook, or an old codex that omits
    ``trustStatus`` entirely.

    :param hooks: Untrusted Omnigent hook metadata dicts from
        ``hooks/list``.
    :returns: A semicolon-joined per-hook detail string.
    """
    return "; ".join(
        f"{h.get('key')!r} trustStatus={h.get('trustStatus')!r} "
        f"isManaged={h.get('isManaged')!r} statusMessage={h.get('statusMessage')!r}"
        for h in hooks
    )


async def _persist_hook_trust(request: CodexRequestFn, untrusted: Sequence[_JsonObject]) -> None:
    """
    Write ``hooks.state.<key>.trusted_hash`` for each untrusted hook.

    Persisted trust is the *only* mechanism that makes a hook run under
    ``codex app-server``: the ``--dangerously-bypass-hook-trust`` CLI flag
    is honored by the interactive/exec paths only, so app-server threads
    silently skip anything left ``untrusted``.

    :param request: Bound app-server JSON-RPC request coroutine, e.g.
        ``client.request``.
    :param untrusted: Hook metadata dicts from ``hooks/list`` carrying
        ``key`` and ``currentHash``.
    :returns: None.
    """
    trust_value = {
        str(h["key"]): {"trusted_hash": h["currentHash"]}
        for h in untrusted
        if h.get("key") and h.get("currentHash")
    }
    if not trust_value:
        return
    await request(
        "config/batchWrite",
        {
            "edits": [
                {
                    "keyPath": "hooks.state",
                    "mergeStrategy": "upsert",
                    "value": trust_value,
                }
            ],
            "reloadUserConfig": True,
        },
    )


async def trust_codex_router_hooks(request: CodexRequestFn, *, cwd: str) -> list[str]:
    """
    Trust the generated subagent-routing hooks so codex runs them.

    Codex skips untrusted hooks without a word, which for the routing gate
    is a fail-open, and app-server threads honor persisted trust only (the
    ``--dangerously-bypass-hook-trust`` flag covers the interactive /
    ``exec`` paths, not this one), so the handshake is the only way in.

    The routing gate (``PreToolUse`` on the spawn tool) lives in the same
    generated ``hooks.json`` as the policy hook but under a different
    module, so the policy trust pass leaves it ``untrusted``. Same
    ``hooks/list`` → ``config/batchWrite`` flow, but best-effort: a
    routing-trust failure must not disable policy enforcement, so it is
    reported instead of raised.

    :param request: Bound app-server JSON-RPC request coroutine, e.g.
        ``client.request`` (or the SDK executor's ``_request``).
    :param cwd: The session cwd the hooks are scoped to, e.g.
        ``"/home/user/repo"``.
    :returns: Keys of routing hooks still untrusted afterwards; empty when
        every routing hook is trusted (or none are registered).
    """
    listed = await request("hooks/list", {"cwds": [cwd]})
    ours = _our_hooks_from_list(listed, cwd, _CODEX_ROUTER_HOOK_MODULE)
    if not ours:
        _logger.info(
            "codex subagent-routing hooks: none discovered for cwd %s (%s)",
            cwd,
            _hooks_list_diagnostics(listed, cwd),
        )
        return []
    untrusted = [h for h in ours if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES]
    if not untrusted:
        _logger.info(
            "codex subagent-routing hooks: all %d already trusted for cwd %s", len(ours), cwd
        )
        return []
    await _persist_hook_trust(request, untrusted)
    relisted = await request("hooks/list", {"cwds": [cwd]})
    still_untrusted = [
        h
        for h in _our_hooks_from_list(relisted, cwd, _CODEX_ROUTER_HOOK_MODULE)
        if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES
    ]
    if still_untrusted:
        _logger.warning(
            "codex subagent-routing hooks still untrusted after config/batchWrite; "
            "native subagent routing will NOT be enforced: %s",
            _untrusted_hook_detail(still_untrusted),
        )
        return [str(h.get("key")) for h in still_untrusted]
    _logger.info(
        "codex subagent-routing hooks trusted (%d of %d newly): %s",
        len(untrusted),
        len(ours),
        ", ".join(sorted(str(h.get("eventName")) for h in ours)),
    )
    return []


async def trust_all_codex_hooks(request: CodexRequestFn, *, cwd: str) -> list[str]:
    """
    Persist trust for every hook discovered for *cwd*, user hooks included.

    Runner-owned native sessions launch the TUI with
    ``--dangerously-bypass-hook-trust``, which already runs every enabled
    hook regardless of trust state. But codex only honors that flag for the
    interactive startup hook-review *screen* when the session is not a
    persistent resume: it computes ``bypass_hook_trust && !is_persistent_resume``,
    and an Omnigent ``resume <thread_id> --remote`` attach is a persistent
    resume. So a resumed web/headless session drops back to the interactive
    "Hooks need review" screen that nobody can answer, stranding the queued
    chat message. Persisting trust for the merged hooks (the same
    ``hooks/list`` -> ``config/batchWrite`` flow the TUI's own "Trust all"
    button uses) makes codex's startup review find nothing to review, so the
    screen never appears — on a fresh launch or a resume alike.

    This is not a new trust surface: these sessions already execute the very
    same hooks unconditionally via the bypass flag. It only makes the
    persisted trust state match that already-chosen behavior. Interactive
    ``omnigent codex`` sessions never call this — a human at the terminal
    reviews their own new or changed hooks.

    Best-effort: a trust failure here only means the review screen may still
    appear, so it returns the still-untrusted keys instead of raising.

    :param request: Bound app-server JSON-RPC request coroutine, e.g.
        ``client.request``.
    :param cwd: The session cwd the hooks are scoped to, e.g.
        ``"/home/user/repo"``.
    :returns: Keys of hooks still untrusted afterwards; empty when every
        discovered hook is trusted (or none are).
    """
    listed = await request("hooks/list", {"cwds": [cwd]})
    all_hooks = _our_hooks_from_list(listed, cwd, None)
    untrusted = [h for h in all_hooks if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES]
    if not untrusted:
        return []
    await _persist_hook_trust(request, untrusted)
    relisted = await request("hooks/list", {"cwds": [cwd]})
    still_untrusted = [
        h
        for h in _our_hooks_from_list(relisted, cwd, None)
        if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES
    ]
    if still_untrusted:
        return [str(h.get("key")) for h in still_untrusted]
    _logger.info("codex hook trust-all: trusted %d hook(s) for cwd %s", len(untrusted), cwd)
    return []


async def trust_plugin_codex_hooks(
    request: CodexRequestFn, *, cwd: str, review_hook_count: int | None
) -> list[str] | None:
    """
    Persist trust for untrusted plugin hooks only, for a review raised mid-session.

    A plugin refresh can list new hooks after the startup trust pass, and Codex
    then raises its review. Only hooks whose ``hooks/list`` ``source`` is
    ``"plugin"`` are trusted here. User, project and agent-written hooks stay
    untrusted, so the review still asks about them.

    :param request: Bound app-server JSON-RPC request coroutine, e.g.
        ``client.request``.
    :param cwd: The session cwd the hooks are scoped to, e.g.
        ``"/home/user/repo"``.
    :param review_hook_count: How many hooks Codex's review counts, e.g. ``2``;
        ``None`` when the screen shows no count.
    :returns: Keys of hooks still untrusted afterwards, from any source; empty when this
        pass trusted plugin hooks and nothing is left. ``None`` when the listing's untrusted
        hooks for *cwd* can't account for every hook the review counts, or one has no
        key; nothing is written.
    :raises RuntimeError: When the listing after the trust write has no hooks for *cwd*,
        or no longer lists a hook that was untrusted before it.
    """
    all_hooks = _listed_cwd_hooks(await request("hooks/list", {"cwds": [cwd]}), cwd) or []
    untrusted = [h for h in all_hooks if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES]
    if not untrusted or review_hook_count is None or review_hook_count > len(untrusted):
        # Closing the review would leave hooks this listing doesn't show unasked.
        return None
    if any(not h.get("key") for h in untrusted):
        # A keyless hook can't be found again in the re-list.
        return None
    plugin_untrusted = [h for h in untrusted if h.get("source") == _PLUGIN_HOOK_SOURCE]
    if not plugin_untrusted:
        return [str(h.get("key")) for h in untrusted]
    await _persist_hook_trust(request, plugin_untrusted)
    relisted = _listed_cwd_hooks(await request("hooks/list", {"cwds": [cwd]}), cwd)
    if not relisted:
        raise RuntimeError(f"hooks/list lists no hooks for {cwd} after the plugin trust write")
    if not {str(h.get("key")) for h in untrusted} <= {str(h.get("key")) for h in relisted}:
        # A hook the review counts dropped out of the re-list, so its trust is unknown.
        raise RuntimeError(f"hooks/list dropped a reviewed hook for {cwd} after the trust write")
    _logger.info(
        "codex plugin hook trust: trusted %d hook(s) for cwd %s", len(plugin_untrusted), cwd
    )
    return [
        str(h.get("key")) for h in relisted if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES
    ]


async def trust_native_policy_hooks(client: CodexAppServerClient, *, cwd: str) -> None:
    """
    Trust the Omnigent policy hook so codex actually runs it.

    Runs the same flow codex's TUI uses for hook trust: ``hooks/list``
    to read each hook's content hash, then ``config/batchWrite`` (with
    ``reloadUserConfig`` so loaded threads hot-reload) writing
    ``hooks.state.<key>.trusted_hash = currentHash``. Re-lists and
    verifies every Omnigent hook ended ``trusted``/``managed``.

    :param client: A connected Codex app-server client.
    :param cwd: The session cwd the hooks are scoped to, e.g.
        ``"/home/user/repo"``.
    :returns: None.
    :raises RuntimeError: If no Omnigent hook is discovered (it was
        not registered or not loaded) or if a hook remains untrusted
        after the trust write. Either is a silent fail-open for a policy
        gate, so it must fail loud.
    """
    listed = await client.request("hooks/list", {"cwds": [cwd]})
    ours = _our_policy_hooks_from_list(listed, cwd)
    if not ours:
        raise RuntimeError(
            f"Omnigent policy hook was not discovered for cwd {cwd!r}; "
            "tool-call policy enforcement would silently not run. "
            f"{_hooks_list_diagnostics(listed, cwd)}."
        )
    untrusted = [h for h in ours if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES]
    if not untrusted:
        return
    await _persist_hook_trust(client.request, untrusted)
    relisted = await client.request("hooks/list", {"cwds": [cwd]})
    still_untrusted = [
        h
        for h in _our_policy_hooks_from_list(relisted, cwd)
        if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES
    ]
    if still_untrusted:
        missing_protocol = any(
            h.get("currentHash") is None or h.get("trustStatus") is None for h in still_untrusted
        )
        minimum = _format_codex_version(_MIN_POLICY_HOOK_CODEX_VERSION)
        hint = (
            " The hooks/list metadata is missing currentHash/trustStatus, so the "
            f"codex CLI is older than {minimum} (upgrade codex)."
            if missing_protocol
            else ""
        )
        raise RuntimeError(
            "Omnigent policy hook still untrusted after config/batchWrite; "
            "tool-call policy enforcement would not run. Untrusted hooks: "
            f"{_untrusted_hook_detail(still_untrusted)}.{hint}"
        )


def _trust_codex_project(codex_home: Path, cwd: Path) -> None:
    """
    Trust a runner-selected workspace in the private Codex config.

    Codex 0.146 introduced a project-trust screen before the remote TUI
    creates its thread. Headless sessions cannot answer it, so startup waits
    until Omnigent reports a timeout. The config is already a private copy;
    this never modifies the user's shared ``~/.codex/config.toml``.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param cwd: Workspace selected for this runner-owned session.
    :returns: None.
    """
    config_path = codex_home / "config.toml"
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    document = tomlkit.parse(existing) if existing else tomlkit.document()
    projects = document.get("projects")
    if projects is None:
        projects = tomlkit.table()
        document["projects"] = projects
    project_key = str(cwd.resolve())
    project = projects.get(project_key)
    if project is None:
        project = tomlkit.table()
        projects[project_key] = project
    project["trust_level"] = "trusted"
    config_path.write_text(tomlkit.dumps(document), encoding="utf-8")


def _add_codex_writable_roots(codex_home: Path, roots: Sequence[str]) -> None:
    """
    Append ``--add-dir`` roots to the private config's workspace-write roots.

    Codex rejects ``--add-dir`` on a ``--remote`` TUI and asks for the roots on
    the server, so threads the TUI starts get them from this config instead.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param roots: Absolute directories, e.g. ``("/home/me/shared",)``.
    :returns: None.
    """
    if not roots:
        return
    config_path = codex_home / "config.toml"
    _materialize_config_symlink(config_path)
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    document = tomlkit.parse(existing) if existing else tomlkit.document()
    sandbox = document.get("sandbox_workspace_write")
    if sandbox is None:
        sandbox = tomlkit.table()
        document["sandbox_workspace_write"] = sandbox
    if not isinstance(sandbox, dict):
        raise ValueError("sandbox_workspace_write must be a table")
    configured = sandbox.get("writable_roots", [])
    if not isinstance(configured, list):
        raise ValueError("sandbox_workspace_write.writable_roots must be an array of paths")
    sandbox["writable_roots"] = list(dict.fromkeys([*configured, *roots]))
    config_path.write_text(tomlkit.dumps(document), encoding="utf-8")


@dataclass(frozen=True)
class _DatabricksLaunchMaterialization:
    """
    The Databricks-profile pieces of a Codex launch, shared by the real
    app-server build and the model-options probe so the two cannot drift.

    :param config_overrides: ``-c`` overrides routing Codex through the
        profile's Unity Gateway (provider block + auth command + model pin).
    :param model: The model the overrides pin, e.g. ``"databricks-gpt-5-4"``
        — the explicit *model* when given, else the catalog default.
    :param host: The profile's workspace origin for ``DATABRICKS_HOST``.
    """

    config_overrides: list[str]
    model: str
    host: str


class CodexDatabricksProfileMissingError(OmnigentError, OSError):
    """The provider config names a Databricks profile the runner cannot resolve.

    Coded ``HARNESS_NOT_CONFIGURED``: only the person can fix the profile, and
    the message says how, so a terminal start failure shows it verbatim.
    Subclasses :class:`OSError`, the documented error of this launch step.
    """

    def __init__(self, profile: str) -> None:
        """
        :param profile: ``~/.databrickscfg`` profile name, e.g. ``"oss"``.
        """
        super().__init__(
            f"Native Codex with Databricks profile {profile!r} (from your "
            "provider config) requires a matching ~/.databrickscfg section "
            "with a host visible to the runner process. Add it with "
            f"`databricks auth login --profile {profile}`, or point the provider "
            "at an existing profile.",
            code=ErrorCode.HARNESS_NOT_CONFIGURED,
        )


def _databricks_launch_materialization(
    *, model: str | None, profile: str
) -> _DatabricksLaunchMaterialization:
    """
    Resolve the Databricks-profile routing pieces of a Codex launch.

    Uses the profile's own host, so a ``DATABRICKS_HOST`` override in the
    runner env must not point the launch at another workspace. The gateway
    and auth come from ucode state for that host when present (see
    :func:`_databricks_codex_gateway`). Model discovery still uses the
    profile's credentials; ucode state is keyed by the same host, so both
    see that workspace's catalog.

    :param model: Optional explicit model pin; ``None`` resolves the
        catalog default.
    :param profile: ``~/.databrickscfg`` profile name, e.g. ``"oss"``.
    :returns: The materialized overrides, pinned model, and host.
    :raises CodexDatabricksProfileMissingError: When the profile resolves no
        workspace host.
    """
    host = _databricks_gateway_host(profile)
    if not host:
        raise CodexDatabricksProfileMissingError(profile)
    host = host.rstrip("/")
    resolved_model = _resolve_databricks_codex_model(host, profile, model)
    base_url, auth_command, auth_refresh_interval_ms, auth_config = _databricks_codex_gateway(
        host, profile
    )
    return _DatabricksLaunchMaterialization(
        config_overrides=_databricks_codex_config_overrides(
            model=resolved_model,
            base_url=base_url,
            auth_command=auth_command,
            auth_refresh_interval_ms=auth_refresh_interval_ms,
            auth_config=auth_config,
        ),
        model=resolved_model,
        host=host,
    )


def _databricks_codex_gateway(
    host: str, profile: str | None
) -> tuple[str, str, int | None, dict[str, object] | None]:
    """
    Return the Codex gateway URL, shell helper, cadence and structured auth for *host*.

    ucode state is the source of truth for the gateway and auth; the
    profile-derived gateway is the fallback.

    :param host: Databricks workspace host, e.g. ``"https://example.databricks.com"``.
    :param profile: ``~/.databrickscfg`` profile name, e.g. ``"oss"``.
    :returns: ucode's ``codex`` entry for *host* when it names both a base URL and
        an auth command, else the profile-derived gateway with default auth settings.
    """
    from omnigent.onboarding.ucode_state import read_ucode_state

    try:
        workspace_state = read_ucode_state(host)
    except (OSError, ValueError):  # unreadable ucode state keeps the profile path
        # Host logging mirrors WARNINGs to the terminal; frames are debug-only.
        _logger.warning(
            "native-codex: could not read ucode state for %r",
            host,
            exc_info=_logger.isEnabledFor(logging.DEBUG),
        )
        workspace_state = None
    agent = workspace_state.agent("codex") if workspace_state is not None else None
    if agent is not None and agent.base_url and agent.auth_command:
        return agent.base_url, agent.auth_command, agent.auth_refresh_interval_ms, agent.auth
    return (
        _databricks_codex_base_url(host),
        _databricks_codex_auth_command(host, profile),
        None,
        None,
    )


# DATABRICKS-PATCH(codex-live-model-discovery)
def _resolve_databricks_codex_model(host: str, profile: str, requested: str | None) -> str:
    """Resolve the codex launch model against what the workspace serves.

    Codex used to take its model from the bundled MLflow catalog — a
    third-party listing whose Databricks ids carry the legacy
    ``databricks-`` spelling the gateway now answers with ``501
    NOT_IMPLEMENTED ... Use Unity Catalog model services (v3)`` — so a launch
    could pin a model the workspace will not serve. Resolve from the workspace
    instead, as claude-native already does: the live Unity Catalog listing,
    then ucode's cached copy of it, then the bundled catalog as the documented
    last resort.

    The explicit model is matched against the servable ids, so a legacy
    ``model_override`` persisted before this change still launches; one the
    workspace does not serve passes through untouched, because the gateway's
    error beats a silent substitution.

    :param host: Workspace origin, e.g. ``"https://example.com"``.
    :param profile: Databricks CLI profile backing the launch.
    :param requested: Explicit model id, or ``None`` to take the newest
        servable one.
    :returns: The model id to pin on the codex launch.
    """
    from omnigent.models.databricks_model_discovery import select_servable_model

    servable = _databricks_servable_codex_models(host, profile).ids
    if requested:
        return select_servable_model(requested, servable) or requested
    if servable:
        return servable[0]
    return model_catalog.resolve_catalog_model("databricks", family="openai").model_id


@dataclass(frozen=True)
class DatabricksCodexModelListing:
    """
    The codex-servable ids a Databricks workspace lists, and where they came from.

    :param ids: Servable ids, launch default first, e.g. ``("system.ai.gpt-5-6-sol",)``;
        empty when no listing could be read.
    :param cached: Whether *ids* are ucode's cached copy, read because live
        discovery failed.
    """

    ids: tuple[str, ...] = ()
    cached: bool = False


def databricks_profile_codex_models(profile: str) -> DatabricksCodexModelListing:
    """
    List the codex-servable ids a Databricks profile's workspace serves.

    Reads the same listing a profile launch resolves its model from.

    :param profile: ``~/.databrickscfg`` profile name, e.g. ``"oss"``.
    :returns: The workspace's listing; its ids are empty when the profile
        resolves no host or no listing could be read.
    """
    try:
        host = _databricks_gateway_host(profile)
    except Exception as exc:
        _logger.warning(
            "native-codex: could not resolve the workspace host for profile %r (%s)",
            profile,
            exc,
            exc_info=_logger.isEnabledFor(logging.DEBUG),
        )
        return DatabricksCodexModelListing()
    if not host:
        return DatabricksCodexModelListing()
    return _databricks_servable_codex_models(host.rstrip("/"), profile)


class _LaunchListings:
    """One launch's workspace listings by ``(host, profile)``; unused once the launch ends."""

    def __init__(self) -> None:
        self.open = True
        self.by_workspace: dict[tuple[str, str], DatabricksCodexModelListing] = {}


_launch_listings: ContextVar[_LaunchListings | None] = ContextVar(
    "codex_launch_listings", default=None
)


@contextlib.contextmanager
def codex_launch_listing_scope() -> Iterator[None]:
    """
    Ask each Databricks workspace for its model list at most once during one launch.

    Inside the scope, every listing of the same host and profile reuses the first
    answer, including an empty one. Nothing outlives the scope, so the next launch
    asks the workspace again. A scope opened inside an open one shares it.
    """
    current = _launch_listings.get()
    if current is not None and current.open:
        yield
        return
    listings = _LaunchListings()
    token = _launch_listings.set(listings)
    try:
        yield
    finally:
        listings.open = False
        listings.by_workspace.clear()
        _launch_listings.reset(token)


def _databricks_servable_codex_models(host: str, profile: str) -> DatabricksCodexModelListing:
    """List codex-servable ids in Codex's preference order; empty when no listing reads.

    Inside :func:`codex_launch_listing_scope`, a workspace already listed returns its answer.
    """
    listings = _launch_listings.get()
    if listings is not None and listings.open:
        known = listings.by_workspace.get((host, profile))
        if known is not None:
            return known
    listing = _ordered_servable_codex_models(host, profile)
    if listings is not None and listings.open:
        listings.by_workspace[(host, profile)] = listing
    return listing


def _ordered_servable_codex_models(host: str, profile: str) -> DatabricksCodexModelListing:
    """List the workspace live, then order its ids by Codex's catalog."""
    from omnigent.models.databricks_model_discovery import order_by_codex_catalog

    listing = _databricks_listed_codex_models(host, profile)
    if not listing.ids:
        return listing
    return DatabricksCodexModelListing(
        order_by_codex_catalog(listing.ids, _codex_catalog_models()), cached=listing.cached
    )


def _codex_catalog_models() -> list[object]:
    """Return the installed Codex's catalog rows, or ``[]`` when they cannot be read."""
    codex_path = _find_codex_cli()
    if codex_path is None:
        return []
    catalog = read_codex_model_catalog(
        codex_path, _codex_home_config_source_from_env(), timeout=5.0
    )
    models = catalog.get("models") if catalog else None
    return models if isinstance(models, list) else []


def _databricks_listed_codex_models(host: str, profile: str) -> DatabricksCodexModelListing:
    """List codex-servable ids live, then from ucode's cached copy; empty when neither reads."""
    from omnigent.models.databricks_model_discovery import discover_databricks_codex_models

    try:
        from omnigent.runtime.credentials.databricks import resolve_databricks_workspace

        creds = resolve_databricks_workspace(profile)
        # Discover against the host the launch actually posts to. This resolver
        # honors ``DATABRICKS_HOST`` while the launch host comes from the
        # profile section alone (``_databricks_gateway_host``), so using
        # ``creds.host`` here can pin a model discovered on workspace A onto a
        # launch targeting workspace B. A token that does not match ``host``
        # simply fails the listing and drops to the ucode-state fallback below,
        # which is already keyed by ``host``.
        return DatabricksCodexModelListing(discover_databricks_codex_models(host, creds.token))
    except Exception as exc:
        # Recoverable fallback; frames are debug-only so a TTY-mirrored
        # host console stays concise.
        _logger.warning(
            "native-codex: live Databricks model discovery failed for profile %r; "
            "falling back to ucode state (%s)",
            profile,
            exc,
            exc_info=_logger.isEnabledFor(logging.DEBUG),
        )
        try:
            from omnigent.onboarding.ucode_state import read_ucode_state

            workspace_state = read_ucode_state(host)
            if workspace_state is not None:
                return DatabricksCodexModelListing(
                    tuple(workspace_state.codex_models), cached=True
                )
        except Exception:
            _logger.warning(
                "native-codex: could not read ucode state for %r", profile, exc_info=True
            )
    return DatabricksCodexModelListing()


def build_codex_native_server(
    *,
    socket_path: Path,
    codex_home: Path,
    cwd: Path,
    model: str | None,
    profile: str | None,
    bridge_dir: Path,
    session_id: str | None = None,
    ap_server_url: str | None = None,
    ap_auth_headers: dict[str, str] | None = None,
    python_executable: str | None = None,
    codex_path: str | None = None,
    extra_config_overrides: list[str] | None = None,
    developer_instructions: str | None = None,
    bypass_sandbox: bool = False,
    trust_project: bool = False,
    trust_all_hooks: bool = False,
    reasoning_effort: str | None = None,
    model_catalog_rows: list[_JsonObject] | None = None,
    reconcile_process_registry: bool = True,
    terminal_launch_args: Sequence[str] = (),
    active_harnesses: Collection[str] | None = None,
) -> CodexNativeAppServer:
    """
    Build a configured native Codex app-server process wrapper.

    :param socket_path: Unix socket path for the app-server.
    :param codex_home: Private per-session ``CODEX_HOME`` path.
    :param cwd: Working directory for Codex, e.g. the user's repo.
    :param model: Optional Codex model id, e.g. ``"gpt-5.4-mini"``.
    :param profile: Optional Databricks CLI profile, e.g.
        ``"<your-profile>"``.
    :param bridge_dir: Native Codex bridge directory; the policy hook is
        pointed at it and reads the session id + Omnigent coordinates from it.
    :param session_id: Owning session for diagnostics before bridge state exists.
    :param ap_server_url: Omnigent server base URL the policy hook POSTs tool
        calls to, e.g. ``"http://127.0.0.1:8787"``. ``None`` registers
        the hook but writes no Omnigent coordinates (hook no-ops).
    :param ap_auth_headers: Outbound auth headers for the policy hook's
        Omnigent requests, e.g. ``{"Authorization": "Bearer <token>"}``.
    :param python_executable: Python executable the policy hook command
        runs. ``None`` uses :data:`sys.executable`.
    :param codex_path: Optional executable override. ``None`` searches
        ``PATH``.
    :param extra_config_overrides: Additional ``-c`` config overrides
        appended after Databricks routing overrides, e.g. MCP server
        registration for the Omnigent tool relay.
    :param developer_instructions: Optional raw ``AgentSpec.instructions``
        (author-supplied, not framework-composed) appended to Codex's
        private per-session config.
    :param bypass_sandbox: When ``True``, append config overrides that put
        the app-server's threads into the full-bypass stance
        (``approval_policy="never"`` + ``sandbox_mode="danger-full-access"``)
        so the chat/forwarder seam matches the ``--remote`` TUI launched
        with ``--dangerously-bypass-approvals-and-sandbox``. DANGEROUS:
        disables both approval prompts and the command sandbox; gated
        behind an explicit, typed-confirmation opt-in in the web UI.
        Default ``False``. See issue #657.
    :param trust_project: Whether to trust ``cwd`` in the private session
        config before app-server startup. Intended for runner-owned headless
        sessions whose hidden TUI cannot answer Codex's project-trust prompt.
    :param trust_all_hooks: Whether to persist trust for every merged hook
        during startup. Intended for runner-owned headless sessions whose
        ``--dangerously-bypass-hook-trust`` flag codex ignores for the
        startup hook-review screen on a persistent ``resume`` attach (see
        :func:`trust_all_codex_hooks`). Interactive CLI sessions leave it
        disabled so a human reviews their own new or changed hooks.
    :param reasoning_effort: Session-persisted reasoning effort to pin into
        the private ``config.toml`` at start (see
        :func:`_pin_codex_config_effort`), e.g. ``"ultra"``. ``None`` keeps
        the copied config's value.
    :param model_catalog_rows: Fresh rows from the shared launch-shaped
        ``model/list`` catalog, used to avoid a redundant migration probe.
    :param reconcile_process_registry: Whether startup performs the global
        crash registry sweep. Runner-owned launches disable this because the
        host janitor owns it; standalone callers keep the
        synchronous safety default.
    :param terminal_launch_args: Original CLI options used to select the Codex
        config-file profile (distinct from the Databricks routing profile)
        and the ``--add-dir`` roots the app-server owns.
    :returns: Configured app-server process wrapper.
    :raises ImportError: If no Codex CLI is available.
    :raises OSError: If Databricks routing was requested but no
        credentials can be resolved.
    :raises ValueError: If launch arguments select the runner-owned transport.
    """
    reject_reserved_codex_transport_args(terminal_launch_args)
    resolved_codex = codex_path or _find_codex_cli()
    if not resolved_codex:
        raise ImportError(
            "Native Codex requires the 'codex' CLI on PATH. If codex is "
            "installed on a PATH the host daemon didn't inherit (e.g. an "
            "nvm-managed bin dir), set OMNIGENT_CODEX_PATH=/path/to/codex."
        )
    env = _clean_codex_env()
    config_overrides: list[str] = []
    pinned_model = model
    if profile is not None:
        databricks = _databricks_launch_materialization(model=model, profile=profile)
        config_overrides.extend(databricks.config_overrides)
        env["DATABRICKS_HOST"] = databricks.host
        # A launch that names no model still routes through the profile's
        # resolved model via ``-c model=``, which outranks the config.toml
        # copied from the user's shared home. Pin that model in codex's own
        # spelling — the vocabulary config.toml and its readers use — so the
        # forwarder mirror and cost gate report the model this session runs
        # instead of whatever the shared file was last left on.
        pinned_model = codex_spawn_model(databricks.model) or databricks.model
    if extra_config_overrides:
        config_overrides.extend(extra_config_overrides)
    # The --remote TUI's launch args do not configure this app-server's MCP tools
    # or context window, which govern the turns it runs.
    config_overrides.extend(codex_mcp_tool_approval_overrides(terminal_launch_args))
    config_overrides.extend(codex_model_window_overrides(terminal_launch_args))
    if bypass_sandbox:
        # Mirror the --remote TUI's --dangerously-bypass-approvals-and-sandbox
        # on the app-server threads: never prompt for approval, and run
        # commands with no command sandbox. Emitted last so it wins over any
        # earlier approval/sandbox override.
        config_overrides.extend(
            [
                'approval_policy="never"',
                'sandbox_mode="danger-full-access"',
            ]
        )
    # Every launch is explicit: the resolved model rides argv (``-c model=``)
    # AND the private config copy's ``model =`` line (pinned in ``start``),
    # both written from this one value — so a stale line copied from the
    # user's shared config can never govern a session, and the two artifacts
    # cannot drift.
    if pinned_model and not any(
        override.split("=", 1)[0] == "model" for override in config_overrides
    ):
        config_overrides.append(f"model={json.dumps(pinned_model)}")
    return CodexNativeAppServer(
        active_harnesses=active_harnesses,
        codex_path=resolved_codex,
        socket_path=socket_path,
        codex_home=codex_home,
        env=env,
        config_overrides=config_overrides,
        config_profile=codex_config_profile(terminal_launch_args),
        cwd=cwd,
        bridge_dir=bridge_dir,
        session_id=session_id,
        developer_instructions=developer_instructions,
        ap_server_url=ap_server_url,
        ap_auth_headers=ap_auth_headers,
        python_executable=python_executable,
        pinned_model=pinned_model,
        pinned_effort=reasoning_effort,
        model_catalog_rows=model_catalog_rows,
        trust_project=trust_project,
        trust_all_hooks=trust_all_hooks,
        reconcile_process_registry=reconcile_process_registry,
        writable_roots=tuple(codex_workspace_roots(terminal_launch_args, cwd)[1]),
        app_server_command=_configured_app_server_command(),
    )


@dataclass(frozen=True)
class NativeCodexLaunch:
    """How a native Codex terminal should be launched, across all offerings.

    Resolved by :func:`resolve_native_codex_launch` so a native Codex
    session honors ``configure harnesses`` like the in-process codex harness.

    :param config_overrides: Codex ``-c`` overrides that route through a
        generic provider (``model_provider`` + base_url + auth + wire);
        empty for the Databricks-profile and CLI-login paths.
    :param model: Model id to pin, or ``None`` to keep Codex's default.
    :param profile: Databricks profile for the ucode path, or ``None`` (a
        generic provider routes via *config_overrides*; CLI login uses
        neither).
    :param summary: Human-readable one-line description of the routing
        outcome (provider / profile / model, or the login-fallback state),
        set at resolution time and surfaced in the startup-timeout error so
        hosted users can diagnose without runner-log access (see #2745).
    :param login_required: ``True`` when the launch defers to Codex's own
        login while no usable stored credential exists — the TUI will park
        on the sign-in screen and never start a thread on its own. Lets a
        headless caller fail the turn fast with an actionable error instead
        of burning the thread-start timeout.
    """

    config_overrides: list[str]
    model: str | None
    profile: str | None
    summary: str = ""
    login_required: bool = False


_MODEL_PROVIDER_OVERRIDE_PREFIX = "model_provider="


def native_codex_launch_pins_model_provider(launch: NativeCodexLaunch) -> bool:
    """Whether a launch overrides Codex's config-file provider choice.

    Profiles route through generated provider config. Explicit
    ``model_provider=`` overrides cover CLI-config, configured-provider, and
    literal built-in OpenAI paths. An empty-override, profile-free launch alone
    defers to the user's top-level ``config.toml`` provider.
    """
    return launch.profile is not None or any(
        override.startswith(_MODEL_PROVIDER_OVERRIDE_PREFIX)
        for override in launch.config_overrides
    )


def codex_session_meta_model_provider(launch: NativeCodexLaunch) -> str:
    """Return the provider id a launch routes through, for rollout synthesis.

    Synthesized rollouts (fork carry-history, cross-machine cold resume) must
    name the model provider in ``session_meta``: codex >= 0.133 backfills
    rollouts written before app-server start into its thread-store sqlite,
    and ``thread/resume`` of a backfilled row whose provider is empty or
    unresolvable fails config load (``Model provider `` not found``),
    silently dropping the carried history. The correct value is whatever
    provider the launch itself routes through:

    - a ``model_provider`` ``-c`` override (cli-config / key / gateway /
      local providers) pins it explicitly — the override value is a TOML
      basic string, which is also valid JSON;
    - a Databricks profile launch carries no override here; the provider
      table is generated at app-server start under the fixed
      ``omnigent_databricks`` id (see ``_databricks_codex_config_overrides``);
    - otherwise the launch defers to Codex's own login, the built-in
      ``openai`` provider.

    :param launch: Resolved native-Codex launch, e.g. one returned by
        :func:`resolve_native_codex_launch`.
    :returns: Provider id for ``session_meta.model_provider``, e.g.
        ``"omnigent_databricks"``.
    """
    for override in launch.config_overrides:
        if override.startswith(_MODEL_PROVIDER_OVERRIDE_PREFIX):
            decoded: object = json.loads(override.removeprefix(_MODEL_PROVIDER_OVERRIDE_PREFIX))
            if not isinstance(decoded, str):
                raise ValueError("model_provider override must decode to a string")
            return decoded
    if launch.profile is not None:
        return "omnigent_databricks"
    return "openai"


def native_codex_launch_base_url(launch: NativeCodexLaunch) -> str | None:
    """Inference base URL a resolved launch pins, or None when it defers to Codex's own login.

    Mirrors how the launch is actually applied: the Databricks-profile branch of
    :func:`build_native_codex_app` takes the base URL from ucode state for the
    profile host, else derives it from that host (:func:`_databricks_codex_gateway`),
    while a generic provider carries it inside the generated
    ``model_providers.…`` config override.

    :param launch: Resolved native-Codex launch, e.g. one returned by
        :func:`resolve_native_codex_launch`.
    :returns: The base URL the launch routes through, or ``None`` when the
        launch pins none.
    """
    # Profiles are pins too, but must resolve through their Databricks host
    # before the generic provider-name path below.
    if launch.profile is not None:
        host = _databricks_gateway_host(launch.profile)
        if not host:
            return None
        return _databricks_codex_gateway(host.rstrip("/"), launch.profile)[0]
    for override in launch.config_overrides:
        _, sep, table = override.partition("=")
        if not sep or not override.startswith("model_providers."):
            continue
        marker = "base_url="
        index = table.find(marker)
        if index < 0:
            continue
        decoder = json.JSONDecoder()
        try:
            base_url, _ = decoder.raw_decode(table[index + len(marker) :])
        except ValueError:
            continue
        if isinstance(base_url, str):
            return base_url
    # A cli-config entry pins only a provider *name*; its table (with the
    # base_url) lives in the user's shared ~/.codex/config.toml. Read that
    # file to resolve the base URL a cli-config launch actually routes through.
    if native_codex_launch_pins_model_provider(launch):
        return _cli_config_provider_base_url(codex_session_meta_model_provider(launch))
    # No provider pinned at all: the deliberate config-default path leaves
    # overrides empty so Codex uses its own config.toml top-level
    # ``model_provider`` default (a Databricks-wide setup). Resolve that.
    return _config_default_provider_base_url()


def _config_default_provider_base_url() -> str | None:
    """Base URL Codex's config.toml top-level ``model_provider`` default routes to.

    When omnigent pins no provider, Codex falls back to the top-level
    ``model_provider`` in the user's shared ``config.toml`` — unless the user
    dismissed that default, which pins Codex's built-in ``openai`` instead.

    :returns: The default provider table's ``base_url``, or ``None`` when the
        default is dismissed, absent, or unreadable.
    """
    import tomllib

    from omnigent.inner.codex_executor import _codex_home_config_source_from_env
    from omnigent.onboarding.detected import codex_config_provider_dismissed
    from omnigent.onboarding.provider_config import load_config

    if codex_config_provider_dismissed(load_config()):
        return None
    config_path = _codex_home_config_source_from_env() / "config.toml"
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
        provider_name = data["model_provider"]
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError):
        return None
    if not isinstance(provider_name, str):
        return None
    return _config_toml_provider_base_url(provider_name)


def _cli_config_provider_base_url(provider_name: str) -> str | None:
    """Base URL a cli-config provider name resolves to in the user's codex config.

    A ``cli-config`` launch pins only a ``model_provider`` name; the provider
    table lives in the user's shared ``config.toml``, which the launch never
    inlines. Read it here so the gateway-inference probe can see the URL.

    Only genuine cli-config provider names are looked up: ``"openai"`` is
    Codex's own login (no pinned AIGW) and ``"omnigent_databricks"`` is the
    profile branch's generated id, so both return ``None``.

    :param provider_name: Provider id from
        :func:`codex_session_meta_model_provider`.
    :returns: The provider table's ``base_url``, or ``None`` when it cannot be
        read.
    """
    if provider_name in ("openai", "omnigent_databricks"):
        return None
    return _config_toml_provider_base_url(provider_name)


def _config_toml_provider_base_url(provider_name: str) -> str | None:
    """Read ``[model_providers.<provider_name>].base_url`` from the shared config.toml.

    :param provider_name: A provider table key in the user's ``config.toml``.
    :returns: That table's ``base_url``, or ``None`` when it cannot be read.
    """
    import tomllib

    from omnigent.inner.codex_executor import _codex_home_config_source_from_env

    config_path = _codex_home_config_source_from_env() / "config.toml"
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
        base_url = data["model_providers"][provider_name]["base_url"]
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError):
        return None
    return base_url if isinstance(base_url, str) else None


def _codex_provider_launch(entry: ProviderEntry, model: str | None) -> NativeCodexLaunch | None:
    """Build a native-Codex launch that routes through a single provider entry.

    Mirrors the in-process codex harness routing for the ``openai`` surface:

    - a ``databricks`` entry routes via its ucode profile (the Databricks
      branch of :func:`build_native_codex_app` turns the profile into config
      overrides), so the launch carries ``profile`` and empty overrides;
    - a ``cli-config`` entry routes via a single ``model_provider`` ``-c``
      override pinning the custom provider its ``~/.codex/config.toml``
      defines (the provider table + credential live in that file, which the
      native server bridges into the session ``CODEX_HOME``);
    - a ``key`` / ``gateway`` / ``local`` entry routes via a generated
      ``model_provider`` ``-c`` override (base_url + bearer-token auth command
      + wire protocol).

    Returns ``None`` when *entry* cannot route Codex on its own — a
    ``subscription`` entry (which defers to Codex's own stored login), a
    provider that does not serve the ``openai`` surface, or a key/gateway/local
    entry with no credential or whose secret reference does not resolve in this
    process. A ``None`` lets the caller fall through to another provider rather
    than crash at terminal launch or strand the user at Codex's login screen.

    :param entry: The provider entry to route through, e.g. a ``key`` entry for
        ``openai`` or a ``databricks`` entry.
    :param model: An explicit/session model override that wins over the
        provider's default model, e.g. ``"gpt-5.5"``; ``None`` keeps the
        provider's default.
    :returns: A routable :class:`NativeCodexLaunch`, or ``None`` when *entry*
        cannot route without Codex's own login.
    """
    from omnigent.errors import OmnigentError
    from omnigent.onboarding.provider_config import (
        CLI_CONFIG_KIND,
        DATABRICKS_KIND,
        GATEWAY_KIND,
        KEY_KIND,
        LOCAL_KIND,
        OPENAI_FAMILY,
    )

    if entry.kind == DATABRICKS_KIND:
        return NativeCodexLaunch(
            config_overrides=[],
            model=model,
            profile=entry.profile,
            summary=f"Databricks ucode profile {entry.profile!r}",
        )
    if entry.kind == CLI_CONFIG_KIND:
        # Pin the config.toml-defined provider by name; its table (and
        # credential) ride along via the bridged config.toml. json.dumps
        # yields a valid TOML basic string for the -c override value.
        return NativeCodexLaunch(
            config_overrides=[f"model_provider={json.dumps(entry.model_provider)}"],
            model=model,
            profile=None,
            summary=(
                f"provider {entry.name!r} via cli-config (model_provider={entry.model_provider!r})"
            ),
        )
    if entry.kind not in (KEY_KIND, GATEWAY_KIND, LOCAL_KIND):
        return None
    try:
        family = entry.family(OPENAI_FAMILY)
    except OmnigentError:
        # The credential reference (``env:...`` / ``keychain:...``) does not
        # resolve in this process — treat the provider as unroutable so the
        # caller can try another instead of crashing at terminal launch.
        return None
    if family is None:
        return None
    if family.auth_command:
        auth_command = family.auth_command
    elif family.api_key:
        auth_command = f"printf %s {shlex.quote(family.api_key)}"
    else:
        # Serves openai but carries no usable credential.
        return None
    pinned = model or family.default_model
    overrides = _provider_codex_config_overrides(
        model=pinned,
        base_url=family.base_url,
        auth_command=auth_command,
        wire_api=family.wire_api or "responses",
    )
    return NativeCodexLaunch(
        config_overrides=overrides,
        model=pinned,
        profile=None,
        summary=f"provider {entry.name!r} (model={pinned})",
    )


def _first_routable_codex_provider(
    config: dict[str, object], *, exclude: str, model: str | None
) -> NativeCodexLaunch | None:
    """Find a provider other than *exclude* that can route a native Codex launch.

    Used when the resolved default is a ``subscription`` entry but Codex has no
    usable stored login: rather than strand the user at Codex's login screen,
    route through the first *other* provider serving the ``openai`` surface that
    can produce a launch (a real key/gateway/local credential or a Databricks
    profile). Explicit providers are tried before ambient detections — the
    user's config is authoritative — and ambient detections (e.g. a real
    ``OPENAI_API_KEY`` in the environment) are honored only as a fallback.

    This does **not** mutate the persisted default: the dead subscription
    remains the configured default, so if the user re-logs into Codex it
    resumes being used. This is a runtime safety net, not a default change.

    :param config: The explicit parsed config mapping (``providers:`` block);
        ambient detections are merged in read-only.
    :param exclude: The provider name to skip — the dead subscription default,
        e.g. ``"codex"``.
    :param model: An explicit/session model override, or ``None``.
    :returns: The first routable :class:`NativeCodexLaunch`, or ``None`` when no
        other provider can route Codex.
    """
    from omnigent.onboarding.detected import effective_config_with_detected
    from omnigent.onboarding.provider_config import (
        OPENAI_FAMILY,
        load_providers,
        provider_families,
    )

    explicit_providers = load_providers(config)
    merged_providers = load_providers(effective_config_with_detected(config))
    # Explicit first (authoritative), then ambient-only detections.
    ordered = list(explicit_providers.items()) + [
        (name, entry) for name, entry in merged_providers.items() if name not in explicit_providers
    ]
    for name, candidate in ordered:
        if name == exclude:
            continue
        if OPENAI_FAMILY not in provider_families(candidate):
            continue
        launch = _codex_provider_launch(candidate, model)
        if launch is not None:
            _logger.warning(
                "native-codex: subscription default %r has no usable Codex login; "
                "routing through provider %r instead.",
                exclude,
                name,
            )
            return launch
    return None


def _codex_login_usable() -> bool:
    """Whether Codex's own stored login can carry a launch that defers to it.

    Reads the same ``auth.json`` the launched Codex process will use (the
    bridged ``CODEX_HOME`` source), so a login-fallback launch can be marked
    doomed (``login_required``) only when the sign-in screen is genuinely
    what the TUI will render.

    :returns: ``True`` when a usable stored credential exists.
    """
    from omnigent.onboarding.ambient import codex_auth_has_credential

    return codex_auth_has_credential(_codex_home_config_source_from_env() / "auth.json")


def _ambient_builtin_codex_provider(config_profile: str | None) -> str | None:
    """Built-in provider the bridged config selects without any Codex login, if any.

    Layers the selected profile over ``config.toml`` the way
    :func:`materialize_codex_config_profile` does at start.
    """
    from omnigent.onboarding.codex_auth_readiness import (
        effective_self_sufficient_builtin_provider,
        load_codex_config,
    )

    source_home = _codex_home_config_source_from_env()
    config_path = source_home / "config.toml"
    config = load_codex_config(config_path) if config_path.exists() else {}
    if config is None:
        return None
    if config_profile is not None:
        overlay = load_codex_config(source_home / f"{config_profile}.config.toml")
        if overlay is None:
            # Codex < 0.134 keeps file profiles inline; newer codex fails at start on a
            # missing file anyway, so the fallback only matters where it is correct.
            profiles = config.get("profiles")
            overlay = profiles.get(config_profile) if isinstance(profiles, dict) else None
        if not isinstance(overlay, dict):
            return None
        _merge_tables(config, copy.deepcopy(overlay))
    return effective_self_sufficient_builtin_provider(config)


def _resolve_subscription_launch(
    entry: ProviderEntry, model: str | None, explicit: dict[str, object]
) -> NativeCodexLaunch:
    """Resolve a native-Codex launch when the Codex default is a ``subscription``.

    A subscription defers to Codex's own stored login — correct only when Codex
    is actually logged in. An empty / logged-out ``auth.json`` would otherwise
    route to Codex's login screen even though the user configured a real
    credential, so when Codex is not logged in this falls through to the first
    other configured provider that can route (runtime only — the persisted
    default is untouched). With no usable login and nothing to fall through to,
    Codex's own login is the correct outcome (the user must re-authenticate).

    :param entry: The resolved ``subscription`` provider entry (the Codex
        default), e.g. a ``codex`` CLI-login entry.
    :param model: An explicit/session model override, or ``None``.
    :param explicit: The explicit parsed config mapping (``providers:`` block),
        used for the fall-through search over other configured/detected
        providers.
    :returns: The resolved :class:`NativeCodexLaunch`.
    """
    # Pin codex's built-in ``openai`` provider: the bridged config.toml may
    # set a custom default ``model_provider`` (e.g. a Databricks AI
    # Gateway provider), which would silently hijack a Subscription selection. A
    # no-op when the user's config sets no custom default.
    subscription_overrides = ['model_provider="openai"']
    if _codex_login_usable():
        log_info_once(
            _logger,
            "native-codex routing: Codex CLI login (subscription provider %r; Codex is logged in)",
            entry.name,
        )
        return NativeCodexLaunch(
            config_overrides=subscription_overrides,
            model=model,
            profile=None,
            summary=f"Codex CLI login (subscription provider {entry.name!r}; Codex is logged in)",
        )
    fallback = _first_routable_codex_provider(explicit, exclude=entry.name, model=model)
    if fallback is not None:
        return fallback
    log_info_once(
        _logger,
        "native-codex routing: Codex CLI login (subscription provider %r has no usable "
        "Codex login and no alternative provider is configured)",
        entry.name,
    )
    return NativeCodexLaunch(
        config_overrides=subscription_overrides,
        model=model,
        profile=None,
        summary=(
            f"Codex CLI login (subscription provider {entry.name!r} has no usable Codex "
            "login and no alternative provider is configured) — the TUI likely renders "
            "the sign-in screen and never starts a thread"
        ),
        login_required=True,
    )


def resolve_native_codex_launch(
    *,
    model: str | None,
    spec: AgentSpec | None = None,
    terminal_launch_args: Sequence[str] = (),
) -> NativeCodexLaunch:
    """Resolve the native Codex launch config across all offerings.

    Mirrors the in-process codex harness routing precedence
    (:func:`omnigent.runtime.workflow._resolve_provider_for_build`) for the
    ``openai`` surface, so ``omnigent codex`` and a host-spawned native
    Codex session route through ``omnigent setup``:

    0. (with *spec*) a spec-level credential — ``executor.auth`` naming a
       provider (:class:`~omnigent.spec.types.ProviderAuth`, fails loud when
       undeclared), a spec :class:`~omnigent.spec.types.DatabricksAuth`, or a
       legacy ``executor.profile`` / ``executor.config.profile`` — resolved
       through :func:`~omnigent.runtime.workflow._resolve_provider_for_build`
       itself, the same resolver the in-process harness uses, so a spec that
       routes in-process routes natively too. A spec ``ApiKeyAuth`` routes
       through a synthesized key provider with its declared endpoint;

    1. an explicit per-family default provider →
       - ``key`` / ``gateway`` / ``local`` → provider ``-c`` overrides
         (base_url + token + wire), ``profile=None``;
       - ``databricks`` → the ucode profile path (its profile);
       - ``subscription`` → the Codex CLI's own stored login (no overrides)
         **when Codex is actually logged in**; otherwise (empty / logged-out
         ``auth.json``) fall through to the first other configured provider
         that can route, so a real credential is not shadowed by a dead
         subscription default;
    2. else a global ``auth:`` block → ucode for Databricks, or provider
       overrides for an inline API key;
    3. else an ambient-detected provider (first run without configure);
    4. else a self-sufficient built-in provider the bridged ``config.toml``
       selects, read through the ``--profile`` in *terminal_launch_args*
       (e.g. ``amazon-bedrock`` — Codex authenticates it itself);
    5. else the codex CLI's own login.

    Without a *spec* (or when the spec carries no spec-level credential),
    credentials are controlled by ``omnigent setup`` provider config (or the
    legacy global ``auth:`` block) exactly as before — there is no CLI/env
    profile override, and machine-level flows are unchanged.

    :param model: An explicit/session model override that wins over the
        provider's default model, or ``None``.
    :param spec: The custom agent spec launching this session, when there is
        one, so its ``executor.auth`` / legacy profile win over machine-level
        config (issue #2744 — parity with the in-process codex harness).
    :param terminal_launch_args: Codex CLI pass-through args; their
        ``--profile`` selects the config-file layer the bridged config is read
        through, as :func:`build_codex_native_server` applies it at start.
    :returns: The resolved :class:`NativeCodexLaunch`.
    """
    from omnigent.inference_config import (
        load_runtime_inference_config,
        resolve_bound_model,
        resolve_bound_provider,
    )
    from omnigent.onboarding.ambient import codex_config_detection
    from omnigent.onboarding.detected import (
        dismissed_detection_names,
        effective_config_with_detected,
    )
    from omnigent.onboarding.provider_config import (
        SUBSCRIPTION_KIND,
        default_provider_for_harness,
        load_config,
    )
    from omnigent.runtime.workflow import (
        _load_global_auth,
        _resolve_provider_for_build,
        _synthesize_codex_api_key_provider,
    )
    from omnigent.spec.types import DatabricksAuth

    explicit = load_runtime_inference_config(load_config())
    bound = resolve_bound_provider(
        explicit, "codex-native", spec.executor.auth if spec is not None else None
    )
    if bound is not None:
        selected = resolve_bound_model(explicit, "codex-native", model)
        bound_launch = _codex_provider_launch(bound, selected)
        if bound_launch is None:
            raise ValueError(
                f"Configured provider {bound.name!r} cannot route Codex. "
                "Check its OpenAI endpoint and credential reference."
            )
        return bound_launch
    config_detection = codex_config_detection()
    config_provider_dismissed = (
        config_detection is not None
        and config_detection.name in dismissed_detection_names(explicit)
    )
    # When the launch ends up on codex's own login with NO provider routing,
    # the bridged config.toml's custom default model_provider would still
    # apply — including one the user explicitly Removed (dismissed). Pin
    # codex's built-in provider in that case so the dismissal holds at run
    # time. An undetectable/undismissed custom provider keeps its routing.
    no_provider_overrides = ['model_provider="openai"'] if config_provider_dismissed else []
    if spec is not None and (
        spec.executor.auth is not None
        or spec.executor.profile
        or spec.executor.config.get("profile")
    ):
        # Share credential resolution with the in-process harness so spec
        # auth, including inline keys, takes precedence over machine defaults.
        spec_entry = _resolve_provider_for_build(
            spec, harness_type="codex", for_launch=True, actual_harness="codex-native"
        )
        if spec_entry is not None:
            if spec_entry.kind == SUBSCRIPTION_KIND:
                # A spec-named subscription defers to Codex's own login,
                # logged in or not. The machine-default path would substitute
                # the first OTHER routable provider on a logged-out Codex
                # (:func:`_resolve_subscription_launch`) — never do that for
                # an explicit spec declaration: silently running a credential
                # the spec did not name is worse than the login screen.
                spec_codex_logged_in = _codex_login_usable()
                if spec_codex_logged_in:
                    state = "Codex is logged in"
                else:
                    state = (
                        "Codex is not logged in — the TUI likely renders the "
                        "sign-in screen and never starts a thread"
                    )
                return NativeCodexLaunch(
                    config_overrides=['model_provider="openai"'],
                    model=model,
                    profile=None,
                    summary=f"Codex CLI login (spec provider {spec_entry.name!r}; {state})",
                    login_required=not spec_codex_logged_in,
                )
            launch = _codex_provider_launch(spec_entry, model)
            if launch is not None:
                if launch.profile is not None:
                    log_info_once(
                        _logger,
                        "native-codex routing: Databricks ucode profile %r (spec auth)",
                        launch.profile,
                    )
                else:
                    log_info_once(
                        _logger,
                        "native-codex routing: provider %r (spec auth, model=%s)",
                        spec_entry.name,
                        launch.model,
                    )
                return launch
            _logger.warning(
                "native-codex: spec-level provider %r has no usable openai credential — "
                "falling back to machine-level resolution.",
                spec_entry.name,
            )
    entry = default_provider_for_harness(explicit, "codex")
    if entry is None:
        # No explicit provider default: global auth wins over ambient
        # (parity with _resolve_provider_for_build).
        global_auth = _load_global_auth()
        if isinstance(global_auth, DatabricksAuth):
            return NativeCodexLaunch(
                config_overrides=[],
                model=model,
                profile=global_auth.profile,
                summary=f"Databricks ucode profile {global_auth.profile!r} (global auth block)",
            )
        if global_auth is not None:
            entry = _synthesize_codex_api_key_provider(global_auth)
        else:
            entry = default_provider_for_harness(effective_config_with_detected(explicit), "codex")

    if (
        entry is None
        and config_detection is not None
        and config_detection.model_provider is not None
        and not config_provider_dismissed
    ):
        # An adopted cli-config entry can explicitly shadow the same ambient
        # detection without being marked the Omnigent default. Codex still
        # selects that provider from config.toml, so pin the already-resolved
        # detection instead of describing this as an OpenAI-login launch.
        # This keeps rollout metadata, app-server, and remote TUI routing on
        # one immutable provider selection during cold resume.
        provider_id = config_detection.model_provider
        log_info_once(
            _logger,
            "native-codex routing: config.toml provider %r (ambient fallback, model=%s)",
            provider_id,
            model,
        )
        return NativeCodexLaunch(
            config_overrides=[f"model_provider={json.dumps(provider_id)}"],
            model=model,
            profile=None,
            summary=f"Codex config.toml provider {provider_id!r} (ambient fallback)",
        )

    from omnigent.host.databricks_credential import api_key_auth_precludes_broker

    if entry is None and not api_key_auth_precludes_broker(spec):
        # Use the managed host's credential broker only when no provider or
        # explicit API-key auth selected a route. Host boot populated ucode
        # state so the model resolves to a served id.
        from omnigent.host.databricks_credential import (
            HOST_DATABRICKS_PROFILE,
            broker_token_command,
        )
        from omnigent.inner.databricks_executor import _read_databrickscfg_host

        connect_host = _read_databrickscfg_host(HOST_DATABRICKS_PROFILE)
        if connect_host and broker_token_command(connect_host.rstrip("/")):
            connect_host = connect_host.rstrip("/")
            resolved_model = _resolve_databricks_codex_model(
                connect_host, HOST_DATABRICKS_PROFILE, model
            )
            log_info_once(
                _logger,
                "native-codex routing: managed connect host — Databricks Unity Gateway "
                "via the credential broker (host-only [omnigent] profile + sidecar).",
            )
            return NativeCodexLaunch(
                config_overrides=_databricks_codex_config_overrides(
                    model=resolved_model,
                    base_url=_databricks_codex_base_url(connect_host),
                    auth_command=_databricks_codex_auth_command(
                        connect_host, HOST_DATABRICKS_PROFILE
                    ),
                ),
                model=resolved_model,
                profile=None,
                summary="Databricks Unity Gateway (managed connect host, broker-minted)",
            )

    if entry is None:
        try:
            ambient_profile = codex_config_profile(terminal_launch_args)
        except ValueError:
            # Malformed selectors are reported where launch args are validated, at start.
            ambient_profile = None
        ambient_builtin = _ambient_builtin_codex_provider(ambient_profile)
        if ambient_builtin is not None:
            log_info_once(
                _logger,
                "native-codex routing: config.toml built-in provider %r (Codex-native "
                "ambient config; Codex authenticates it itself)",
                ambient_builtin,
            )
            return NativeCodexLaunch(
                config_overrides=[f"model_provider={json.dumps(ambient_builtin)}"],
                model=model,
                profile=None,
                summary=(
                    f"Codex config.toml built-in provider {ambient_builtin!r} "
                    "(Codex-native ambient config; Codex authenticates it itself)"
                ),
            )
        log_info_once(
            _logger,
            "native-codex routing: Codex CLI login (no provider configured for the Codex "
            "harness, no Databricks profile). Run `omnigent setup --no-internal-beta` to route "
            "through a provider.",
        )
        return NativeCodexLaunch(
            config_overrides=no_provider_overrides,
            model=model,
            profile=None,
            summary=(
                "Codex CLI login (no provider configured for the codex harness, no "
                "Databricks profile) — the TUI likely renders the ChatGPT sign-in "
                f"screen and never starts a thread; run `{cli_invocation()} setup` "
                "to route through a provider"
            ),
            login_required=not _codex_login_usable(),
        )
    if entry.kind == SUBSCRIPTION_KIND:
        return _resolve_subscription_launch(entry, model, explicit)

    launch = _codex_provider_launch(entry, model)
    if launch is not None:
        if launch.profile is not None:
            log_info_once(
                _logger, "native-codex routing: Databricks ucode profile %r", launch.profile
            )
        else:
            log_info_once(
                _logger, "native-codex routing: provider %r (model=%s)", entry.name, launch.model
            )
        return launch
    # Default provider can't route on its own (no openai surface / no usable
    # credential / unresolvable secret) → Codex's own login.
    _logger.warning(
        "native-codex: provider %r is the Codex default but has no usable openai "
        "credential — falling back to Codex's own login.",
        entry.name,
    )
    return NativeCodexLaunch(
        config_overrides=no_provider_overrides,
        model=model,
        profile=None,
        summary=(
            f"Codex CLI login (provider {entry.name!r} is the codex default but has no "
            "usable openai credential) — the TUI likely renders the sign-in screen "
            "and never starts a thread"
        ),
        login_required=not _codex_login_usable(),
    )


def client_for_transport(
    transport: str,
    *,
    client_name: str = "omnigent",
) -> CodexAppServerClient:
    """
    Build an app-server client for a persisted transport string.

    The native Codex app-server is reachable over either a loopback
    WebSocket (``"ws://IP:PORT"`` / ``"wss://..."``) or a Unix socket
    path (legacy ``"/path/app-server.sock"``). Both the host-spawned
    runner and the local CLI now listen on ``ws://`` — the only
    transport Codex CLI ``app-server`` accepts since it dropped
    ``unix://`` support — and persist whichever was used as the bridge
    state's ``socket_path``. Every connect site (executor steering /
    interrupt / run_turn, forwarder, initial turn) routes through this
    one rule so a ``ws://`` transport is never mistakenly wrapped in
    ``Path(...)`` and dialed as a (nonexistent) Unix socket.

    :param transport: App-server transport from bridge state, e.g.
        ``"ws://127.0.0.1:9876"`` or
        ``"/home/u/.omnigent/codex-native/x/app-server.sock"``.
    :param client_name: App-server initialize-handshake client name,
        e.g. ``"omnigent-codex-native"``.
    :returns: A client configured for the transport (not yet connected).
    """
    if transport.startswith(("ws://", "wss://")):
        return CodexAppServerClient(ws_url=transport, client_name=client_name)
    return CodexAppServerClient(Path(transport), client_name=client_name)


def normalize_codex_permission_launch_args(
    terminal_launch_args: Sequence[str] | None,
) -> list[str]:
    """Complete permission launch args into their effective stance.

    Legacy Full Access args (a ``default_permissions=":danger-full-access"``
    profile with no approval policy) gain ``approval_policy="never"``. Every
    other stance passes through unchanged, so the bare default runs Codex's own
    default (or the user's Codex config).
    """
    args = canonical_codex_launch_args(terminal_launch_args or ())
    full_access = False
    has_approval_policy = "--dangerously-bypass-approvals-and-sandbox" in args
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            break
        assignment: str | None = None
        if arg in {"--ask-for-approval", "-a"} or arg.startswith(("--ask-for-approval=", "-a=")):
            has_approval_policy = True
        elif arg in {"--config", "-c"} and index + 1 < len(args):
            index += 1
            assignment = args[index]
        elif arg.startswith(("--config=", "-c=")):
            assignment = arg.split("=", 1)[1]
        if assignment is not None:
            key, _, raw_value = assignment.partition("=")
            key = key.strip()
            if key == "approval_policy":
                has_approval_policy = True
            elif key == "default_permissions":
                full_access = _codex_config_string(raw_value) == ":danger-full-access"
        index += 1
    if full_access and not has_approval_policy:
        args.extend(["-c", 'approval_policy="never"'])
    return args


def _codex_config_string(raw_value: str) -> str:
    try:
        value = tomlkit.parse(f"value = {raw_value}")["value"]
    except Exception:  # noqa: BLE001 - Codex accepts some unquoted CLI config values.
        value = raw_value.strip().strip('"').strip("'")
    return value if isinstance(value, str) else ""


def _codex_config_assignments(
    terminal_launch_args: Sequence[str] | None,
) -> Iterator[tuple[str, str]]:
    """Yield each ``-c``/``--config`` assignment in the launch args as ``(key, raw_value)``."""
    args = canonical_codex_launch_args(terminal_launch_args or ())
    index = 0
    while index < len(args):
        arg = args[index]
        assignment: str | None = None
        if arg == "--":
            break
        if arg in {"--config", "-c"} and index + 1 < len(args):
            index += 1
            assignment = args[index]
        elif arg.startswith(("--config=", "-c=")):
            assignment = arg.split("=", 1)[1]
        if assignment is not None:
            key, _, raw_value = assignment.partition("=")
            yield key.strip(), raw_value
        index += 1


# Model-window keys sized per session: the thread's context window and the
# token count that triggers auto-compaction.
_CODEX_MODEL_WINDOW_KEYS = ("model_context_window", "model_auto_compact_token_limit")


def codex_model_window_overrides(terminal_launch_args: Sequence[str] | None) -> list[str]:
    """Return the launch args' context-window overrides for the app-server.

    The ``--remote`` TUI does not run turns, so a ``-c model_context_window=N``
    on its argv alone leaves the thread at the model catalog's default window.
    Only positive integers are carried; the last assignment of a key wins.

    :param terminal_launch_args: Persisted Codex launch arguments, e.g.
        ``["-c", "model_context_window=872000"]``.
    :returns: ``-c`` assignment strings, e.g. ``["model_context_window=872000"]``.
    """
    windows: dict[str, int] = {}
    for key, raw_value in _codex_config_assignments(terminal_launch_args):
        if key not in _CODEX_MODEL_WINDOW_KEYS:
            continue
        try:
            value = tomlkit.parse(f"value = {raw_value}")["value"]
        except Exception:  # noqa: BLE001 - not a TOML value; Codex would reject it too.
            value = None
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            windows[key] = int(value)
        else:
            windows.pop(key, None)
    return [f"{key}={value}" for key, value in windows.items()]


def _sets_auto_compact_limit(args: Sequence[str], *, past_separator: bool) -> bool:
    """Whether *args* carry an explicit ``model_auto_compact_token_limit`` assignment.

    Each token is expanded with the app server's canonicalization, so every spelling
    Codex accepts counts. A session's args stop at a ``--`` separator, since what follows
    is prompt text. A configured wrapper's tail is scanned past it, as its ``-c`` options
    still reach Codex before the generated overrides.
    """
    tokens: list[str] = []
    for arg in args:
        if arg == "--" and not past_separator:
            break
        tokens.extend(canonical_codex_launch_args([arg]))
    for index, token in enumerate(tokens):
        if token in ("-c", "--config") and index + 1 < len(tokens):
            assignment = tokens[index + 1]
        elif token.startswith(("--config=", "-c=")):
            assignment = token.split("=", 1)[1]
        else:
            continue
        if assignment.partition("=")[0].strip() == "model_auto_compact_token_limit":
            return True
    return False


def codex_auto_compact_launch_args(
    terminal_launch_args: Sequence[str] | None,
    auto_compact_window: int | None,
    *,
    configured_args: Sequence[str] = (),
) -> list[str] | None:
    """Return the launch args with Codex's auto-compaction limit set, unless one is explicit.

    An explicit limit is one in the session's launch args or in the configured app-server
    args, which precede the generated overrides, so a Factory default there would win.
    The limit goes first, ahead of any ``--`` prompt separator the args carry.

    :param terminal_launch_args: Persisted Codex launch arguments, e.g.
        ``["--model", "gpt-6"]``.
    :param auto_compact_window: Token count to compact at, e.g. ``250000``;
        ``None`` leaves the args unchanged.
    :param configured_args: The configured app-server wrapper's args, e.g.
        ``["-c", "model_auto_compact_token_limit=90000"]``.
    :returns: The launch args, e.g. ``["-c", "model_auto_compact_token_limit=250000", ...]``.
    """
    args = list(terminal_launch_args) if terminal_launch_args is not None else None
    if (
        auto_compact_window is None
        or _sets_auto_compact_limit(configured_args, past_separator=True)
        or _sets_auto_compact_limit(terminal_launch_args or [], past_separator=False)
    ):
        return args
    return ["-c", f"model_auto_compact_token_limit={auto_compact_window}", *(args or [])]


_OMNIGENT_TOOL_APPROVAL_KEY = re.compile(r"mcp_servers\.omnigent\.tools\.([a-z_]+)\.approval_mode")


def codex_mcp_tool_approval_overrides(
    terminal_launch_args: Sequence[str] | None,
) -> list[str]:
    """Return the launch args' explicit approval modes for Omnigent ``sys_*`` and unprompted tools.

    These ``mcp_servers.omnigent.tools.<tool>.approval_mode`` assignments must
    also reach the app-server that runs web-chat turns. Other MCP servers,
    config keys, and the global approval policy are left untouched.

    :param terminal_launch_args: Persisted Codex launch arguments.
    :returns: ``-c`` assignment strings for :func:`build_codex_native_server`.
    """
    modes: dict[str, str | None] = {}
    for key, raw_value in _codex_config_assignments(terminal_launch_args):
        # Codex applies overrides in order: a later key or parent-table assignment wins.
        for tracked_key in [tracked for tracked in modes if tracked.startswith(f"{key}.")]:
            del modes[tracked_key]
        match = _OMNIGENT_TOOL_APPROVAL_KEY.fullmatch(key)
        if match and (match[1].startswith("sys_") or match[1] in UNPROMPTED_OMNIGENT_TOOLS):
            modes[key] = _codex_config_string(raw_value)
    # Only explicit grants and prompts are carried; Codex rejects "deny" at startup.
    return [
        f"{key}={json.dumps(mode)}" for key, mode in modes.items() if mode in {"approve", "prompt"}
    ]


def _codex_resume_permission_params(terminal_launch_args: Sequence[str] | None) -> CodexParams:
    """Convert persisted Codex permission args into thread-resume overrides."""
    params: CodexParams = {}
    typed_params: CodexParams = {}
    args = normalize_codex_permission_launch_args(terminal_launch_args)
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            break
        value: str | None = None
        if arg == "--dangerously-bypass-approvals-and-sandbox":
            typed_params.update(approvalPolicy="never", sandbox="danger-full-access")
        elif arg in {"--ask-for-approval", "-a", "--sandbox", "-s"}:
            if index + 1 < len(args):
                value = args[index + 1]
                index += 1
            if value is not None:
                field = "approvalPolicy" if arg in {"--ask-for-approval", "-a"} else "sandbox"
                typed_params[field] = value
        elif arg.startswith(("--ask-for-approval=", "-a=")):
            typed_params["approvalPolicy"] = arg.split("=", 1)[1]
        elif arg.startswith(("--sandbox=", "-s=")):
            typed_params["sandbox"] = arg.split("=", 1)[1]
        elif arg in {"--config", "-c"} and index + 1 < len(args):
            index += 1
            key, _, value = args[index].partition("=")
            _set_codex_resume_config_param(params, key, value)
        elif arg.startswith(("--config=", "-c=")):
            key, _, value = arg.split("=", 1)[1].partition("=")
            _set_codex_resume_config_param(params, key, value)
        index += 1
    if "--approve-for-me" in args:
        if "sandbox" in typed_params:
            raise ValueError("--approve-for-me conflicts with sandbox and bypass flags")
        params.update(
            approvalsReviewer="auto_review", approvalPolicy="on-request", sandbox="workspace-write"
        )
    params.update(typed_params)
    if "permissions" in params:
        params.pop("sandbox", None)
    return params


_CODEX_RESUME_PERMISSION_CONFIG_FIELDS = {
    "approval_policy": "approvalPolicy",
    "approvals_reviewer": "approvalsReviewer",
    "default_permissions": "permissions",
    "sandbox_mode": "sandbox",
}


def _set_codex_resume_config_param(params: CodexParams, key: str, raw_value: str) -> bool:
    key = key.strip()
    field = _CODEX_RESUME_PERMISSION_CONFIG_FIELDS.get(key)
    if field is not None:
        value = _codex_config_string(raw_value)
        if not value:
            return False
        params[field] = value
        return True
    if key.split(".", 1)[0] not in {"sandbox_workspace_write", "network", "permissions"}:
        return False
    try:
        config_value = tomlkit.parse(f"value = {raw_value}").unwrap()["value"]
    except tomlkit.exceptions.TOMLKitError:
        config_value = raw_value.strip().strip("\"'")
    try:
        json.dumps(config_value, allow_nan=False)
    except (TypeError, ValueError):
        return False
    config = cast(CodexParams, params.setdefault("config", {}))
    _set_codex_resume_config_value(config, key, config_value)
    return True


def _set_codex_resume_config_value(config: CodexParams, key: str, value: object) -> None:
    """Preserve CLI order without overlapping keys in the app-server's unordered config map."""
    for existing_key in list(config):
        if existing_key.startswith(f"{key}."):
            del config[existing_key]
    segments = key.split(".")
    for prefix_length in range(1, len(segments)):
        ancestor = ".".join(segments[:prefix_length])
        if ancestor not in config:
            continue
        target = config
        for segment in (ancestor, *segments[prefix_length:-1]):
            if not isinstance(target.get(segment), dict):
                target[segment] = {}
            target = cast(CodexParams, target[segment])
        target[segments[-1]] = value
        return
    config[key] = value


def _restamp_codex_rollout_model_provider(rollout_path: Path, model_provider: str) -> None:
    """
    Rewrite a rollout's ``session_meta.model_provider``, keeping every later record.

    :param rollout_path: Rollout JSONL whose first record is ``session_meta``.
    :param model_provider: Provider id to record, e.g. ``"Databricks"``.
    :raises ValueError: If the rollout does not start with ``session_meta``.
    """
    tmp: Path | None = None
    try:
        with rollout_path.open("rb") as source:
            record = json.loads(source.readline())
            payload = record.get("payload") if isinstance(record, dict) else None
            if not isinstance(payload, dict) or record.get("type") != "session_meta":
                raise ValueError(f"{rollout_path} does not start with session_meta")
            payload["model_provider"] = model_provider
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=rollout_path.parent,
                prefix=f".{rollout_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as target:
                tmp = Path(target.name)
                target.write(json.dumps(record, separators=(",", ":")).encode() + b"\n")
                while chunk := source.read(1 << 20):
                    target.write(chunk)
        os.replace(target.name, rollout_path)
        tmp = None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


async def preload_codex_thread_for_resume(
    transport: str,
    thread_id: str,
    *,
    terminal_launch_args: Sequence[str] | None = None,
    retain_client: bool = False,
    cwd: Path | None = None,
    model_provider: str | None = None,
    rollout_path: Path | None = None,
) -> CodexAppServerClient | None:
    """
    Load an existing Codex thread into a freshly started app-server.

    A rollout JSONL on disk is not enough for immediate web-message
    injection: a new app-server can reject ``turn/start`` with
    ``thread not found`` until some client has resumed the thread. This
    helper runs the lightweight ``thread/resume`` call before bridge
    state is exposed to the web-message executor.

    :param transport: App-server transport, e.g. ``"ws://127.0.0.1:9876"``
        or ``"/tmp/app-server.sock"``.
    :param thread_id: Codex thread id to load, e.g.
        ``"019e96aa-0be2-7343-8d3b-6f914d60936b"``.
    :param terminal_launch_args: Persisted permission overrides for the resumed thread.
    :param retain_client: Keep the thread subscribed through terminal attachment.
        The caller must pass the returned client to the forwarder and close it.
    :param cwd: Session working directory for resolving additional writable roots.
    :param model_provider: Launch-selected provider to apply over persisted thread settings.
        None preserves Codex's default resume behavior.
    :param rollout_path: Thread rollout to restamp when Codex refuses the resume
        because its effective provider differs, e.g. under a managed config,
        because an organization policy requires another provider, or because
        the thread's recorded provider is no longer configured.
        None surfaces that refusal.
    :returns: The subscribed client when retained, otherwise None.
    :raises RuntimeError: If the app-server rejects the resume.
    """
    client = client_for_transport(
        transport,
        client_name="omnigent-codex-native-preload",
    )
    retained = False
    try:
        await client.connect()
        params = _codex_resume_permission_params(terminal_launch_args)
        # Resume otherwise restores the persisted provider even when startup
        # config and the refreshed rollout name a different one.
        if model_provider is not None:
            params["modelProvider"] = model_provider
        effective_cwd, additional_roots = codex_workspace_roots(
            terminal_launch_args or (), cwd or Path.cwd()
        )
        if additional_roots:
            response = await client.request(
                "config/read", {"includeLayers": False, "cwd": str(effective_cwd)}
            )
            result = response.get("result")
            loaded_config = result.get("config") if isinstance(result, dict) else None
            if not isinstance(loaded_config, dict):
                raise ValueError("Codex config/read returned an invalid config")
            sandbox_config = loaded_config.get("sandbox_workspace_write") or {}
            roots = sandbox_config.get("writable_roots") or []
            config = cast(CodexParams, params.setdefault("config", {}))
            if "sandbox_workspace_write" in config:
                configured = config["sandbox_workspace_write"]
                if not isinstance(configured, dict):
                    raise ValueError("sandbox_workspace_write must be a table")
                roots = configured.get("writable_roots", roots)
            roots = config.get("sandbox_workspace_write.writable_roots", roots)
            if not isinstance(roots, list) or not all(isinstance(root, str) for root in roots):
                raise ValueError(
                    "sandbox_workspace_write.writable_roots must be an array of paths"
                )
            if params.get("permissions") or loaded_config.get("default_permissions"):
                roots = []
            params["runtimeWorkspaceRoots"] = list(
                dict.fromkeys(
                    [
                        str(effective_cwd),
                        *additional_roots,
                        *(absolute_codex_path(root, effective_cwd) for root in roots),
                    ]
                )
            )
            params["cwd"] = str(effective_cwd)
        resume_params: CodexParams = {"threadId": thread_id, "excludeTurns": True, **params}
        try:
            await client.request("thread/resume", resume_params)
        except CodexAppServerResponseError as exc:
            if rollout_path is None:
                raise
            current_provider = codex_resume_required_model_provider(exc)
            unconfigured_provider = codex_resume_unconfigured_model_provider(exc)
            if unconfigured_provider is not None:
                # The refusal names only the thread's missing provider; move the
                # thread to the one this launch runs so the session stays resumable.
                current_provider = model_provider or await _codex_effective_model_provider(
                    client, effective_cwd
                )
                if current_provider == unconfigured_provider:
                    current_provider = None
            if current_provider is None:
                raise
            _logger.warning(
                "Codex resumes thread %s only under provider %r (requested %r); restamping %s",
                thread_id,
                current_provider,
                model_provider,
                rollout_path,
            )
            await asyncio.to_thread(
                _restamp_codex_rollout_model_provider, rollout_path, current_provider
            )
            await client.request(
                "thread/resume", {**resume_params, "modelProvider": current_provider}
            )
        if retain_client:
            retained = True
            return client
    finally:
        if not retained:
            await client.close()
    return None


async def apply_codex_thread_effort(
    transport: str,
    thread_id: str,
    effort: str,
    *,
    model: str | None = None,
    bridge_dir: Path | None = None,
) -> None:
    """
    Set a loaded thread's reasoning effort via ``thread/settings/update``.

    A resumed thread takes its effort from the rollout, not ``config.toml``.
    After a runner restart the rollout is the cold-resume synthesis (no effort
    recorded), and a forked clone's rollout carries the SOURCE's effort, so the
    thread — and the TUI footer — would sit at the wrong level until a web turn
    re-applied the session's effort. This is that re-application, run once the
    thread has started.

    :param transport: App-server transport, e.g. ``"ws://127.0.0.1:9876"``.
    :param thread_id: Loaded Codex thread id, e.g. ``"019e96aa-..."``.
    :param effort: Session-persisted effort, e.g. ``"ultra"``.
    :param model: Model the thread runs, or ``None``; the effort is clamped to
        a level that model accepts.
    :param bridge_dir: Session bridge directory for reading the current model
        and mirroring the applied effort back to the terminal config.
    :raises Exception: If the app-server rejects the update.
    """
    client = client_for_transport(transport, client_name="omnigent-codex-native-effort")
    try:
        await asyncio.wait_for(client.connect(), timeout=_EFFORT_CONNECT_TIMEOUT_SECONDS)
        if model is None and bridge_dir is not None:
            pending = await asyncio.to_thread(read_unmirrored_codex_settings, bridge_dir)
            model = pending.get("model") or await asyncio.to_thread(
                read_codex_config_model, bridge_dir
            )
        applied_effort = await resolve_codex_effort_for_model(
            client, effort, model, transport=transport
        )
        await asyncio.wait_for(
            client.request(
                "thread/settings/update",
                {"threadId": thread_id, "effort": applied_effort},
            ),
            timeout=_EFFORT_SETTINGS_UPDATE_TIMEOUT_SECONDS,
        )
        # The mirror takes a cross-process file lock, so keep it off the event loop.
        if bridge_dir is not None and await asyncio.to_thread(
            mirror_applied_codex_settings, bridge_dir, {"effort": applied_effort}
        ):
            _logger.warning(
                "Failed to mirror resumed Codex reasoning effort %s into config.toml "
                "(thread=%s, bridge=%s)",
                applied_effort,
                thread_id,
                bridge_dir,
            )
    finally:
        # A wedged server can stall the closing handshake; it must not mask the result.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.close(), timeout=_EFFORT_CLOSE_TIMEOUT_SECONDS)


async def apply_codex_thread_collaboration_mode(
    transport: str,
    thread_id: str,
    mode: str,
    *,
    model: str,
    effort: str | None = None,
) -> None:
    """
    Set a loaded thread's collaboration mode via ``thread/settings/update``.

    Null ``developer_instructions`` keeps the mode's built-in prompt.

    :param transport: App-server transport, e.g. ``"ws://127.0.0.1:9876"``.
    :param thread_id: Loaded Codex thread id, e.g. ``"019e96aa-..."``.
    :param mode: Codex collaboration mode, e.g. ``"plan"``.
    :param model: Model the thread runs; Codex requires it in the mode settings.
    :param effort: Session-persisted effort, or ``None``; resolved to a level
        ``model`` accepts, as :func:`apply_codex_thread_effort` does.
    :raises Exception: If the app-server rejects the update.
    """
    client = client_for_transport(transport, client_name="omnigent-codex-native-plan-mode")
    try:
        await asyncio.wait_for(client.connect(), timeout=_EFFORT_CONNECT_TIMEOUT_SECONDS)
        applied_effort = (
            await resolve_codex_effort_for_model(client, effort, model, transport=transport)
            if effort is not None
            else effort_for_model_switch(None, model)
        )
        await asyncio.wait_for(
            client.request(
                "thread/settings/update",
                {
                    "threadId": thread_id,
                    "collaborationMode": {
                        "mode": mode,
                        "settings": {
                            "model": model,
                            "reasoning_effort": applied_effort,
                            "developer_instructions": None,
                        },
                    },
                },
            ),
            timeout=_EFFORT_SETTINGS_UPDATE_TIMEOUT_SECONDS,
        )
    finally:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.close(), timeout=_EFFORT_CLOSE_TIMEOUT_SECONDS)


def codex_terminal_env(app_server: CodexNativeAppServer) -> dict[str, str]:
    """
    Build terminal env overrides for the native Codex TUI.

    The terminal and app-server share resource attributes for telemetry attribution.

    :param app_server: Running app-server wrapper.
    :returns: Environment variables for the terminal process.
    """
    return {
        key: value
        for key, value in {**app_server.env, "CODEX_HOME": str(app_server.codex_home)}.items()
        if key
        in {"CODEX_HOME", "DATABRICKS_HOST", "DATABRICKS_CODEX_TOKEN", "OTEL_RESOURCE_ATTRIBUTES"}
        or key.startswith(("OPENAI_", "HTTP_", "HTTPS_", "NO_PROXY", "ALL_PROXY"))
    }


# Codex's full-bypass flag. Disables BOTH the approval prompts and the
# command sandbox in one switch. Verified against codex-cli 0.140.0-alpha.2:
# it is mutually exclusive with the approval flag only — passing
# ``--ask-for-approval`` (or its ``-a`` alias, in any spelling) alongside it
# aborts at startup with "cannot be used with
# --dangerously-bypass-approvals-and-sandbox". ``--sandbox`` / ``-s`` do NOT
# conflict (the bypass already implies ``danger-full-access``), so leaving
# them in is harmless. We strip BOTH anyway when bypass is on — the approval
# flag because it MUST go, the sandbox flag for hygiene so the launched arg
# list reflects a single coherent stance.
_CODEX_BYPASS_SANDBOX_FLAG = "--dangerously-bypass-approvals-and-sandbox"
_CODEX_BYPASS_HOOK_TRUST_FLAG = "--dangerously-bypass-hook-trust"
# Granular approval/sandbox flags to drop when bypass is on. The web
# approval presets emit the long ``--flag value`` form
# (see web CODEX_NATIVE_APPROVAL_MODES), but ``terminal_launch_args`` is
# client-supplied (validated only for count/length), so the short aliases
# (``-a`` / ``-s``) are included too: ``-a`` triggers the same startup abort
# as ``--ask-for-approval`` and must never reach codex. Each is matched in
# both the space-separated (``-a never``) and joined (``-a=never``) spellings
# by :func:`_strip_approval_sandbox_flags`.
_CODEX_APPROVAL_SANDBOX_FLAGS = frozenset({"--sandbox", "-s", "--ask-for-approval", "-a"})


def _strip_approval_sandbox_flags(codex_args: tuple[str, ...]) -> list[str]:
    """
    Drop granular approval/sandbox flags (and values) when bypass is on.

    Removes every flag in :data:`_CODEX_APPROVAL_SANDBOX_FLAGS` —
    ``--ask-for-approval`` / ``-a`` (which codex *rejects* alongside the
    bypass flag) and ``--sandbox`` / ``-s`` (harmless, dropped for hygiene).
    Both CLI spellings of each are handled:

    - ``--sandbox=read-only`` (single ``--flag=value`` token) is dropped
      whole.
    - ``--sandbox read-only`` (separate flag + value) drops the flag and
      its following value — but ONLY when that next token is actually a
      value (it does not itself start with ``-``). A following
      ``--something`` is a separate flag, not this flag's value, so it is
      left in place (e.g. ``("--sandbox", "--model", "gpt")`` keeps
      ``"--model", "gpt"``). A trailing flag at end-of-list is dropped
      cleanly with no value to consume.

    Any already-present bypass flag is also dropped so the caller can
    re-add a single canonical copy. Unrelated args (model, config
    overrides, ...) pass through untouched.

    :param codex_args: Raw Codex CLI args, e.g.
        ``("--sandbox", "read-only", "--model", "gpt-5.4-mini")``.
    :returns: ``codex_args`` with the conflicting flags removed, e.g.
        ``["--model", "gpt-5.4-mini"]``.
    """
    codex_args = tuple(canonical_codex_launch_args(codex_args))
    cleaned: list[str] = []
    i = 0
    n = len(codex_args)
    while i < n:
        arg = codex_args[i]
        if arg == "--":
            cleaned.extend(codex_args[i:])
            break
        if arg in _CODEX_APPROVAL_SANDBOX_FLAGS:
            # ``--flag value``: drop the flag, and consume the NEXT token as
            # its value ONLY when that token is a real value — it exists and
            # does not itself start with ``-`` (a leading ``-`` marks a
            # separate flag, e.g. ``("--sandbox", "--model", "gpt")`` keeps
            # ``--model``; a trailing flag at end-of-list consumes nothing).
            if i + 1 < n and not codex_args[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
            continue
        if any(arg.startswith(f"{flag}=") for flag in _CODEX_APPROVAL_SANDBOX_FLAGS):
            # ``--flag=value`` single token: drop it whole, consume nothing.
            i += 1
            continue
        if arg in {_CODEX_BYPASS_SANDBOX_FLAG, "--approve-for-me"}:
            # Drop any pre-existing bypass flag; a single canonical copy is
            # re-added by the caller so it is never duplicated.
            i += 1
            continue
        cleaned.append(arg)
        i += 1
    return cleaned


def _strip_codex_resume_permission_args(codex_args: tuple[str, ...]) -> list[str]:
    """Omit permissions configured on the app-server at startup or thread/resume."""
    args = _strip_approval_sandbox_flags(codex_args)
    cleaned: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            cleaned.extend(args[index:])
            break
        if arg == "--add-dir":
            index += 2
            continue
        assignment: str | None = None
        width = 1
        if arg in {"-c", "--config"} and index + 1 < len(args):
            assignment = args[index + 1]
            width = 2
        elif arg.startswith(("-c=", "--config=")):
            assignment = arg.split("=", 1)[1]
        if assignment is not None:
            key, separator, raw_value = assignment.partition("=")
            # Leave unsupported settings for Codex to validate, rather than
            # silently dropping a policy that preload does not apply.
            if separator and _set_codex_resume_config_param({}, key, raw_value):
                index += width
                continue
        cleaned.append(arg)
        index += 1
    return cleaned


def codex_remote_resume_omits_permission_args(
    codex_cli_version: tuple[int, int, int] | None,
) -> bool:
    """Whether remote resume needs a retained preload instead of permission flags."""
    return (
        codex_cli_version is None
        or codex_cli_version >= _MIN_REMOTE_RESUME_PERMISSION_GUARD_CODEX_VERSION
    )


def build_codex_remote_args(
    *,
    codex_args: tuple[str, ...],
    thread_id: str | None,
    remote_url: str,
    config_overrides: tuple[str, ...] = (),
    codex_cli_version: tuple[int, int, int] | None = None,
    bypass_sandbox: bool = False,
    bypass_hook_trust: bool = False,
    configured_codex_args: tuple[str, ...] = (),
) -> list[str]:
    """
    Build Codex CLI args for an app-server-backed TUI session.

    The TUI attaches to an already-running Codex app-server over its
    ``--remote`` transport so the terminal, the chat forwarder, and the
    web-UI message bridge all drive the same thread. The transport is
    passed verbatim so callers can attach over either a Unix socket
    (``"unix://PATH"``, the local CLI path) or a loopback TCP websocket
    (``"ws://IP:PORT"``, the host-spawned runner path — see
    :class:`CodexNativeAppServer` ``listen_url``).

    The ``config_overrides`` are the same ``-c key=value`` provider/model
    overrides the app-server is launched with. The ``--remote`` TUI is a
    *separate* process that loads its own config from ``CODEX_HOME`` and
    does NOT inherit the app-server's ``-c`` flags; without them it falls
    back to the built-in OpenAI provider, whose ``requires_openai_auth``
    is ``true``, so the TUI renders the first-run "Sign in with ChatGPT"
    onboarding screen and never creates a thread. On a host-spawned
    (web-UI-driven) session there is nobody at the terminal to dismiss
    that screen, so ``wait_for_thread_started`` times out and the session
    hangs in ``running`` with no response. Passing the provider overrides
    through makes the TUI resolve the Omnigent provider
    (``requires_openai_auth = false``), skip onboarding, and start the
    thread immediately. Codex global ``-c`` flags must precede the
    ``resume`` subcommand, so they are emitted first.

    :param codex_args: Raw Codex CLI args that precede the attach flags,
        e.g. ``("--model", "gpt-5.4-mini")``. Empty when the thread's own
        settings already cover everything. A positional launch prompt is
        forwarded only for a fresh thread; a resume drops it so the thread
        does not receive the first start's prompt again.
    :param thread_id: Codex thread id to resume, e.g. ``"thread_abc123"``.
        ``None`` starts a fresh remote Codex TUI thread instead of
        resuming an existing one. On Codex 0.154+, omit terminal permission
        args; app-server startup and preload still configure the thread.
    :param remote_url: App-server endpoint the TUI attaches to, e.g.
        ``"unix:///home/user/.omnigent/codex-native/x/app-server.sock"``
        or ``"ws://127.0.0.1:9876"``.
    :param config_overrides: Codex ``-c`` config override values to apply
        to the TUI, e.g.
        ``('model="databricks-gpt-5-5"', 'model_provider="omnigent_databricks"')``.
        Each is emitted as a ``-c <value>`` global flag. Empty for a
        plain Codex-login launch that needs no provider routing.
    :param codex_cli_version: Probed CLI version of the Codex the TUI runs. Before 0.154,
        preserve permission flags because a remote TUI can reapply its own
        defaults on attach. ``None`` uses the 0.154+ compatible arguments.
    :param bypass_sandbox: When ``True`` for a fresh thread or a pre-0.154
        resume, emit a single
        ``--dangerously-bypass-approvals-and-sandbox`` flag and strip any
        conflicting ``--sandbox`` / ``--ask-for-approval`` pairs from
        *codex_args* (codex aborts at startup if the bypass flag is
        combined with either). DANGEROUS: this disables both the approval
        prompts and the command sandbox; it is gated behind an explicit,
        typed-confirmation opt-in in the web UI. Default ``False`` keeps
        the granular flags untouched. On Codex 0.154+, resumed terminals
        omit these flags and use the existing preload path. See issue #657.
    :param bypass_hook_trust: When ``True``, emit
        ``--dangerously-bypass-hook-trust`` so the TUI runs all enabled
        hooks without the interactive "Hooks need review" trust prompt.
        Intended for runner-owned headless sessions where the private
        ``CODEX_HOME`` is provisioned by Omnigent and there is no terminal
        user to answer the prompt. Default ``False`` for interactive
        ``omnigent codex`` sessions where the user faces the terminal and
        can accept hooks normally.
    :param configured_codex_args: Codex args from the harness config that
        lead the argv verbatim, e.g. ``("--sandbox", "danger-full-access")``.
        A resume that omits permission args strips them from these too.
    :returns: Codex argv tail after the executable.
    """
    # The runner owns the app-server and the TUI ``--remote`` attach it appends
    # below; reject caller pass-through args that would re-select or re-attach
    # that transport (e.g. ``codex app-server … --remote``, which clap rejects).
    reject_reserved_codex_transport_args(codex_args)
    if thread_id is not None:
        # Codex submits a positional ahead of ``resume`` as a new prompt to the
        # resumed thread; the persisted launch prompt was meant for the first start.
        codex_args = tuple(without_codex_positional_prompt(codex_args))
    override_args: list[str] = []
    for override in config_overrides:
        if override.lstrip().startswith("model_providers."):
            raise ValueError(
                "Codex remote provider definitions must be materialized in CODEX_HOME"
            )
        override_args.extend(["-c", override])
    if bypass_sandbox:
        # Strip the conflicting granular flags, then prepend one canonical
        # bypass flag (a global flag, so it precedes any ``resume``).
        passthrough = [_CODEX_BYPASS_SANDBOX_FLAG, *_strip_approval_sandbox_flags(codex_args)]
    else:
        passthrough = normalize_codex_permission_launch_args(codex_args)
    passthrough = without_codex_config_profile(passthrough)
    if bypass_hook_trust:
        passthrough = [_CODEX_BYPASS_HOOK_TRUST_FLAG, *passthrough]
    if thread_id is None:
        # Codex refuses --add-dir with --remote; app-server startup writes
        # those roots into the private config (see CodexNativeAppServer.start).
        return [
            *configured_codex_args,
            *override_args,
            *without_codex_add_dirs(passthrough),
            "--remote",
            remote_url,
        ]
    if not codex_remote_resume_omits_permission_args(codex_cli_version):
        return [
            *configured_codex_args,
            *override_args,
            *passthrough,
            "resume",
            "--remote",
            remote_url,
            thread_id,
        ]
    # Codex rejects explicit permission overrides on remote resume, even
    # when they match the app-server policy. config_overrides went to server
    # startup; codex_args went to preload's thread/resume call.
    resume_args = _strip_codex_resume_permission_args(
        (*configured_codex_args, *override_args, *passthrough)
    )
    return [*resume_args, "resume", "--remote", remote_url, thread_id]


def _terminate_process_tree(process: asyncio.subprocess.Process) -> None:
    """
    Send SIGTERM to a subprocess process group when possible.

    :param process: Subprocess handle to terminate.
    :returns: None.
    """
    _proc.terminate_tree(process)


def _process_group_id(process: asyncio.subprocess.Process) -> int:
    """
    Return the child process group id used for crash-safe reaping.

    :param process: Subprocess handle.
    :returns: Process group id, falling back to pid on non-POSIX hosts.
    """
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            return os.getpgid(process.pid)
    return process.pid


def _codex_child_group_leaders(
    root_pid: int, listen_url: str
) -> tuple[set[int], list[psutil.Process]] | None:
    """
    Find the children codex runs as process-group leaders: its stdio MCP servers.

    The codex processes are the launched process and any descendant still carrying
    *listen_url* (a wrapper such as the npm shim re-launches the native binary).

    :param root_pid: The launched app-server process id.
    :param listen_url: The app-server's ``--listen`` argument.
    :returns: Codex pids and the group leaders they parent, or ``None`` without
        process groups.
    """
    if not IS_POSIX:
        return None
    root = psutil.Process(root_pid)
    descendants = root.children(recursive=True)
    codex_pids = {root.pid}
    for process in descendants:
        with contextlib.suppress(psutil.Error):
            if listen_url in process.cmdline():
                codex_pids.add(process.pid)
    protected = {os.getpgid(root_pid), os.getpgrp(), os.getpgid(os.getppid())}
    leaders = []
    for process in descendants:
        with contextlib.suppress(psutil.Error, OSError):
            pgid = os.getpgid(process.pid)
            if (
                process.pid not in codex_pids
                and pgid == process.pid
                and pgid not in protected
                and process.ppid() in codex_pids
            ):
                leaders.append(process)
    return codex_pids, leaders


def _signal_codex_child_group(leader: psutil.Process, codex_pids: set[int]) -> bool:
    """
    SIGTERM *leader*'s group if it is still the same process and still codex's child.

    :returns: Whether the signal was sent.
    """
    try:
        if (
            not leader.is_running()
            or leader.ppid() not in codex_pids
            or os.getpgid(leader.pid) != leader.pid
        ):
            return False
        os.killpg(leader.pid, signal.SIGTERM)
    except (psutil.Error, OSError):
        return False
    return True


async def _call_in_daemon_thread[Result](call: Callable[[], Result], *, timeout: float) -> Result:
    """
    Run *call* on a daemon thread and await it for at most *timeout* seconds.

    Unlike the default executor, an overrunning daemon thread cannot hold up the
    runner's shutdown; its late result is dropped.

    :raises TimeoutError: If *call* has not finished in time.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Result] = loop.create_future()

    def _deliver(result: Result | None, error: BaseException | None) -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(cast("Result", result))

    def _run() -> None:
        result: Result | None = None
        error: BaseException | None = None
        try:
            result = call()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the awaiting side.
            error = exc
        with contextlib.suppress(RuntimeError):  # the loop already closed
            loop.call_soon_threadsafe(_deliver, result, error)

    threading.Thread(target=_run, name="codex-mcp-prestop", daemon=True).start()
    return await asyncio.wait_for(future, timeout)


async def _stop_codex_mcp_servers(root_pid: int, listen_url: str) -> None:
    """
    Stop codex's stdio MCP servers and wait, bounded, until codex has reaped them.

    Codex's own shutdown signals these groups, then waits out a 2 s grace while the
    exited child is unreaped. A server that exits first is reaped on codex's normal
    path, so the SIGTERM that follows ends codex promptly. Logs one line per close
    with the path taken, so a slow close can be attributed.

    :param root_pid: The launched app-server process id.
    :param listen_url: The app-server's ``--listen`` argument.
    """
    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + _MCP_PRESTOP_TIMEOUT_SECONDS
    try:
        found = await _call_in_daemon_thread(
            lambda: _codex_child_group_leaders(root_pid, listen_url),
            timeout=_MCP_PRESTOP_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        _logger.info(
            "Codex MCP pre-stop timed out finding process groups after %.2fs",
            loop.time() - started,
        )
        return
    except Exception:  # discovery is best effort; close() still signals codex
        _logger.debug("Codex MCP pre-stop could not list process groups", exc_info=True)
        found = None
    if found is None:
        _logger.info("Codex MCP pre-stop skipped: process groups unavailable")
        return
    discovered = loop.time()
    if discovered >= deadline:
        _logger.info(
            "Codex MCP pre-stop skipped: discovery used the whole budget (%.2fs)",
            discovered - started,
        )
        return
    codex_pids, leaders = found
    stopped = [leader for leader in leaders if _signal_codex_child_group(leader, codex_pids)]
    while running := [leader for leader in stopped if leader.is_running()]:
        if loop.time() >= deadline:
            _logger.info(
                "Codex MCP pre-stop timed out after %.2fs (discovery %.2fs): codex reaped "
                "%d of %d group(s); closing codex without it",
                loop.time() - started,
                discovered - started,
                len(stopped) - len(running),
                len(stopped),
            )
            return
        await asyncio.sleep(_MCP_PRESTOP_POLL_SECONDS)
    _logger.info(
        "Codex MCP pre-stop reaped %d group(s) in %.2fs (discovery %.2fs) before SIGTERM",
        len(stopped),
        loop.time() - started,
        discovered - started,
    )


def _kill_process_tree(process: asyncio.subprocess.Process) -> None:
    """
    Send SIGKILL to a subprocess process group when possible.

    :param process: Subprocess handle to kill.
    :returns: None.
    """
    _proc.kill_tree(process)

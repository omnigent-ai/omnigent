"""Native Claude Code terminal wrapper for the Omnigent CLI.

The wrapper deliberately treats Claude Code as a terminal-first
program. It creates or binds an Omnigent session, launches ``claude``
through the existing runner terminal resource API, then attaches the
local TTY to the existing terminal WebSocket protocol.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import importlib.resources
import io
import json
import logging
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid

from omnigent.llms.adapters._content import redact_binary_payloads
from omnigent.runtime.tool_result_replay import (
    blocks_from_parsed_list,
    image_payloads_in_blocks,
    sanitize_replayed_image_blocks,
    strip_unparseable_image_output,
    tool_result_content_blocks,
)
from omnigent.util.http_retry import retry_wait_seconds
from omnigent.util.json_types import JsonObject as _JsonObject

# termios/tty are POSIX-only and drive the native (tmux/PTY) Claude terminal,
# which is disabled on Windows. Guard the import so static checking keeps the
# POSIX path typed without making module import crash the CLI on Windows.
if sys.platform != "win32":
    import termios
    import tty
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from tempfile import TemporaryDirectory
from types import FrameType
from typing import TYPE_CHECKING, Any, Protocol, TextIO, TypeAlias, cast
from urllib.parse import urlparse

if TYPE_CHECKING:
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.styles import Style

    from omnigent.models.databricks_model_discovery import DatabricksClaudeCatalog
    from omnigent.onboarding.provider_config import ProviderEntry
    from omnigent.spec.types import AgentSpec

import click
import httpx
import yaml
from omnigent_client._http import is_loopback_url
from websockets.exceptions import ConnectionClosed, ConnectionClosedError, WebSocketException
from websockets.frames import Close

from omnigent._runner_startup import RunnerStartupProgress, runner_startup_progress
from omnigent._startup_events import record_startup_event
from omnigent._startup_profile import StartupProfiler
from omnigent._terminal_picker_theme import (
    PICKER_ACCENT as _PICKER_ACCENT,
)
from omnigent._terminal_picker_theme import (
    PICKER_MUTED as _PICKER_MUTED,
)
from omnigent._wrapper_labels import (
    CLAUDE_NATIVE_WRAPPER_VALUE as _WRAPPER_LABEL_VALUE,
)
from omnigent._wrapper_labels import (
    WRAPPER_LABEL_KEY as _WRAPPER_LABEL_KEY,
)
from omnigent.claude_launcher import resolve_claude_launch
from omnigent.cli_invocation import cli_invocation
from omnigent.conversation_browser import conversation_url, open_conversation_link_if_enabled
from omnigent.databricks_ai_gateway import (
    CLAUDE_CODE_AGENT,
    is_databricks_ai_gateway_url,
    is_ug_route,
    with_gateway_attribution_lines,
)
from omnigent.entities.conversation import external_item_id
from omnigent.entities.session_resources import terminal_resource_id
from omnigent.harnesses.claude_native.bridge import (
    BRIDGE_ID_LABEL_KEY,
    RESUME_COPY_MARKER_SUFFIX,
    ClaudeNativeHookInterpreterMismatchError,
    ProjectMcpApprovalError,
    approve_project_mcp_servers,
    augment_claude_args,
    bridge_dir_for_bridge_id,
    claude_terminal_relay_env,
    clear_resume_cost_baseline,
    decline_project_mcp_servers_in_settings,
    env_wrapper_hides_launch_cwd,
    escape_name_for_display,
    open_transcript,
    open_transcript_directory,
    prepare_bridge_dir,
    project_mcp_declined_warning,
    read_active_session_id,
    record_resume_cost_baseline,
    resolve_launch_effort_level,
    sandboxed_transcript_root,
    url_component,
    validate_claude_hook_interpreter_compatibility,
)
from omnigent.harnesses.claude_native.forwarder import (
    reset_transcript_forward_state,
    supervise_forwarder,
)
from omnigent.harnesses.claude_native.state import (
    read_launch_state,
    redirect_launch_state,
    write_launch_state,
)
from omnigent.harnesses.claude_native.status_file import (
    find_background_holder,
    session_has_live_process,
)
from omnigent.host import local_server
from omnigent.host.daemon_launch import (
    daemon_poll_intervals,
    error_text,
    launch_or_reuse_daemon_runner,
    open_daemon_client,
    wait_for_host_online,
    wait_for_runner_online,
)
from omnigent.host.harness_startup import env_wrapper_chdir, env_wrapper_environment
from omnigent.inner import _proc
from omnigent.inner._subprocess_lifecycle import (
    await_cleanup_task,
    close_subprocess_transport,
    terminate_direct_subprocess,
)
from omnigent.models import model_catalog
from omnigent.models.claude_model_vocabulary import (
    ALIAS_MODEL_ENV_VARS,
    CUSTOM_MODEL_OPTION_ENV_VAR,
    CUSTOM_MODEL_OPTION_NAME_ENV_VAR,
    LEGACY_CUSTOM_SLOT_ROW_ID,
    claude_model_alias,
    served_canonical_overrides,
)
from omnigent.native._native_resume_backup import keep_original_resume_transcript
from omnigent.native._native_resume_hint import echo_native_resume_hint
from omnigent.native.native_coding_agents import native_shell_terminal_spec
from omnigent.native.native_terminal import (
    DAEMON_HOST_ONLINE_TIMEOUT_S as _DAEMON_HOST_ONLINE_TIMEOUT_S,
)
from omnigent.native.native_terminal import (
    DAEMON_RUNNER_ONLINE_TIMEOUT_S as _DAEMON_RUNNER_ONLINE_TIMEOUT_S,
)
from omnigent.native.native_terminal import (
    DAEMON_TERMINAL_READY_TIMEOUT_S as _DAEMON_TERMINAL_READY_TIMEOUT_S,
)
from omnigent.native.native_terminal import (
    bind_session_runner as _bind_session_runner,
)
from omnigent.native.native_terminal import file_in_launch_project, post_initial_prompt
from omnigent.native.native_terminal import (
    normalize_extra_args as _normalize_extra_args,
)
from omnigent.native.native_terminal import (
    request_with_429_retry as _request_with_429_retry,
)
from omnigent.native.native_terminal import (
    terminal_attach_url as _attach_url,
)
from omnigent.process_logging import log_info_once
from omnigent.terminals.ws_common import (
    WS_CLOSE_TERMINAL_DETACHED,
    WS_CLOSE_TERMINAL_NOT_FOUND,
)

_logger = logging.getLogger(__name__)

_TermiosAttrs: TypeAlias = list[int | list[bytes | int]]
_SignalHandler: TypeAlias = (
    Callable[[int, FrameType | None], object] | int | signal.Handlers | None
)


class _WebSocketClient(Protocol):
    """WebSocket operations used by the native terminal bridge."""

    @property
    def close_code(self) -> int | None: ...

    @property
    def close_reason(self) -> str | None: ...

    def __aiter__(self) -> AsyncIterator[str | bytes]: ...

    async def close(self, code: int = 1000, reason: str = "") -> None: ...

    async def send(self, message: str | bytes) -> None: ...


class _TerminalAttach(Protocol):
    """Async terminal attach callable shared by native wrappers."""

    def __call__(
        self,
        attach_url: str,
        *,
        headers: dict[str, str],
        terminal_gone_probe: Callable[[], Awaitable[bool]] | None = None,
    ) -> Awaitable[bool]: ...


_AGENT_NAME = "claude-native-ui"
_DEFAULT_CLAUDE_COMMAND = "claude"
_CLAUDE_TERMINAL_SCROLLBACK_LINES = 100_000
_TERMINAL_NAME = "claude"
_TERMINAL_SESSION_KEY = "main"
_UCODE_CLAUDE_AGENT_NAME = "claude"
_ANTHROPIC_BASE_URL_ENV = "ANTHROPIC_BASE_URL"
_ANTHROPIC_MODEL_ENV = "ANTHROPIC_MODEL"
_ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
_ANTHROPIC_AUTH_TOKEN_ENV = "ANTHROPIC_AUTH_TOKEN"
_ANTHROPIC_BEDROCK_BASE_URL_ENV = "ANTHROPIC_BEDROCK_BASE_URL"
_AWS_BEARER_TOKEN_BEDROCK_ENV = "AWS_BEARER_TOKEN_BEDROCK"
_CLAUDE_CODE_USE_BEDROCK_ENV = "CLAUDE_CODE_USE_BEDROCK"
# Bedrock mode reads the token from the env (not an apiKeyHelper), so a
# provider ``auth_command`` is resolved to a concrete token at launch.
_BEDROCK_AUTH_COMMAND_TIMEOUT_S = 15.0
_CLAUDE_CODE_NESTED_SESSION_ENV = "CLAUDECODE"
_CLAUDE_CODE_API_KEY_HELPER_TTL_ENV = "CLAUDE_CODE_API_KEY_HELPER_TTL_MS"
_CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS_ENV = "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"
_CLAUDE_CODE_USE_GATEWAY_ENV = "CLAUDE_CODE_USE_GATEWAY"
#: Kill-switch for Claude Code's server-side advisor tool, which runs only when the
#: user sets an advisor model in their own Claude settings.
_CLAUDE_CODE_DISABLE_ADVISOR_TOOL_ENV = "CLAUDE_CODE_DISABLE_ADVISOR_TOOL"
#: Kill-switch Claude Code treats as covering nonessential startup traffic;
#: the probe strips it so speed knobs never mask harness output.
_CLAUDE_NONESSENTIAL_TRAFFIC_ENV = "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"
#: Starting page size for the cold-resume history fetch. On a 5xx the fetch
#: halves the page size down to the floor before giving up — a deployed
#: backend can choke on one oversized page of a big conversation while the
#: same rows page fine at smaller sizes.
_CLAUDE_RESUME_ITEMS_PAGE_LIMIT = 1000
_CLAUDE_RESUME_ITEMS_PAGE_LIMIT_FLOOR = 100
# Configured launchers may bootstrap credentials and settings before Claude starts.
_CLAUDE_MODEL_PROBE_TIMEOUT_S = 60.0
#: Per-phase (connect/read/write) cap on the ambient gateway's model-listing
#: request; a phase that does not finish in time leaves the CLI's rows in place.
_AMBIENT_GATEWAY_LISTING_TIMEOUT_S = 10.0
#: Wall-clock cap for the per-alias resolution fan-out as a whole; aliases
#: still unresolved when it expires keep their bare rows (the cache's
#: revalidation retries them later). Allow one full probe wave, including
#: configured-launcher bootstrap, while concurrency bounds process fan-out.
_CLAUDE_ALIAS_RESOLUTION_BUDGET_S = _CLAUDE_MODEL_PROBE_TIMEOUT_S
_CLAUDE_ALIAS_RESOLUTION_CONCURRENCY = 12
_CLAUDE_CODE_ENABLE_TOOL_SEARCH_ENV = "ENABLE_TOOL_SEARCH"
_CLAUDE_CODE_CUSTOM_HEADERS_ENV = "ANTHROPIC_CUSTOM_HEADERS"
# Claude Code forwards the ANTHROPIC_CUSTOM_HEADERS value verbatim as
# request headers. The Databricks Unity Gateway only serves Claude requests
# in coding-agent mode when this header is present.
_DATABRICKS_CODING_AGENT_HEADER = "x-databricks-use-coding-agent-mode: true"
# Claude Code's agent view (the session list opened by `claude agents`, the
# left-arrow shortcut on an empty prompt, or /background) lets the user hop to
# other sessions inside the TUI.  Omnigent owns session switching in its own
# UI, so a wrapped terminal must stay pinned to the one session the UI thinks
# it is showing.
_CLAUDE_CODE_DISABLE_AGENT_VIEW_ENV = "CLAUDE_CODE_DISABLE_AGENT_VIEW"
# Claude Code's in-TUI feedback surveys ("How is Claude doing this session?",
# the memory-recollection rating, the transcript-sharing follow-up) render
# only in the pane, so a web-driven session shows an unanswerable prompt —
# often with nobody attached to the terminal at all.
_CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY_ENV = "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY"
# Gateway catalogs can reject Claude's canonical refusal fallback.
# Keep the original model and refusal instead of switching to an unservable id.
_CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK_ENV = "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK"
# Claude Code sources this script before every Bash command. The pane's
# TMUX/TMUX_PANE point at Omnigent's private tmux server, so without the scrub a
# tool's `tmux kill-session` or `kill-server` ends Claude itself.
_CLAUDE_CODE_ENV_FILE_ENV = "CLAUDE_ENV_FILE"
_CLAUDE_TOOL_ENV_SCRIPT = "claude_tool_env.sh"
# Claude Code waits 10 minutes by default for response headers, so a request
# whose connection died silently (e.g. across host sleep) stalls the turn.
_CLAUDE_CODE_API_TIMEOUT_ENV = "API_TIMEOUT_MS"
_CLAUDE_CODE_AUTO_COMPACT_WINDOW_ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
# Claude Code env vars that pin each model-tier alias to a provider-specific
# model ID.  When set, the /model picker shows these IDs as options rather
# than normalising to canonical Anthropic names (which the Databricks gateway
# rejects).  See https://code.claude.com/docs/en/model-config#override-model-ids-per-version
_ANTHROPIC_DEFAULT_FABLE_MODEL_ENV = "ANTHROPIC_DEFAULT_FABLE_MODEL"
_ANTHROPIC_DEFAULT_OPUS_MODEL_ENV = "ANTHROPIC_DEFAULT_OPUS_MODEL"
_ANTHROPIC_DEFAULT_SONNET_MODEL_ENV = "ANTHROPIC_DEFAULT_SONNET_MODEL"
_ANTHROPIC_DEFAULT_HAIKU_MODEL_ENV = "ANTHROPIC_DEFAULT_HAIKU_MODEL"
_UCODE_CLAUDE_TIER_TO_ENV: dict[str, str] = {
    "fable": _ANTHROPIC_DEFAULT_FABLE_MODEL_ENV,
    "opus": _ANTHROPIC_DEFAULT_OPUS_MODEL_ENV,
    "sonnet": _ANTHROPIC_DEFAULT_SONNET_MODEL_ENV,
    "haiku": _ANTHROPIC_DEFAULT_HAIKU_MODEL_ENV,
}
# The 4 family aliases above pin one model ID each. Claude Code has exactly
# one more independently-selectable /model picker slot beyond those
# families — ANTHROPIC_CUSTOM_MODEL_OPTION — used here to surface Sonnet 5
# as an opt-in *alongside* the "sonnet" alias, which stays pinned to the
# workspace's existing default Sonnet (4.6). This keeps the default Sonnet
# unchanged and adds the newer generation as a separate, explicit choice.
# See https://code.claude.com/docs/en/model-config#custom-model-options
_ANTHROPIC_CUSTOM_MODEL_OPTION_ENV = CUSTOM_MODEL_OPTION_ENV_VAR
_ANTHROPIC_CUSTOM_MODEL_OPTION_NAME_ENV = CUSTOM_MODEL_OPTION_NAME_ENV_VAR
_UCODE_CLAUDE_CUSTOM_TIER = LEGACY_CUSTOM_SLOT_ROW_ID
_UCODE_CLAUDE_CUSTOM_TIER_LABEL = "Sonnet 5"
_DEFAULT_UCODE_AUTH_REFRESH_INTERVAL_MS = 900_000
#: How old a live Databricks Claude discovery (a token plus two model listings) the
#: pre-launch picker accepts. It re-resolves every ~15 s, and model services
#: change rarely; launches keep discovering live.
PRELAUNCH_LIVE_DISCOVERY_MAX_AGE_S = 300.0
#: The latest live discovery per (profile, workspace URL), with its monotonic time.
_live_claude_discovery: dict[tuple[str, str], tuple[float, DatabricksClaudeCatalog]] = {}
_FAILED_LIVE_DISCOVERY_HOLD_S = 60.0
# Two 10 s listings, a 30 s auth allowance, and scheduling margin.
_LIVE_DISCOVERY_WAIT_TIMEOUT_S = 55.0
_LIVE_DISCOVERY_ABANDON_AFTER_S = 60.0


@dataclass
class _ClaudeDiscoveryAttempt:
    workspace_url: str
    started_at: float
    result: Future[DatabricksClaudeCatalog] = field(default_factory=Future)
    retry_after: float = 0.0


# One attempt per profile, shared by concurrent resolves and retained on failure.
_live_claude_discovery_attempts: dict[str, _ClaudeDiscoveryAttempt] = {}
_live_claude_discovery_lock = threading.Lock()
#: Oldest live discovery the current resolution may reuse; ``0`` always discovers.
_live_discovery_max_age_s: ContextVar[float] = ContextVar(
    "omnigent_live_claude_discovery_max_age_s", default=0.0
)
_SESSION_LABELS = {
    "omnigent.ui": "terminal",
    _WRAPPER_LABEL_KEY: _WRAPPER_LABEL_VALUE,
}
_CLAUDE_PROJECTS_DIR = Path.home() / ".claude" / "projects"
# Test override for the managed-settings chain. ``None`` means "use the ambient
# detector's chain" — the single canonical definition (``ambient`` owns both the
# path list and the parser). Binding a *copy* here would create a second source
# of host state that a test fixture could neutralize independently of the other,
# so both readers below resolve through ``_managed_settings_paths`` at call time.
_CLAUDE_CODE_MANAGED_SETTINGS_PATHS: tuple[Path, ...] | None = None


def _managed_settings_paths() -> tuple[Path, ...]:
    """The Claude Code managed-settings chain to read (ambient's, or a test override)."""
    override = _CLAUDE_CODE_MANAGED_SETTINGS_PATHS
    if override is not None:
        return override
    from omnigent.onboarding.ambient import CLAUDE_CODE_MANAGED_SETTINGS_PATHS

    return CLAUDE_CODE_MANAGED_SETTINGS_PATHS


_CLAUDE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
# Transcript record Claude Code restores a resumed session's running cost from.
_CLAUDE_COST_STATE_RECORD_TYPE = "cost-state"
_RESUME_ACTION_SWITCH = "switch"
_RESUME_ACTION_MOVE = "move"
_RESUME_ACTION_LEAVE = "leave"

# Capped exponential backoff for the attach-WS reconnect loop.
_ATTACH_INITIAL_RECONNECT_DELAY_S = 0.5
_ATTACH_MAX_RECONNECT_DELAY_S = 5.0
# A 1013 ("try again later") close, sent while the session's runner isn't connected, backs off
# to this cap instead, so a CLI left open against an offline runner doesn't redial for hours.
_ATTACH_MAX_UNAVAILABLE_RECONNECT_DELAY_S = 60.0
# An attach that stayed up this long was healthy, so a later failure starts the backoff over.
_ATTACH_HEALTHY_S = 10.0
_WS_CLOSE_TRY_AGAIN_LATER = 1013
_CLAUDE_ATTACH_WS_CLOSE_TIMEOUT_S = 0.25
_DIRECT_TMUX_ATTACH_TERMINATE_TIMEOUT_S = 5.0
_DIRECT_TMUX_ATTACH_KILL_TIMEOUT_S = 1.0
_CLAUDE_TERMINAL_GONE_WATCH_INTERVAL_S = 2.0
_CLAUDE_TERMINAL_GONE_WATCH_HTTP_TIMEOUT_S = 1.0
_CLAUDE_STARTUP_PROFILE_ENV_VAR = "OMNIGENT_CLAUDE_STARTUP_PROFILE"


@dataclass(frozen=True)
class _ResumeWorkspaceActionOption:
    """
    One selectable action in the cwd-mismatch prompt.

    :param action: Stable action value returned to the caller, e.g.
        ``"switch"``.
    :param label: User-facing action label, e.g.
        ``"Switch working directory to /home/me/repo"``.
    """

    action: str
    label: str


@dataclass
class _ResumeWorkspaceActionPickerState:
    """
    Mutable state for the prompt-toolkit workspace action picker.

    :param options: Selectable workspace actions in display order.
    :param selected_index: Zero-based selected option index.
    """

    options: list[_ResumeWorkspaceActionOption]
    selected_index: int = 0

    def move_selection(self, delta: int) -> None:
        """
        Move the selected option up or down.

        :param delta: Signed row delta, e.g. ``1`` for down.
        :returns: None.
        """
        last_index = len(self.options) - 1
        self.selected_index = max(0, min(last_index, self.selected_index + delta))

    def selected_action(self) -> str:
        """
        Return the currently highlighted action.

        :returns: Action value, e.g. ``"move"``.
        """
        return self.options[self.selected_index].action


@dataclass(frozen=True)
class PreparedClaudeTerminal:
    """
    Prepared native Claude terminal attachment details.

    :param session_id: Omnigent session/conversation id.
    :param terminal_id: Terminal resource id to attach.
    :param bridge_dir: Filesystem bridge directory shared with
        Claude hooks/MCP helpers.
    :param reattached: ``True`` when the terminal already existed and
        was reused rather than launched in this invocation. Drives
        teardown ownership: a reattached invocation must not close
        the terminal on exit, because the launcher that originally
        created it owns its lifecycle.
    :param cold_resumed: ``True`` when we launched a fresh terminal
        against an existing Omnigent session (i.e. ``--resume <conv>`` with
        no live terminal). The forwarder must seek to the current
        transcript end in this case — when ``--resume <claude_sid>``
        is injected into the launch args, Claude reopens the prior
        JSONL transcript, and re-reading it from offset 0 would
        re-post every prior turn to AP. There is no server-side dedup:
        seeking to the end (plus the forwarder's persisted byte offset
        on subsequent ticks) is the only thing keeping old turns from
        being re-posted as new messages. ``cold_resumed`` is
        *independent* of ``reattached``: cold resume creates a new
        terminal (we own teardown) but the forwarder still needs the
        skip-existing behavior.
    :param tmux_socket: Runner tmux server socket path when the
        terminal exposed one and it is reachable from this process,
        e.g. ``Path("/tmp/omnigent-501/.../tmux.sock")``. ``None``
        when the runner did not advertise a socket. Drives the
        same-machine direct ``tmux attach`` fast path; a remote
        runner's socket won't exist locally, so the attach falls back
        to the WebSocket terminal bridge.
    :param tmux_target: tmux ``-t`` target for the terminal pane,
        e.g. ``"main"``. ``None`` when unavailable. Paired with
        ``tmux_socket`` for the direct attach.
    """

    session_id: str
    terminal_id: str
    bridge_dir: Path
    reattached: bool
    cold_resumed: bool = False
    tmux_socket: Path | None = None
    tmux_target: str | None = None


@dataclass(frozen=True)
class ClaudeNativeUcodeConfig:
    """
    Ucode-derived Claude Code launch configuration.

    :param env: Allowlisted environment variables for the ``claude``
        terminal process, e.g. ``{"ANTHROPIC_BASE_URL":
        "https://example.databricks.com/ai-gateway/anthropic"}``.
    :param api_key_helper: Claude Code ``apiKeyHelper`` command from
        ucode state, e.g. ``"databricks auth token --host
        https://example.databricks.com ..."``. ``None`` writes no
        ``apiKeyHelper`` (the Bedrock path delivers its credential via
        ``AWS_BEARER_TOKEN_BEDROCK`` instead; Claude Code ignores
        ``apiKeyHelper`` once ``CLAUDE_CODE_USE_BEDROCK=1``).
    :param model: Optional model id from ucode state, e.g.
        ``"databricks-claude-opus-4-7"``.
    :param routable_models: Every Claude id this endpoint serves, newest
        first, e.g. ``("databricks-claude-opus-5",
        "databricks-claude-opus-4-8")``. A superset of the aliases in
        ``env``, which only pin the newest of each family: an older
        generation is still launchable (``--model`` takes an exact id),
        so a router may pick it. Empty when the endpoint's catalog was
        not enumerated (cached ucode state, managed settings, a
        non-Databricks provider).
    :param model_overrides: Provider-scoped canonical-to-served rewrites for
        Claude Code's ``modelOverrides`` setting. Consumers treat both sides
        as opaque ids; an empty map means the provider supplied no reliable
        equivalence information.
    :param subscription_auth: Use the selected claude.ai login without inherited
        API keys or bearer tokens. Claude still owns its model configuration.
    :param catalog_stale: Model discovery failed and the provider models are cached.
    :param listing_provider: The endpoint the pre-launch picker may enumerate
        live (a model-catalog :class:`ResolvedModelProvider`), set for
        key/gateway/local anthropic providers. Metadata only — recording it
        does no I/O, so launch/resume stay offline; the catalog build is what
        fetches ``<base>/v1/models``. Excluded from equality/hash: two configs
        that render the same launch env are the same config regardless of how
        the picker discovers ids (mirrors pi's ``PiProviderConfig``).
    """

    env: dict[str, str]
    api_key_helper: str | None = None
    model: str | None = None
    routable_models: tuple[str, ...] = ()
    model_overrides: dict[str, str] = field(default_factory=dict)
    subscription_auth: bool = False
    catalog_stale: bool = False
    listing_provider: model_catalog.ResolvedModelProvider | None = field(
        default=None, compare=False, hash=False
    )

    @property
    def require_model(self) -> bool:
        """Gateway helper routes need an explicit or configured launch model."""
        return (
            self.api_key_helper is not None and self.env.get(_CLAUDE_CODE_USE_GATEWAY_ENV) == "1"
        )


def _serves_canonical_anthropic_ids(claude_config: ClaudeNativeUcodeConfig) -> bool:
    """Whether the config's endpoint accepts canonical Anthropic ids and aliases.

    Bedrock and custom gateways route their own model ids only; the Anthropic
    API (and a config with no endpoint override) resolves family aliases
    natively, so aliases must not be rewritten for it.
    """
    if claude_config.env.get(_ANTHROPIC_BEDROCK_BASE_URL_ENV):
        return False
    base_url = claude_config.env.get(_ANTHROPIC_BASE_URL_ENV)
    if not base_url:
        return True
    host = (urlparse(base_url).hostname or "").lower()
    return host == "anthropic.com" or host.endswith(".anthropic.com")


_AMBIENT_CREDENTIAL_ENV = (
    _ANTHROPIC_AUTH_TOKEN_ENV,
    _ANTHROPIC_API_KEY_ENV,
    _CLAUDE_CODE_CUSTOM_HEADERS_ENV,
)


def _effective_claude_settings_env(
    names: Sequence[str], user_settings: Mapping[str, object] | None
) -> dict[str, str]:
    """Each named variable as Claude Code applies it at launch.

    A value comes from the first of managed settings ``env``, user
    ``settings.json`` ``env`` and the process env that has the name, even when
    that layer sets it to ``""``. Project settings are not read.

    :param names: Variables to resolve, e.g. ``("ANTHROPIC_BASE_URL",)``.
    :param user_settings: Parsed user ``settings.json``, or ``None`` when absent.
    :returns: The non-empty, stripped values; unset or cleared names are omitted.
    """
    from omnigent.onboarding.ambient import read_claude_managed_settings

    layers: list[Mapping[str, object]] = []
    for settings in (read_claude_managed_settings(_managed_settings_paths()), user_settings):
        env = settings.get("env") if settings is not None else None
        layers.append(env if isinstance(env, dict) else {})
    layers.append(os.environ)
    effective: dict[str, str] = {}
    for name in names:
        layer = next((layer for layer in layers if name in layer), {})
        value = str(layer.get(name) or "").strip()
        if value:
            effective[name] = value
    return effective


def _ambient_claude_env() -> dict[str, str]:
    """The endpoint and credential values Claude Code applies with no resolved config.

    Each value follows Claude Code's own precedence
    (:func:`_effective_claude_settings_env`), so discovery asks the gateway
    Claude Code launches against, with the credential it sends there.
    """
    from omnigent.onboarding.ambient import read_claude_user_settings

    names = (_ANTHROPIC_BASE_URL_ENV, *_AMBIENT_CREDENTIAL_ENV)
    effective = _effective_claude_settings_env(names, read_claude_user_settings())
    return {name: effective.get(name, "") for name in names}


def _ambient_claude_base_url() -> str:
    """The ``ANTHROPIC_BASE_URL`` Claude Code applies when no config is resolved."""
    return _ambient_claude_env()[_ANTHROPIC_BASE_URL_ENV]


def _is_non_anthropic_host(base_url: str) -> bool:
    """Whether *base_url* names an endpoint other than Anthropic's own API."""
    if not base_url:
        return False
    host = (urlparse(base_url).hostname or "").lower()
    return host != "anthropic.com" and not host.endswith(".anthropic.com")


def _ambient_env_is_non_anthropic_gateway(configured_base_url: str | None = None) -> bool:
    """Whether Claude Code's effective settings env routes through a gateway.

    The ``claude_config is None`` counterpart to
    :func:`_serves_canonical_anthropic_ids`, except that a gateway host alone
    does not say which ids it routes: a LiteLLM passthrough takes bare
    ``claude-*`` ids, a Databricks Unity Gateway only its own. The catalog asks
    the gateway itself (:func:`_ambient_gateway_rejects_canonical_ids`).

    :param configured_base_url: Optional launch override for the ambient URL;
        managed settings still take precedence.
    """
    if configured_base_url is None:
        return _is_non_anthropic_host(_ambient_claude_base_url())
    managed_base_url, _ = managed_claude_gateway_signal()
    return _is_non_anthropic_host(managed_base_url or configured_base_url)


def _gateway_claude_listing(
    listing_provider: model_catalog.ResolvedModelProvider,
    *,
    transport: httpx.BaseTransport | None = None,
) -> tuple[bool | None, tuple[str, ...]]:
    """Enumerate a gateway's live ``/v1/models`` for Claude servability.

    Mirrors pi's ``_live_family_model_entries`` (#7007): a real anthropic key
    speaks the Anthropic models API; any gateway is read through the
    OpenAI-compatible ``/v1/models``. Case-sensitive on purpose — Claude Code and
    Anthropic ids are lowercase, so a differently-cased id proves nothing about
    the bare ``claude-*`` rows the probe offers.

    :returns: ``(serves_canonical, concrete_ids)``:

        - ``serves_canonical=True`` — the listing reports a bare ``claude-*`` id
          (concrete or a ``claude-*`` / ``*`` wildcard); the endpoint accepts
          canonical Claude ids (a LiteLLM passthrough lists ``claude-*``).
        - ``serves_canonical=False`` — a non-empty listing with no bare
          ``claude-*`` (OpenRouter's ``anthropic/claude-*``); authoritatively
          namespaced.
        - ``serves_canonical=None`` — unreachable, unparseable, or an empty
          listing: undetermined, so the caller fails OPEN (keeps the probe rows)
          rather than blanking the picker on a transient blip.

        ``concrete_ids`` are the literal, non-wildcard ``claude-*`` ids listed.
    """
    from omnigent.onboarding.provider_config import ANTHROPIC_FAMILY, KEY_KIND

    try:
        if listing_provider.kind == KEY_KIND and listing_provider.family == ANTHROPIC_FAMILY:
            listing = model_catalog._fetch_anthropic_listing(listing_provider, transport=transport)
        else:
            # LiteLLM hides wildcard routes (``claude-*``) unless asked; other
            # OpenAI-compatible servers ignore the unknown param.
            listing = model_catalog._fetch_openai_compatible_listing(
                listing_provider,
                transport=transport,
                params={"return_wildcard_routes": "true"},
            )
    except (httpx.HTTPError, OSError, ValueError, subprocess.SubprocessError) as exc:
        # The error text carries the request URL (userinfo, query tokens): log none of it.
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        _logger.debug(
            "claude gateway model listing failed for %s: %s (HTTP status %s)",
            listing_provider.detail or listing_provider.kind,
            type(exc).__name__,
            status,
        )
        return (None, ())
    ids = [entry.id for entry in listing.models]
    if not ids:
        # A 200 with no models (empty ``data`` / unexpected shape) proves nothing
        # about namespacing — treat it as undetermined, not authoritative.
        return (None, ())
    serves = any(mid == "*" or mid.startswith("claude-") for mid in ids)
    concrete = tuple(mid for mid in ids if mid.startswith("claude-") and "*" not in mid)
    return (serves, concrete)


def _ambient_custom_headers(raw: str) -> dict[str, str]:
    """An ``ANTHROPIC_CUSTOM_HEADERS`` value (``Name: value`` per line) as a dict."""
    headers: dict[str, str] = {}
    for line in raw.splitlines():
        name, separator, value = line.partition(":")
        if separator and name.strip():
            headers[name.strip()] = value.strip()
    return headers


def _ambient_credential_digest(env: Mapping[str, str]) -> str | None:
    """A non-reversible digest of the ambient listing credential; ``None`` without one."""
    values = [env.get(name, "") for name in _AMBIENT_CREDENTIAL_ENV]
    if not any(values):
        return None
    return hashlib.sha256("\x00".join(values).encode("utf-8")).hexdigest()


def _ambient_gateway_serves_canonical_ids(
    env: Mapping[str, str] | None = None, *, transport: httpx.BaseTransport | None = None
) -> bool | None:
    """Ask the ambient gateway's model listing whether it routes bare ``claude-*`` ids.

    The request is the one Claude Code itself would make there: the
    ``ANTHROPIC_AUTH_TOKEN`` bearer and/or ``ANTHROPIC_API_KEY``, plus the
    ``ANTHROPIC_CUSTOM_HEADERS`` lines. ``return_wildcard_routes`` makes LiteLLM
    list a ``claude-*`` passthrough route; other servers ignore the unknown
    parameter.

    :param env: The ambient values from :func:`_ambient_claude_env`; read when
        ``None``.
    :param transport: Optional httpx transport override for tests.
    :returns: ``True`` when the listing names a bare ``claude-*`` id or a
        wildcard, ``False`` when a non-empty listing names none (a namespaced
        gateway such as OpenRouter's ``anthropic/claude-*``), ``None`` when
        undetermined: nothing to authenticate with, unreachable, rejected,
        unparseable, or empty.
    """
    if env is None:
        env = _ambient_claude_env()
    base_url = env[_ANTHROPIC_BASE_URL_ENV]
    if not base_url:
        return None
    try:
        # Case-insensitive, and an explicit custom header wins over the derived
        # one, as in Claude Code's own client. Built inside the handler: a
        # non-ASCII header value fails here, before any request.
        headers = httpx.Headers(_ambient_custom_headers(env[_CLAUDE_CODE_CUSTOM_HEADERS_ENV]))
        auth_token = env[_ANTHROPIC_AUTH_TOKEN_ENV]
        api_key = env[_ANTHROPIC_API_KEY_ENV]
        if auth_token and "authorization" not in headers:
            headers["Authorization"] = f"Bearer {auth_token}"
        if api_key and "x-api-key" not in headers:
            headers["x-api-key"] = api_key
        if not headers:
            return None
        headers.setdefault("anthropic-version", model_catalog._ANTHROPIC_API_VERSION)
        with httpx.Client(
            transport=transport, timeout=_AMBIENT_GATEWAY_LISTING_TIMEOUT_S
        ) as client:
            response = client.get(
                model_catalog._models_url(base_url),
                params={"return_wildcard_routes": "true"},
                headers=headers,
            )
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError) as exc:
        # The error text can carry the URL (userinfo, query tokens): log the
        # class and status only.
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        _logger.info(
            "ambient Claude gateway did not list its models (%s, HTTP status %s); "
            "keeping the CLI's rows",
            type(exc).__name__,
            status,
        )
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    ids = [
        item["id"]
        for item in (data if isinstance(data, list) else [])
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
    ]
    if not ids:
        return None
    return any(model_id == "*" or model_id.startswith("claude-") for model_id in ids)


async def _ambient_gateway_rejects_canonical_ids() -> bool:
    """Whether a no-config launch must drop the CLI's bare ``claude-*`` rows.

    Only the gateway's own listing can say. When it cannot be read the probe
    rows stay (Claude Code's own picker beats an empty one), except on a
    Databricks Unity Gateway, which routes only its own ids.
    """
    # One read of the ambient env serves the gate, the listing and the fallback.
    env = _ambient_claude_env()
    base_url = env[_ANTHROPIC_BASE_URL_ENV]
    if not _is_non_anthropic_host(base_url):
        return False
    serves = await asyncio.to_thread(_ambient_gateway_serves_canonical_ids, env)
    if serves is not None:
        return not serves
    from omnigent.databricks_ai_gateway import is_databricks_ai_gateway_url

    return is_databricks_ai_gateway_url(base_url)


def _rows_spell_canonical_ids(rows: list[dict[str, object]]) -> bool:
    """Whether any catalog row runs a bare Anthropic id."""
    return any(str(row.get("model") or row.get("id") or "").startswith("claude-") for row in rows)


def _claude_family(token: str) -> str | None:
    """
    The family alias a model id or alias folds onto, bracket markers dropped.

    :param token: A picker id or model id, e.g. ``"opus[1m]"``,
        ``"claude-opus-4-8"``.
    :returns: The family alias, e.g. ``"opus"``, or ``None`` for none.
    """
    from omnigent.models.claude_model_vocabulary import claude_model_alias

    alias = claude_model_alias(token, {})
    return alias.partition("[")[0] if alias else None


def claude_catalog_serves_model(
    rows: list[dict[str, object]],
    model: str,
    claude_config: ClaudeNativeUcodeConfig | None,
) -> bool:
    """
    Whether a launch of *model* is backed by this config's catalog.

    An exact row — a picker id or its wire model — always serves. A canonical
    Anthropic id no row spells exactly still launches when the endpoint takes
    canonical spellings (``--model`` passes any string through, and a pane's
    ``/model`` persists exactly this id) and the catalog lists the id's
    family: the same family fold ``/model`` applies to an unpinned canonical
    id. A gateway that routes only its own ids, and a family the catalog
    does not list, refuse — a genuinely stale pick still fails fast.

    :param rows: Catalog rows, e.g.
        ``[{"id": "opus", "model": "claude-opus-5"}]``.
    :param model: A picker id or model id, e.g. ``"claude-opus-4-8"``.
    :param claude_config: The resolved launch config, or ``None`` (Claude's
        own login).
    :returns: ``True`` when the launch can run *model* against this catalog.
    """
    from omnigent.models.model_catalog_store import catalog_contains

    if catalog_contains(rows, model):
        return True
    if (
        claude_config is None
        and _ambient_env_is_non_anthropic_gateway()
        and not _rows_spell_canonical_ids(rows)
    ):
        # Bare rows permit canonical spellings, including when gateway discovery
        # failed open; a catalog without any says the gateway does not route them.
        return False
    if claude_config is not None and not _serves_canonical_anthropic_ids(claude_config):
        return False
    if not model.lower().startswith("claude-"):
        return False
    family = _claude_family(model)
    return family is not None and any(
        _claude_family(str(row.get("id") or row.get("model") or "")) == family for row in rows
    )


def claude_catalog_launch_spelling(
    rows: list[dict[str, object]],
    model: str,
) -> str | None:
    """The catalog's own launch spelling for *model*, when a row denotes it.

    A deployed spec pin or a routing pick can spell a served model in the
    gateway/catalog namespace (``system.ai.claude-opus-4-8[1m]``,
    ``databricks-claude-sonnet-5``) while the launch catalog lists the same
    model bare — the mechanical ``databricks-`` / ``system.ai.`` prefixes and
    case never distinguish models. Fold those away and return the matching
    row's wire model (its id when the row carries no wire model): the
    spelling this catalog vouches for as ``--model``. The ``[1m]`` marker
    denotes a distinct request on the same model, so it never folds away.

    An exact row keeps the caller's spelling. An id no row folds onto — or
    one that folds onto several *different* launch spellings — returns
    ``None``; the caller decides whether that refuses the launch.

    :param rows: Catalog rows, e.g. ``[{"id": "opus", "model": "claude-opus-5"}]``.
    :param model: A picker id or model id, e.g. ``"system.ai.claude-opus-5"``.
    :returns: The catalog's launch spelling for the model, or ``None``.
    """
    from omnigent.models.claude_model_vocabulary import prefix_folded_model_id
    from omnigent.models.model_catalog_store import catalog_contains

    if catalog_contains(rows, model):
        return model
    folded = prefix_folded_model_id(model)
    if not folded:
        return None
    spellings: set[str] = set()
    for row in rows:
        row_id = str(row.get("id") or "").strip()
        wire_model = str(row.get("model") or "").strip()
        if any(
            spelling and prefix_folded_model_id(spelling) == folded
            for spelling in (row_id, wire_model)
        ):
            spellings.add(wire_model or row_id)
    return next(iter(spellings)) if len(spellings) == 1 else None


def _endpoint_origin(url: str) -> str:
    """
    Reduce an endpoint URL to its scheme and host, for log lines.

    :param url: An endpoint URL, e.g. ``"https://user:pw@gw.example/anthropic?sig=1"``.
    :returns: The origin only, e.g. ``"https://gw.example"``; the URL itself
        when it has no scheme.
    """
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.hostname:
        return url
    host = f"{parsed.hostname}:{parsed.port}" if parsed.port else parsed.hostname
    return f"{parsed.scheme}://{host}"


def claude_launch_endpoint_label(claude_config: ClaudeNativeUcodeConfig | None) -> str:
    """
    Name where a launch config sends Claude Code's inference, for log lines.

    Only the endpoint's origin is named: a custom base URL can carry userinfo
    or a signed query string that must not reach the logs.

    :param claude_config: The resolved launch config, or ``None`` (Claude
        Code's own login).
    :returns: A short phrase, e.g. ``"the gateway at
        https://example.databricks.com"``.
    """
    if claude_config is not None:
        bedrock_url = claude_config.env.get(_ANTHROPIC_BEDROCK_BASE_URL_ENV)
        if bedrock_url:
            return f"the Bedrock endpoint at {_endpoint_origin(bedrock_url)}"
        base_url = claude_config.env.get(_ANTHROPIC_BASE_URL_ENV)
        if base_url:
            return f"the gateway at {_endpoint_origin(base_url)}"
    return "Claude Code's own login"


def resolve_claude_native_model_selection(
    model: str | None,
    claude_config: ClaudeNativeUcodeConfig | None,
) -> str | None:
    """Resolve an Omnigent picker id to a model identifier Claude accepts.

    Claude Code understands its built-in family aliases directly, but the
    extra Sonnet 5 row uses Omnigent's ``sonnet_5`` id because it occupies
    Claude Code's provider-configured custom model slot. Resolve that id to
    the exact custom option, preserving provider suffixes such as ``[1m]``.
    Direct Claude logins have no provider config, so the pick degrades to
    the ``sonnet`` family alias, which Claude resolves itself.

    Every other pick passes through verbatim: picker rows are pin-backed or
    vouched for by the harness's own probe, so rewriting one switches the
    pane to a model nobody chose (an unpinned family alias used to degrade
    to the provider's default model this way — a Fable pick landed on
    Opus). An out-of-band unpinned alias on a gateway endpoint now fails
    visibly at inference instead of silently running the default.

    :param model: Persisted picker id, built-in alias, or concrete model id.
    :param claude_config: Resolved provider config for the terminal.
    :returns: A model identifier suitable for ``--model`` or ``/model``.
    """
    if model != _UCODE_CLAUDE_CUSTOM_TIER:
        return model
    if claude_config is not None:
        custom_model = claude_config.env.get(_ANTHROPIC_CUSTOM_MODEL_OPTION_ENV)
        if custom_model:
            return custom_model
        provider_fallback = claude_config.env.get(_UCODE_CLAUDE_TIER_TO_ENV["sonnet"])
        if provider_fallback:
            return provider_fallback
        if claude_config.model:
            return claude_config.model
    # No provider config pins the custom slot: hand Claude Code its own
    # ``sonnet`` alias and let it resolve the current Sonnet itself.
    return "sonnet"


def claude_config_with_routed_arms_pinned(
    claude_config: ClaudeNativeUcodeConfig | None,
    routed_arms: Sequence[str],
) -> ClaudeNativeUcodeConfig | None:
    """Repoint Claude Code's family aliases at the router's frozen arms.

    The terminal launches before the first turn decision, so ``/model`` can
    only reach ids this env spells. Pinning each alias to its family's routed
    arm makes turn one's ``/model opus`` land on the router's pick; arms with
    no servable spelling keep the discovery-derived pin.

    :param claude_config: Resolved provider config for the terminal, or
        ``None`` (Claude's own login pins nothing).
    :param routed_arms: Arm ids the router may select, in router or catalog
        vocabulary, e.g. ``("claude-opus-4-8", "claude-sonnet-5")``.
    :returns: ``claude_config`` itself when no pin changes, otherwise a copy
        with the alias env repointed.
    """
    from omnigent.models.claude_model_vocabulary import normalized_model_id

    if claude_config is None or not routed_arms:
        return claude_config
    servable = {normalized_model_id(m): m for m in reversed(claude_config.routable_models)}
    env = dict(claude_config.env)
    repinned: dict[str, str] = {}
    for arm in routed_arms:
        normalized = normalized_model_id(arm)
        model_id = servable.get(normalized)
        if model_id is None:
            continue
        tier = next(
            (family for family in _UCODE_CLAUDE_TIER_TO_ENV if family in normalized.split("-")),
            None,
        )
        if tier is None:
            continue
        env_var = _UCODE_CLAUDE_TIER_TO_ENV[tier]
        if env.get(env_var) == model_id:
            continue
        env[env_var] = model_id
        repinned[tier] = model_id
    if not repinned:
        return claude_config
    _logger.info("native-claude: pinned routed arms onto family aliases: %s", repinned)
    return replace(claude_config, env=env)


def claude_config_with_launch_model_pinned(
    claude_config: ClaudeNativeUcodeConfig | None,
    launch_model: str | None,
) -> ClaudeNativeUcodeConfig | None:
    """Pin an exact launch model into Claude Code's custom picker slot.

    The four family aliases are pinned to the NEWEST model each family
    serves, so a session launched on an older generation of a family it
    still serves (Smart Routing picking ``claude-opus-4-8`` while
    ``opus`` resolves to ``claude-opus-5``) has no spelling of its own
    model: ``/model`` would take the alias and silently move the pane to
    the newer one. Claude Code's one extra picker slot takes an exact id,
    so parking the launch model there gives the session a spelling for
    the model it actually runs — and a picker row the user can return to.

    :param claude_config: Resolved provider config for the terminal, or
        ``None`` (Claude's own login pins nothing).
    :param launch_model: The model this terminal launches with, e.g.
        ``"databricks-claude-opus-4-8"``. Family aliases and ids already
        covered by a pin need no slot.
    :returns: The config to launch with — ``claude_config`` itself when
        no slot change is needed, otherwise a copy with the custom-option
        env set.
    """
    from omnigent.models.claude_model_vocabulary import (
        LONG_CONTEXT_MARKER,
        alias_pins,
        claude_model_command_arg,
        normalized_model_id,
    )

    if (
        claude_config is None
        or claude_config.subscription_auth
        or not launch_model
        or not launch_model.strip()
    ):
        return claude_config
    model = launch_model.strip()
    if model in _UCODE_CLAUDE_TIER_TO_ENV or model == _UCODE_CLAUDE_CUSTOM_TIER:
        return claude_config
    custom_slot = claude_config.env.get(_ANTHROPIC_CUSTOM_MODEL_OPTION_ENV, "").strip()
    speakable = claude_model_command_arg(model, claude_config.env)
    resolved_speakable = (
        alias_pins(claude_config.env).get(speakable, speakable) if speakable is not None else None
    )
    wants_marker = model.lower().endswith(LONG_CONTEXT_MARKER)
    if (
        speakable is not None
        and speakable != custom_slot
        and resolved_speakable is not None
        and resolved_speakable.lower().endswith(LONG_CONTEXT_MARKER) == wants_marker
    ):
        # A family alias preserves the window only when its configured pin
        # carries the same marker.
        return claude_config
    if custom_slot == model:
        # The slot already holds this id byte-for-byte, marker included.
        return claude_config
    # Otherwise (re)write the slot to the launch model. A slot that matches only
    # once ``[1m]`` is stripped would make ``/model`` re-select the bare id and
    # fall back to 200K, so the slot must carry the marked spelling verbatim.
    normalized = normalized_model_id(model)
    tier = next(
        (family for family in _UCODE_CLAUDE_TIER_TO_ENV if family in normalized.split("-")),
        None,
    )
    env = dict(claude_config.env)
    displaced = env.get(_ANTHROPIC_CUSTOM_MODEL_OPTION_ENV)
    env[_ANTHROPIC_CUSTOM_MODEL_OPTION_ENV] = model
    env[_ANTHROPIC_CUSTOM_MODEL_OPTION_NAME_ENV] = (
        _claude_model_display_name(tier, model) if tier is not None else model
    )
    _logger.info(
        "native-claude: pinned launch model %s into the custom picker slot%s",
        model,
        f" (displacing {displaced})" if displaced else "",
    )
    return replace(claude_config, env=env)


def _claude_model_display_name(tier: str, model_id: str) -> str:
    """Build a friendly family/version label from a routable model id."""
    normalized = model_id.lower().removesuffix("[1m]")
    marker = f"claude-{tier}-"
    marker_index = normalized.find(marker)
    if marker_index < 0:
        return tier.replace("_", " ").title()
    version_parts: list[str] = []
    for part in normalized[marker_index + len(marker) :].split("-"):
        if not part.isdigit() or len(version_parts) == 2:
            break
        version_parts.append(part)
    family = tier.replace("_", " ").title()
    return f"{family} {'.'.join(version_parts)}" if version_parts else family


def _managed_claude_model_config() -> ClaudeNativeUcodeConfig | None:
    """Read the model overrides Claude Code applies from managed settings."""
    allowed_env = {
        *_UCODE_CLAUDE_TIER_TO_ENV.values(),
        _ANTHROPIC_CUSTOM_MODEL_OPTION_ENV,
        _ANTHROPIC_CUSTOM_MODEL_OPTION_NAME_ENV,
    }
    for path in _managed_settings_paths():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw_env = payload.get("env") if isinstance(payload, dict) else None
        if not isinstance(raw_env, dict):
            continue
        model_env = {
            key: value.strip()
            for key, value in raw_env.items()
            if key in allowed_env and isinstance(value, str) and value.strip()
        }
        if model_env:
            raw_default = raw_env.get(_ANTHROPIC_MODEL_ENV)
            default_model = raw_default.strip() if isinstance(raw_default, str) else None
            return ClaudeNativeUcodeConfig(env=model_env, model=default_model or None)
    return None


def managed_claude_gateway_signal() -> tuple[str | None, bool]:
    """Read the AI-Gateway backing Claude Code applies from managed settings.

    Managed settings win at Claude Code's actual launch, so an enterprise file
    can pin all inference through an AI Gateway even when omnigent's own
    provider config resolves nothing (a ``subscription`` login). This reports
    that backing: the managed ``env.ANTHROPIC_BASE_URL`` and whether a
    credential is delivered, either through a top-level ``apiKeyHelper`` or a
    truthy ``env.CLAUDE_CODE_USE_GATEWAY``.

    :returns: ``(base_url, has_credential)`` from the first readable managed
        settings file, or ``(None, False)`` when none is present or parseable.
    """
    from omnigent.onboarding.ambient import claude_managed_gateway

    return claude_managed_gateway(_managed_settings_paths())


# Env flags that switch Claude Code to a gateway or cloud transport.
_CLAUDE_TRANSPORT_FLAGS = (
    "CLAUDE_CODE_USE_GATEWAY",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)


@dataclass(frozen=True)
class ClaudeAmbientTransport:
    """Settings that can move an unconfigured Claude Code launch off its own login.

    :param env: The effective ``ANTHROPIC_BASE_URL`` and transport flags,
        each from managed settings, else user settings, else the process env,
        e.g. ``(("ANTHROPIC_BASE_URL", "https://gateway.example"),)``.
    :param user_api_key_helper: Whether user settings name an ``apiKeyHelper``.
    """

    env: tuple[tuple[str, str], ...]
    user_api_key_helper: bool

    def leaves_login(self) -> bool:
        """Whether Claude Code would use a gateway, helper, or cloud transport.

        :returns: ``True`` when the effective base URL is not Anthropic's, a gateway
            or cloud transport is enabled, or user settings name an ``apiKeyHelper``.
        """
        env = dict(self.env)
        if self.user_api_key_helper or any(
            env.get(name, "").lower() in ("1", "true", "yes", "on")
            for name in _CLAUDE_TRANSPORT_FLAGS
        ):
            return True
        base_url = env.get(_ANTHROPIC_BASE_URL_ENV)
        if not base_url:
            return False
        host = (urlparse(base_url).hostname or "").lower()
        return host != "anthropic.com" and not host.endswith(".anthropic.com")


def claude_ambient_transport() -> ClaudeAmbientTransport:
    """Read the transport settings an unconfigured Claude Code launch applies.

    Project settings depend on the session workspace and are not read here.

    :returns: The effective transport settings across managed settings, user
        settings, and the process env.
    """
    from omnigent.onboarding.ambient import read_claude_user_settings

    user_settings = read_claude_user_settings() or {}
    effective = _effective_claude_settings_env(
        (_ANTHROPIC_BASE_URL_ENV, *_CLAUDE_TRANSPORT_FLAGS), user_settings
    )
    return ClaudeAmbientTransport(
        env=tuple(effective.items()), user_api_key_helper=bool(user_settings.get("apiKeyHelper"))
    )


def claude_native_model_options(
    claude_config: ClaudeNativeUcodeConfig | None,
) -> list[dict[str, object]]:
    """Return the model picker rows supported by a Claude launch config.

    Databricks/ucode configs expose only aliases that were pinned to a live or
    cached gateway model. When Claude owns its configuration, mirror managed
    model overrides before falling back to the curated subscription catalog.

    :param claude_config: Launch config resolved for the session.
    :returns: Wire-ready model option objects.
    """
    options: list[dict[str, object]] = []
    effective_config = claude_config
    if effective_config is None or effective_config.subscription_auth:
        effective_config = _managed_claude_model_config()
    if effective_config is not None:
        default_model = (effective_config.model or "").removesuffix("[1m]")
        for tier, env_var in _UCODE_CLAUDE_TIER_TO_ENV.items():
            model_id = effective_config.env.get(env_var)
            if model_id:
                options.append(
                    {
                        "id": tier,
                        "model": model_id,
                        "displayName": _claude_model_display_name(tier, model_id),
                        "isDefault": model_id.removesuffix("[1m]") == default_model,
                    }
                )
            if tier == "sonnet":
                custom_model = effective_config.env.get(_ANTHROPIC_CUSTOM_MODEL_OPTION_ENV)
                if custom_model:
                    custom_name = effective_config.env.get(
                        _ANTHROPIC_CUSTOM_MODEL_OPTION_NAME_ENV,
                        _UCODE_CLAUDE_CUSTOM_TIER_LABEL,
                    )
                    options.append(
                        {
                            "id": _UCODE_CLAUDE_CUSTOM_TIER,
                            "model": custom_model,
                            "displayName": custom_name,
                            "isDefault": custom_model.removesuffix("[1m]") == default_model,
                        }
                    )
    if options:
        return options
    if claude_config is not None and not _serves_canonical_anthropic_ids(claude_config):
        # No tier pins on a gateway/Bedrock endpoint: it rejects the
        # subscription aliases below, so offer the one model it routes.
        model_id = claude_config.model
        if not model_id:
            return []
        return [{"id": model_id, "model": model_id, "displayName": model_id, "isDefault": True}]
    # No curated fallback: an unconfigured shape's rows come from the probe
    # (the harness's own enumeration) or not at all — a hand-written list
    # here is exactly how a frozen "Sonnet 4.6" once shipped.
    return []


def _parse_claude_current_model(stdout: str) -> dict[str, str]:
    """
    Extract the resolved model from a stream-json ``/model`` probe run.

    Two harness-owned facts, taken verbatim: the ``init`` event's exact
    model id, and the printed ``Current model:`` label with only markdown
    backticks and the trailing ``(effort: …)`` / ``(default)`` suffixes
    stripped — so labels like ``Opus 4.8 (1M context)`` survive untouched.

    :param stdout: The run's ``--output-format stream-json`` stdout.
    :returns: Whichever of ``{"model": …, "label": …}`` parsed.
    """
    resolved: dict[str, str] = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "system" and event.get("subtype") == "init":
            model = event.get("model")
            if isinstance(model, str) and model:
                resolved["model"] = model
        if event.get("type") == "result":
            for text_line in str(event.get("result", "")).splitlines():
                _, marker, tail = text_line.partition("Current model:")
                if not marker:
                    continue
                # Some harness releases print the name as markdown code
                # (``Current model: `Opus 5```); no model name holds a backtick.
                plain = tail.replace("`", "")
                # The enumeration run's label can carry a trailing
                # ``(default)`` marker — CLI presentation, not the name.
                plain = re.sub(r"\s*\(default\)\s*$", "", plain.strip())
                label = re.sub(r"\s*\(effort:[^)]*\)\s*$", "", plain).strip()
                if label:
                    resolved["label"] = label
                break
    return resolved


def _claude_model_probe_launch(
    claude_config: ClaudeNativeUcodeConfig | None,
    extra_args: Sequence[str] = (),
    *,
    stream_input: bool = False,
) -> tuple[str, list[str]]:
    """
    Resolve probe command and arguments without constructing the launch environment.

    :param claude_config: The resolved native launch config, or ``None``.
    :param extra_args: Appended CLI args (e.g. ``--model <alias>``).
    :param stream_input: Send control requests and /model over stdin.
    :returns: ``(command, launch_args)`` shared by discovery and its cache key.
    """
    from omnigent.claude_launcher import resolve_claude_launch
    from omnigent.config import load_effective_config
    from omnigent.harness_startup_config import resolve_harness_args, resolve_harness_command
    from omnigent.onboarding.ambient import claude_code_managed_mcp_present

    args = ["-p"]
    if stream_input:
        args.extend(("--input-format", "stream-json"))
    else:
        args.append("/model")
    args.extend(["--output-format", "stream-json", "--verbose"])
    # The probe asks one client-side question; the MCP fleet, session
    # persistence, and background chatter are irrelevant startup weight.
    # Claude Code refuses both MCP flags while an enterprise MCP config exists.
    if not claude_code_managed_mcp_present():
        args.extend(["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'])
    args.extend(["--no-session-persistence", *extra_args])
    # The user's SessionStart hooks would otherwise run for this headless call
    # and push it past the probe timeout.
    probe_settings: dict[str, object] = {"disableAllHooks": True}
    if claude_config is not None and claude_config.api_key_helper:
        probe_settings["apiKeyHelper"] = claude_config.api_key_helper
    args.extend(("--settings", json.dumps(probe_settings)))
    cfg = load_effective_config()
    command = resolve_harness_command("claude-native", default="claude", cfg=cfg)
    launch_args = resolve_harness_args("claude-native", tuple(args), cfg=cfg)
    return resolve_claude_launch(command, launch_args)


def _claude_model_probe_invocation(
    claude_config: ClaudeNativeUcodeConfig | None,
    extra_args: Sequence[str] = (),
    *,
    stream_input: bool = False,
) -> tuple[str, list[str], dict[str, str]]:
    """Assemble a headless probe with the terminal's launch and auth environment."""
    command, launch_args = _claude_model_probe_launch(
        claude_config, extra_args, stream_input=stream_input
    )
    env = dict(os.environ)
    env.update(build_native_claude_terminal_env(claude_config))
    env.update(
        {
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
        }
    )
    # Mirrors the native terminal's env-unset list, plus the nonessential-
    # traffic kill-switch, so speed knobs never mask harness output.
    env.pop("DATABRICKS_CONFIG_PROFILE", None)
    env.pop(_CLAUDE_CODE_NESTED_SESSION_ENV, None)
    env.pop(_CLAUDE_NONESSENTIAL_TRAFFIC_ENV, None)
    for name in native_claude_auth_env_unset(claude_config):
        env.pop(name, None)
    return command, launch_args, env


async def _resolve_claude_model_alias(
    claude_config: ClaudeNativeUcodeConfig | None,
    alias: str,
) -> dict[str, str]:
    """
    Ask the harness what one printed alias resolves to.

    A ``--model <alias>`` run in stream-json mode carries the exact model
    id in its init event and the human label in its ``Current model:``
    line; both are the harness's own resolution, never computed here.

    :param claude_config: The resolved native launch config, or ``None``.
    :param alias: The alias exactly as the harness printed it.
    :returns: Whichever of ``{"model": …, "label": …}`` resolved; empty on
        any failure (the alias keeps its bare row).
    """
    command, launch_args, env = _claude_model_probe_invocation(
        claude_config,
        ("--model", alias),
    )
    try:
        process = await asyncio.create_subprocess_exec(
            *_proc.pipe_supervised_command(command, *launch_args),
            cwd=str(Path.home()),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_proc.spawn_kwargs(),
        )
    except OSError:
        _logger.debug("Claude alias resolution could not launch for %r", alias, exc_info=True)
        return {}
    _proc.remember_process_group(process)
    try:
        async with asyncio.timeout(_CLAUDE_MODEL_PROBE_TIMEOUT_S):
            stdout, _stderr = await process.communicate()
    except (TimeoutError, asyncio.CancelledError) as exc:
        _proc.kill_tree(process)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(process.wait(), timeout=1.0)
        if isinstance(exc, asyncio.CancelledError):
            raise
        _logger.debug("Claude alias resolution timed out for %r", alias)
        return {}
    finally:
        close_subprocess_transport(process)
    if process.returncode != 0:
        _logger.debug("Claude alias resolution exited %s for %r", process.returncode, alias)
        return {}
    return _parse_claude_current_model(stdout.decode(errors="replace"))


async def _resolve_claude_model_aliases(
    claude_config: ClaudeNativeUcodeConfig | None,
    aliases: Sequence[str],
) -> dict[str, dict[str, str]]:
    """
    Resolve every printed alias concurrently, best-effort.

    Bounded fan-out under one overall budget: whatever resolved in time is
    kept and the rest stay bare, so a hung harness cannot stretch the
    probe indefinitely.

    :param claude_config: The resolved native launch config, or ``None``.
    :param aliases: The harness-printed aliases.
    :returns: Non-empty resolutions keyed by alias.
    """
    if not aliases:
        return {}
    semaphore = asyncio.Semaphore(_CLAUDE_ALIAS_RESOLUTION_CONCURRENCY)

    async def _bounded(alias: str) -> dict[str, str]:
        async with semaphore:
            return await _resolve_claude_model_alias(claude_config, alias)

    tasks = {alias: asyncio.create_task(_bounded(alias)) for alias in aliases}
    try:
        async with asyncio.timeout(_CLAUDE_ALIAS_RESOLUTION_BUDGET_S):
            await asyncio.gather(*tasks.values())
    except TimeoutError:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        done = sum(1 for task in tasks.values() if not task.cancelled())
        _logger.warning(
            "Claude alias resolution budget expired; keeping %d/%d resolutions",
            done,
            len(tasks),
        )
    return {
        alias: task.result()
        for alias, task in tasks.items()
        if not task.cancelled() and task.exception() is None and task.result()
    }


def _claude_alias_row(alias: str, resolution: dict[str, str]) -> dict[str, object]:
    """
    One picker row for a printed alias, shown as its resolution.

    ``id`` stays the alias — launches pass it through unchanged — while the
    display shows only the resolved label. Labels are normalized so every
    1M-context resolution (a ``[1m]``-suffixed model id) says so; the
    harness omits the marker for some of them (e.g. ``sonnet[1m]`` prints
    just "Sonnet 5").

    :param alias: The harness-printed alias.
    :param resolution: Its resolution, possibly empty.
    :returns: The picker row.
    """
    label = resolution.get("label")
    model = resolution.get("model") or alias
    if label and model.endswith("[1m]") and "1M context" not in label:
        label = f"{label} (1M context)"
    return {"id": alias, "model": model, "displayName": label or alias}


@dataclass(frozen=True)
class ClaudeModelProbe:
    """One harness enumeration: picker rows plus the bare-launch default.

    :param alias_rows: Enabled CLI picker options, deduplicated by model.
    :param default_model: The model the enumeration run itself launched on
        (its init event's ``model``) — what a no-pick launch of this config
        actually runs — or ``None`` when unreadable.
    :param default_label: The harness's own label for *default_model*, or
        ``None``.
    :param disabled_models: Disabled picker values and their resolved model ids.
    :param empty_picker: Structured discovery reported no enabled choices.
    """

    alias_rows: list[dict[str, object]]
    default_model: str | None = None
    default_label: str | None = None
    disabled_models: frozenset[str] = frozenset()
    empty_picker: bool = False


def _parse_claude_picker_models(stdout: str) -> list[dict[str, Any]] | None:
    """Read the CLI's actual picker, including availability, from initialize."""
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "control_response":
            continue
        response = event.get("response")
        if not isinstance(response, dict) or response.get("subtype") != "success":
            continue
        if response.get("request_id") != "model-catalog":
            continue
        payload = response.get("response")
        models = payload.get("models") if isinstance(payload, dict) else None
        if isinstance(models, list):
            return [
                model
                for model in models
                if isinstance(model, dict)
                and isinstance(model.get("value"), str)
                and model["value"]
            ]
    return None


async def _run_claude_model_probe(
    claude_config: ClaudeNativeUcodeConfig | None,
    *,
    stream_input: bool,
) -> str | None:
    """Run a bounded client-side probe, with or without control initialization."""
    command, launch_args, env = _claude_model_probe_invocation(
        claude_config, stream_input=stream_input
    )
    requests = [
        {
            "type": "control_request",
            "request_id": "model-catalog",
            "request": {"subtype": "initialize"},
        },
        {
            "type": "user",
            "message": {"role": "user", "content": "/model"},
            "parent_tool_use_id": None,
            "session_id": "default",
        },
    ]
    probe_input = (
        "".join(json.dumps(request) + "\n" for request in requests).encode()
        if stream_input
        else None
    )
    try:
        process = await asyncio.create_subprocess_exec(
            *_proc.pipe_supervised_command(command, *launch_args),
            cwd=str(Path.home()),
            env=env,
            stdin=asyncio.subprocess.PIPE if stream_input else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_proc.spawn_kwargs(),
        )
    except OSError:
        _logger.warning("Claude model probe could not launch the claude CLI", exc_info=True)
        return None
    _proc.remember_process_group(process)
    try:
        async with asyncio.timeout(_CLAUDE_MODEL_PROBE_TIMEOUT_S):
            stdout, stderr = await process.communicate(probe_input)
    except (TimeoutError, asyncio.CancelledError) as exc:
        _proc.kill_tree(process)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(process.wait(), timeout=1.0)
        if isinstance(exc, asyncio.CancelledError):
            raise
        _logger.warning("Claude model probe timed out")
        return None
    finally:
        close_subprocess_transport(process)
    text = stdout.decode(errors="replace")
    if process.returncode != 0:
        _logger.warning(
            "Claude model probe exited %s: %s",
            process.returncode,
            stderr.decode(errors="replace").strip()[-500:],
        )
        if not stream_input or _parse_claude_picker_models(text) is None:
            return None
    return text


def _parse_claude_legacy_models(stdout: str) -> list[dict[str, Any]]:
    """Read aliases from /model help only when structured discovery is unavailable."""
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "result" or event.get("is_error"):
            continue
        result = event.get("result")
        if not isinstance(result, str):
            continue
        for text_line in result.splitlines():
            _, marker, tail = text_line.partition("Available:")
            if marker:
                return [
                    {"value": token}
                    for entry in tail.split(",")
                    if (token := entry.strip().rstrip(".").strip("`"))
                    and not any(char.isspace() for char in token)
                ]
    return []


async def probe_claude_model_options(
    claude_config: ClaudeNativeUcodeConfig | None,
) -> ClaudeModelProbe | None:
    """Read the CLI picker, falling back to /model for older Claude releases.

    Structured options are authoritative, including empty or disabled-only
    lists. Older CLIs expose only help aliases; resolve those through the CLI
    using the same launch environment, without adding managed or static rows.

    :param claude_config: The resolved native launch config, or ``None``.
    :returns: The probe result, or ``None`` when both discovery methods fail.
    """
    text = await _run_claude_model_probe(claude_config, stream_input=True)
    models = _parse_claude_picker_models(text) if text is not None else None
    empty_picker = models is not None and not any(
        model.get("disabled") is not True for model in models
    )
    if models is None:
        _logger.info("Claude structured model picker unavailable; falling back to /model")
        text = await _run_claude_model_probe(claude_config, stream_input=False)
        if text is None:
            return None
        models = _parse_claude_legacy_models(text)
        if not models and not _parse_claude_current_model(text).get("model"):
            return None
    assert text is not None
    default_resolution = _parse_claude_current_model(text)
    disabled_models = frozenset(
        value
        for model in models
        if model.get("disabled") is True
        for value in (model["value"], model.get("resolvedModel"))
        if isinstance(value, str) and value
    )
    enabled = [
        model
        for model in models
        if model["value"] != "default" and model.get("disabled") is not True
    ]
    # Older CLIs omit resolvedModel; resolve only their enabled picker values.
    unresolved = [model["value"] for model in enabled if not model.get("resolvedModel")]
    resolutions = await _resolve_claude_model_aliases(claude_config, unresolved)
    alias_rows: list[dict[str, object]] = []
    seen_models: set[object] = set()
    for model in enabled:
        alias = model["value"]
        resolution = dict(resolutions.get(alias, {}))
        resolved = model.get("resolvedModel")
        if isinstance(resolved, str) and resolved:
            resolution["model"] = resolved
        label = model.get("displayName")
        if isinstance(label, str) and label:
            resolution["label"] = label
        row = _claude_alias_row(alias, resolution)
        if row["model"] in disabled_models or row["model"] in seen_models:
            continue
        seen_models.add(row["model"])
        alias_rows.append(row)
    return ClaudeModelProbe(
        alias_rows=alias_rows,
        default_model=default_resolution.get("model"),
        default_label=default_resolution.get("label"),
        disabled_models=disabled_models,
        empty_picker=empty_picker,
    )


def claude_catalog_fingerprint(claude_config: ClaudeNativeUcodeConfig | None) -> str:
    """The launch fingerprint keying claude's shared model catalog.

    One formula for every consumer (host boot probe, runner launch, session
    listing), so they read and write the same catalog file.

    The Claude Code executable is part of the key. The catalog holds that
    binary's own answer, so an upgraded CLI must re-probe instead of
    serving model names the previous release printed. The binary is
    resolved the same way the probe launches it, including wrapper arguments.

    :param claude_config: The resolved launch config, or ``None``.
    :returns: A stable fingerprint string.
    """
    from omnigent.models.model_catalog_store import binary_identity, fingerprint_of
    from omnigent.onboarding.ambient import claude_managed_model_picker

    command, launch_args = _claude_model_probe_launch(claude_config, stream_input=True)
    # Keying on every transport setting means a catalog probed under a gateway or
    # cloud transport is never read again once that setting is removed.
    uses_cli_settings = claude_config is None or claude_config.subscription_auth
    ambient_transport = claude_ambient_transport() if uses_cli_settings else None
    ambient_env = _ambient_claude_env() if claude_config is None else None
    ambient_gateway = (ambient_env[_ANTHROPIC_BASE_URL_ENV] or None) if ambient_env else None
    # The ambient credential decides what the gateway's listing reveals, so a
    # changed key or header re-probes; only its digest enters the key.
    ambient_credentials = (
        _ambient_credential_digest(ambient_env) if ambient_env and ambient_gateway else None
    )
    # A live-enumerated gateway shapes the catalog rows, so key configured
    # gateways on the listing endpoint (never the credential).
    listing_provider = claude_config.listing_provider if claude_config is not None else None
    listing_endpoint = (
        (listing_provider.kind, listing_provider.family, listing_provider.base_url)
        if listing_provider is not None
        else None
    )
    return fingerprint_of(
        "claude-native",
        "control-picker-v4",
        sorted(claude_config.env.items()) if claude_config is not None else None,
        claude_config.api_key_helper if claude_config is not None else None,
        claude_config.model if claude_config is not None else None,
        sorted(claude_config.routable_models) if claude_config is not None else None,
        claude_config.subscription_auth if claude_config is not None else False,
        command,
        launch_args,
        binary_identity(command),
        binary_identity("claude"),
        ambient_transport,
        ambient_credentials,
        listing_endpoint,
        claude_managed_model_picker() if uses_cli_settings else None,
    )


async def claude_model_catalog(
    claude_config: ClaudeNativeUcodeConfig | None,
) -> list[dict[str, object]] | None:
    """
    The harness-truth catalog: probe rows with one truthful ``isDefault``.

    Rows come from the harness's own enumeration alone (no configured/static
    merge). Servability filtering matches the listing composition: on a
    non-canonical endpoint, aliases resolving to bare Anthropic ids are
    dropped unless the provider explicitly declares them routable; with no
    config, the ambient gateway's own listing decides whether it is one
    (:func:`_ambient_gateway_rejects_canonical_ids`). The
    default marker is what a Default launch of this config
    actually runs: the config's own launch pin when the provider resolves
    one (those launches pass ``--model`` explicitly), else the enumeration
    run's init-event model (a bare subscription launch). It is matched onto
    its row, or appended as its own row when the catalog lacks it (a
    ``settings.json`` pin, say) and the endpoint can serve it.

    :param claude_config: The resolved launch config, or ``None``.
    :returns: Catalog rows, or ``None`` when the probe failed.
    """
    probe = await probe_claude_model_options(claude_config)
    if probe is None:
        return None
    if probe.empty_picker:
        return []
    rows = list(probe.alias_rows)
    declared_models = set(claude_config.routable_models) if claude_config is not None else set()
    # A configured gateway provider's live /v1/models is the source of truth for
    # what it serves (mirrors pi #7007), overriding the hostname heuristic. It is
    # three-valued: True (a bare ``claude-*`` is listed → keep the canonical
    # rows), False (a reachable listing with none → authoritatively namespaced,
    # e.g. OpenRouter → drop), or None (unreachable/empty → fail OPEN, keep the
    # probe rows rather than blank the picker on a blip). Fetched off-thread.
    # For ambient gateways (no config), the probe is made with the CLI's own
    # credentials and headers; see _ambient_gateway_rejects_canonical_ids().
    gateway_concrete_ids: tuple[str, ...] = ()
    if claude_config is not None:
        listing_provider = claude_config.listing_provider
        gateway_serves_canonical: bool | None = None
        if listing_provider is not None:
            gateway_serves_canonical, gateway_concrete_ids = await asyncio.to_thread(
                _gateway_claude_listing, listing_provider
            )
        if gateway_serves_canonical is True:
            _non_canonical = False
        elif gateway_serves_canonical is False:
            _non_canonical = True
        else:
            # No listing provider, or the listing was undetermined: fall back to the
            # hostname heuristic (which, for a configured gateway provider whose
            # listing failed, keeps the probe rows — the fail-open path). Exception:
            # Databricks AI Gateway whose /v1/models 404s should not offer bare
            # claude-* ids that fail at the first turn.
            from omnigent.databricks_ai_gateway import is_databricks_ai_gateway_url

            is_undetermined_databricks_gateway = (
                gateway_serves_canonical is None
                and listing_provider is not None
                and listing_provider.base_url
                and is_databricks_ai_gateway_url(listing_provider.base_url)
            )
            _non_canonical = is_undetermined_databricks_gateway or (
                listing_provider is None and not _serves_canonical_anthropic_ids(claude_config)
            )
    else:
        _non_canonical = await _ambient_gateway_rejects_canonical_ids()
    if _non_canonical:
        rows = [
            row
            for row in rows
            if not str(row.get("model", "")).startswith("claude-")
            or str(row.get("model", "")) in declared_models
        ]
    # Surface concrete claude ids the gateway lists that the probe did not offer,
    # deduped against both the probe rows and each other.
    if gateway_concrete_ids:
        known = {str(row.get("model", "")) for row in rows} | {
            str(row.get("id", "")) for row in rows
        }
        for mid in gateway_concrete_ids:
            if mid not in known:
                known.add(mid)
                rows.append({"id": mid, "model": mid, "displayName": mid})

    configured_pin = claude_config.model if claude_config is not None else None
    default_model = configured_pin or probe.default_model
    marked = False
    out: list[dict[str, object]] = []
    for row in rows:
        is_default = (
            bool(default_model)
            and not marked
            and (row.get("model") == default_model or row.get("id") == default_model)
        )
        if is_default:
            marked = True
            out.append({**row, "isDefault": True})
        else:
            out.append({key: value for key, value in row.items() if key != "isDefault"})
    if default_model and not marked and default_model not in probe.disabled_models:
        # Append the observed default as its own honest row — but never claim a
        # bare Anthropic id is launchable on an endpoint that rejects that
        # spelling. Canonical ids are servable exactly when the rows above were
        # NOT dropped as non-canonical.
        servable = (
            not _non_canonical
            or not default_model.startswith("claude-")
            or default_model in declared_models
        )
        if servable:
            # The probe's printed label describes the ENUMERATION run's
            # model; it only names a config-pinned default when the two are
            # the same model.
            label = (
                probe.default_label
                if default_model == probe.default_model and probe.default_label
                else default_model
            )
            out.append(
                {
                    "id": default_model,
                    "model": default_model,
                    "displayName": label,
                    "isDefault": True,
                }
            )
    return out


def stored_claude_catalog_rows(
    claude_config: ClaudeNativeUcodeConfig | None,
) -> list[dict[str, Any]] | None:
    """The stored catalog rows for this config, or ``None`` when unknown.

    A plain file read that never probes. Callers that must distinguish an
    authoritative empty catalog (all picker entries disabled) from a catalog
    that has simply not been discovered yet read rows through this instead of
    :func:`stored_claude_picker_values`, which flattens both to no values.

    :param claude_config: The resolved launch config, or ``None``.
    :returns: Stored rows (possibly empty), or ``None`` on a store miss.
    """
    from omnigent.models import model_catalog_store

    return model_catalog_store.read_catalog(
        "claude-native", claude_catalog_fingerprint(claude_config)
    )


def stored_claude_picker_values(
    claude_config: ClaudeNativeUcodeConfig | None,
    rows: Sequence[Mapping[str, object]] | None = None,
) -> list[str]:
    """The ``/model`` spellings this config's picker offers, without probing.

    Catalog rows ARE the CLI's picker, so their ids are what ``/model``
    accepts — the only vocabulary that spells a managed model of no Claude
    family. *rows* is the catalog when the caller already holds it;
    otherwise the stored catalog is read, a plain file read that never
    probes, so neither a launch nor a mid-session switch waits on the CLI.

    :param claude_config: The resolved launch config, or ``None``.
    :param rows: Catalog rows already in hand, or ``None`` to read the store.
    :returns: Picker values, empty when no catalog is known yet.
    """
    from omnigent.models import model_catalog_store
    from omnigent.models.claude_model_vocabulary import picker_command_values

    if rows is None:
        rows = model_catalog_store.read_catalog(
            "claude-native", claude_catalog_fingerprint(claude_config)
        )
    return picker_command_values(rows or ())


async def claude_launch_catalog(
    claude_config: ClaudeNativeUcodeConfig | None,
) -> list[dict[str, object]] | None:
    """
    The shared catalog for this launch config: read the store, probe on miss.

    The store read is what keeps launches fast once the host's boot probe
    (or a previous launch) has run; a cold miss pays one probe and persists
    the answer for every later consumer.

    :param claude_config: The resolved launch config, or ``None``.
    :returns: Catalog rows, or ``None`` when no catalog could be obtained.
    """
    from omnigent.models import model_catalog_store

    fingerprint = claude_catalog_fingerprint(claude_config)
    return await model_catalog_store.ensure_catalog(
        "claude-native", fingerprint, lambda: claude_model_catalog(claude_config)
    )


async def claude_reprobed_launch_catalog(
    claude_config: ClaudeNativeUcodeConfig | None,
) -> list[dict[str, object]] | None:
    """
    Re-probe this config's catalog now and return the fresh rows.

    For the launch gate's destructive path: a stale entry may predate a
    provider change, so a pick it does not serve is re-checked against a
    probe that is awaited rather than left to the background.

    :param claude_config: The resolved launch config, or ``None``.
    :returns: The fresh rows, or ``None`` when the probe failed.
    """
    from omnigent.models import model_catalog_store

    fingerprint = claude_catalog_fingerprint(claude_config)
    return await model_catalog_store.reprobe_catalog(
        "claude-native", fingerprint, lambda: claude_model_catalog(claude_config)
    )


def claude_launch_catalog_is_stale(claude_config: ClaudeNativeUcodeConfig | None) -> bool:
    """
    Whether model discovery failed or the stored catalog is past its freshness TTL.

    :param claude_config: The resolved launch config, or ``None``.
    :returns: ``True`` when the catalog cannot be treated as fresh.
    """
    from omnigent.models import model_catalog_store

    if claude_config is not None and claude_config.catalog_stale:
        return True
    return model_catalog_store.catalog_is_stale(
        "claude-native", claude_catalog_fingerprint(claude_config)
    )


def native_claude_auth_env_unset(
    claude_config: ClaudeNativeUcodeConfig | None,
) -> tuple[str, ...]:
    """Inherited credentials that would override the selected authentication."""
    if claude_config is not None and (
        claude_config.api_key_helper or claude_config.subscription_auth
    ):
        return (_ANTHROPIC_API_KEY_ENV, "ANTHROPIC_AUTH_TOKEN")
    return ()


def claude_tool_env_file() -> str:
    """
    Return the packaged script Claude Code sources before each Bash command.

    :returns: Absolute script path, e.g.
        ``"/opt/omnigent/omnigent/resources/scripts/claude_tool_env.sh"``.
    """
    return str(
        importlib.resources.files("omnigent.resources.scripts").joinpath(_CLAUDE_TOOL_ENV_SCRIPT)
    )


def build_native_claude_terminal_env(
    claude_config: ClaudeNativeUcodeConfig | None,
    *,
    client_surface: str | None = None,
    auto_compact_window: int | None = None,
) -> dict[str, str]:
    """
    Build env overrides for a native Claude Code terminal process.

    Forces MCP Tool Search on so Claude defers MCP tool schemas and
    loads them on demand, keeps Bash tool commands off Omnigent's private
    tmux server (see :data:`_CLAUDE_CODE_ENV_FILE_ENV`), disables Claude
    Code's agent view so the terminal stays pinned to the session the
    Omnigent UI is showing, and disables the in-TUI feedback surveys,
    which a web-driven session cannot see or answer (see
    :data:`_CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY_ENV`). Custom Anthropic
    endpoints keep the selected model when it refuses, since their catalogs
    may not serve Claude Code's canonical refusal-fallback target. Model
    requests default to :class:`RetryPolicy`'s per-request timeout so an
    unanswered request is retried (see :data:`_CLAUDE_CODE_API_TIMEOUT_ENV`).

    :param claude_config: Optional provider/ucode launch config, e.g.
        one carrying ``{"ANTHROPIC_BASE_URL": "https://example.com"}``.
        ``None`` means use Claude Code's own native auth.
    :param auto_compact_window: Token count to auto-compact at, e.g. ``250000``;
        ``None`` leaves Claude Code's own window. An explicit value already in the
        terminal env or the process env wins.
    :returns: Environment overrides for the terminal process, e.g.
        ``{"ENABLE_TOOL_SEARCH": "true"}``.
    """
    terminal_env = {
        "CLAUDE_AGENT_SDK_CLIENT_APP": "omnigent",
        _CLAUDE_CODE_ENABLE_TOOL_SEARCH_ENV: "true",
        _CLAUDE_CODE_DISABLE_AGENT_VIEW_ENV: "1",
        _CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY_ENV: "1",
    }
    if claude_config is not None:
        terminal_env.update(claude_config.env)
        terminal_env["CLAUDE_AGENT_SDK_CLIENT_APP"] = "omnigent"
        terminal_env[_CLAUDE_CODE_ENABLE_TOOL_SEARCH_ENV] = "true"
        terminal_env[_CLAUDE_CODE_DISABLE_AGENT_VIEW_ENV] = "1"
        terminal_env[_CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY_ENV] = "1"
    # An in-session npm update can temporarily remove the shared claude executable.
    terminal_env["DISABLE_AUTOUPDATER"] = "1"
    configured_base_url = (
        claude_config.env.get(_ANTHROPIC_BASE_URL_ENV) if claude_config is not None else None
    )
    base_url = configured_base_url or os.environ.get(_ANTHROPIC_BASE_URL_ENV, "")
    if is_databricks_ai_gateway_url(base_url):
        terminal_env[_CLAUDE_CODE_CUSTOM_HEADERS_ENV] = with_gateway_attribution_lines(
            terminal_env[_CLAUDE_CODE_CUSTOM_HEADERS_ENV]
            if _CLAUDE_CODE_CUSTOM_HEADERS_ENV in terminal_env
            else os.environ.get(_CLAUDE_CODE_CUSTOM_HEADERS_ENV),
            CLAUDE_CODE_AGENT,
            via_ug=is_ug_route(base_url),
            client_surface=client_surface,
        )
    if _ambient_env_is_non_anthropic_gateway(configured_base_url):
        terminal_env[_CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK_ENV] = "1"
    # A user-provided env file keeps priority; it replaces the tmux scrub.
    if _CLAUDE_CODE_ENV_FILE_ENV not in terminal_env and not os.environ.get(
        _CLAUDE_CODE_ENV_FILE_ENV
    ):
        terminal_env[_CLAUDE_CODE_ENV_FILE_ENV] = claude_tool_env_file()
    if _CLAUDE_CODE_API_TIMEOUT_ENV not in terminal_env and not os.environ.get(
        _CLAUDE_CODE_API_TIMEOUT_ENV
    ):
        from omnigent.spec.types import RetryPolicy

        retry_env = RetryPolicy().claude_cli.env()
        terminal_env[_CLAUDE_CODE_API_TIMEOUT_ENV] = retry_env[_CLAUDE_CODE_API_TIMEOUT_ENV]
    if (
        auto_compact_window is not None
        and _CLAUDE_CODE_AUTO_COMPACT_WINDOW_ENV not in terminal_env
        and not os.environ.get(_CLAUDE_CODE_AUTO_COMPACT_WINDOW_ENV)
    ):
        terminal_env[_CLAUDE_CODE_AUTO_COMPACT_WINDOW_ENV] = str(auto_compact_window)
    # A raw credential can override the helper or open Claude's API-key menu.
    for name in native_claude_auth_env_unset(claude_config):
        if name in terminal_env:
            raise RuntimeError(
                "native-claude: apiKeyHelper is configured but the terminal env "
                f"carries a raw {name}; the credential must reach "
                "Claude Code via the helper, not the environment."
            )
    return terminal_env


def _mark_startup_step(
    startup_profiler: StartupProfiler,
    label: str,
    *,
    startup_progress: RunnerStartupProgress | None = None,
    progress_message: str | None = None,
    detail: str | None = None,
) -> None:
    """
    Record a startup phase for diagnostics and optional user progress.

    :param startup_profiler: Profiler receiving timing marks.
    :param label: Short phase label, e.g. ``"creating daemon claude session"``.
    :param startup_progress: Optional active progress renderer. ``None``
        means the phase is only recorded in the profiler.
    :param progress_message: Optional user-facing progress message,
        e.g. ``"Creating Claude session..."``. ``None`` keeps this
        mark out of the normal startup display.
    :param detail: Optional profiler detail, e.g. ``"runner=runner_abc123"``.
    :returns: None.
    """
    startup_profiler.mark(label, detail=detail)
    if startup_progress is not None and progress_message is not None:
        startup_progress.update(progress_message)


def run_claude_native(
    *,
    server: str | None,
    session_id: str | None,
    extra_args: tuple[str, ...] | None = None,
    claude_args: tuple[str, ...] | None = None,
    resume_picker: bool = False,
    prompt: str | None = None,
    command: str = _DEFAULT_CLAUDE_COMMAND,
    use_claude_config: bool = False,
    auto_open_conversation: bool = False,
    startup_profiler: StartupProfiler | None = None,
    project_id: str | None = None,
) -> None:
    """
    Launch Claude Code in an Omnigent terminal and attach locally.

    :param server: Optional remote Omnigent server URL. ``None`` starts a
        local Omnigent server using the existing chat server machinery.
    :param session_id: Optional existing session to bind and reuse,
        e.g. ``"conv_abc123"``. ``None`` creates a new bundled
        session.
    :param claude_args: Args after ``claude``, e.g.
        ``("--dangerously-skip-permissions",)``. Stray ``--resume`` /
        ``-r`` is stripped defensively (Omnigent owns resume).
    :param resume_picker: ``True`` runs the claude-native picker
        once the server is reachable; ``False`` keeps the existing
        ``session_id``-or-fresh-session behavior.
    :param prompt: Optional prompt for the TUI, e.g.
        ``"review the last commit"``. Remote launches queue it as a
        message after preparing the terminal, including on explicit resume.
        Local launches pass it as one leading positional argv entry.
        ``None`` starts the TUI empty.
    :param command: Executable to run in the terminal resource,
        e.g. ``"claude"``. Kept off the public CLI surface so v0
        always exposes Claude Code, while tests can supply a fake
        executable.
    :param use_claude_config: When ``True``, skip Databricks/ucode auth
        and let Claude use its own existing ``~/.claude/`` configuration.
    :param auto_open_conversation: When ``True``, open the
        browser conversation URL after the session is prepared.
    :param startup_profiler: Optional shared startup profiler from the
        Click command. ``None`` creates one from
        ``OMNIGENT_CLAUDE_STARTUP_PROFILE``.
    :param project_id: Project to file a new session in, e.g.
        ``"proj_abc123"``. Requires *server*; ignored when resuming.
    :returns: None after the attach session ends.
    :raises click.ClickException: If setup, launch, or attach fails.
    """
    if project_id is not None and server is None:
        raise click.ClickException("Filing a Claude session in a project requires a server.")
    claude_args = _normalize_extra_args(
        extra_args=extra_args, legacy_args=claude_args, legacy_param="claude_args"
    )
    startup_profiler = startup_profiler or StartupProfiler.from_env(
        name="omnigent claude",
        env_var=_CLAUDE_STARTUP_PROFILE_ENV_VAR,
    )
    startup_profiler.mark("native launch entered")
    resolved_command = command.strip()
    if not resolved_command:
        raise click.ClickException("Claude command must not be empty.")
    startup_profiler.mark("checking local tools")
    _preflight_local_tools(resolved_command)
    startup_profiler.mark("local tools ready")
    sanitized_args = _strip_resume_from_claude_args(claude_args)
    prompt = prompt if prompt and prompt.strip() else None
    startup_profiler.mark("claude args normalized")
    # Resolve the launch config across all offerings: a configured provider
    # (configure harnesses), the Databricks ucode profile, or Claude's own
    # login — so `omnigent claude` honors the provider selection just like
    # the in-process claude-sdk harness. ``use_claude_config`` forces the
    # CLI's own ~/.claude config (skips all of it).
    startup_profiler.mark("resolving claude config")
    claude_config = None if use_claude_config else resolve_native_claude_config(spec=None)
    startup_profiler.mark(
        "claude config resolved",
        detail="native config" if claude_config is not None else "claude cli config",
    )

    with TemporaryDirectory(prefix="omnigent-claude-native-") as tmpdir:
        spec_path = _materialize_claude_agent_spec(Path(tmpdir))
        startup_profiler.mark("agent spec materialized")
        if server is None:
            # Keep the one-shot local prompt ahead of variadic flag values.
            local_args = (prompt, *sanitized_args) if prompt is not None else sanitized_args
            _run_with_local_server(
                spec_path,
                session_id=session_id,
                resume_picker=resume_picker,
                claude_args=local_args,
                command=resolved_command,
                claude_config=claude_config,
                auto_open_conversation=auto_open_conversation,
                startup_profiler=startup_profiler,
            )
        else:
            # The daemon-spawned runner launches ``claude`` itself and
            # derives the ucode config from the provider config, so the
            # remote path takes neither ``command`` nor ``claude_config``.
            _run_with_remote_server(
                server.rstrip("/"),
                spec_path,
                session_id=session_id,
                resume_picker=resume_picker,
                claude_args=sanitized_args,
                prompt=prompt,
                auto_open_conversation=auto_open_conversation,
                startup_profiler=startup_profiler,
                project_id=project_id,
            )


def _resolve_session_id_for_resume(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str | None,
    resume_picker: bool,
) -> str | None:
    """
    Translate the CLI's resume inputs into a concrete session id.

    The picker is scoped to claude-native conversations.

    :param base_url: Omnigent server base URL.
    :param headers: HTTP auth headers; ``{}`` for local server.
    :param session_id: Explicit ``--resume <id>``; wins over the picker
        and is never host-filtered (diagnostics / migration workflows).
    :param resume_picker: ``True`` for bare ``--resume`` (no value).
    :returns: Conversation id, or ``None`` for "start fresh" / picker cancelled.
    :raises click.ClickException: Picker requested but the session list
        could not be fetched (a persistent rate-limit, an auth/server
        failure, …) or the local host identity is mis-configured — a
        concise error, never a raw SDK traceback.
    """
    if session_id is not None:
        return session_id
    if not resume_picker:
        return None
    # Deferred — omnigent_client / repl pull in heavy graphs we don't want at startup.
    from omnigent_client import OmnigentError

    from omnigent.cli_auth import open_sdk_client
    from omnigent.host.identity import load_host_identity_if_present
    from omnigent.repl._resume_picker import pick_conversation_by_wrapper_label_from_sdk

    # Native transcript / workspace state is host-local, so the picker
    # scopes to sessions bound to THIS machine's host id. Read-only
    # lookup: a machine that never registered as a host has no id and
    # the picker lists unfiltered rather than minting an identity here.
    # A mis-configured identity (only one of the launch env vars set)
    # raises ValueError — keep that concise too.
    try:
        identity = load_host_identity_if_present()
    except ValueError as exc:
        raise click.ClickException(
            f"Could not resolve this machine's host identity: {exc}"
        ) from exc
    invoking_host_id = identity.host_id if identity is not None else None

    async def _drive() -> str | None:
        async with open_sdk_client(base_url, headers=headers if headers else None) as client:
            return await pick_conversation_by_wrapper_label_from_sdk(
                client,
                wrapper_value=_WRAPPER_LABEL_VALUE,
                agent_name=_AGENT_NAME,
                host_id=invoking_host_id,
            )

    try:
        return asyncio.run(_drive())
    except OmnigentError as exc:
        raise click.ClickException(f"Could not list sessions to resume: {exc}") from exc


def _align_working_directory_with_session(
    session_id: str,
    *,
    base_url: str | None = None,
    headers: dict[str, str] | None = None,
) -> None:
    """
    Resolve cwd mismatch before resuming a Claude-native session.

    Claude Code's ``--resume <claude_sid>`` (which the cold-resume
    path injects -- see :func:`_resolve_cold_resume_args`) requires
    the cwd of the resumed invocation to match the cwd of the
    original session. If they differ, Claude exits immediately on
    launch. The wrapper records the launch cwd in client-side
    persistent state at session creation (see
    :mod:`omnigent.harnesses.claude_native.state`); this helper reads it back
    on resume and asks the user whether to switch cwd, move Claude's
    transcript into the current cwd, or leave without resuming.

    The state is **client-side and per-user**, not server-side, so:

    * A user resuming on the same machine they created the session
      on gets the chdir prompt; this is the common path.
    * A user resuming from a different machine has no recorded
      state for this conv id locally -- the helper silently
      proceeds (no prompt) and Claude will likely exit, at which
      point the user knows to start a fresh session. The wrapper
      cannot fabricate the cwd; only the original client knew it.

    Decision table:

    - **No state recorded**: silent no-op. Either a legacy session
      created before this tracking landed, or a session created on
      a different machine. Echoing a hint here would be noisy on
      every legacy resume; the user finds out via Claude's own
      "session not found / cwd mismatch" message if it matters.
    - **Recorded cwd matches current cwd**: silent no-op.
    - **Recorded cwd differs, recorded path exists**: offer
      ``switch`` (default), ``move``, or ``leave``. ``switch``
      mutates process cwd. ``move`` copies Claude's transcript
      into the current cwd's Claude project directory and updates the
      client-side launch state. ``leave`` cancels the resume before
      Claude can crash on the cwd mismatch.
    - **Recorded cwd differs, recorded path missing**: offer
      ``move`` when the Claude transcript can still be found;
      otherwise fail loud with a :class:`click.ClickException`.

    :param session_id: Resolved Omnigent conversation id, e.g.
        ``"conv_abc123"``.
    :param base_url: Omnigent server base URL used to look up Claude's
        external session id for redirect, e.g. ``"http://127.0.0.1:6767"``.
        ``None`` means redirect is unavailable.
    :param headers: HTTP auth headers for *base_url*, e.g.
        ``{"Authorization": "Bearer ..."}``. ``None`` is treated as
        no headers.
    :returns: None. Side-effect-only -- the cwd is mutated when
        the user chooses ``switch``; Claude state is moved when the
        user chooses ``move``.
    :raises click.ClickException: When no viable switch or move path
        exists, when moving fails, or when the user leaves.
    """
    state = read_launch_state(session_id)
    if state is None:
        return
    current = Path.cwd().resolve()
    recorded_path = Path(state.working_directory).resolve()
    if current == recorded_path:
        return
    external_session_id = _fetch_external_session_id_for_redirect(
        base_url=base_url,
        headers=headers or {},
        session_id=session_id,
    )
    redirect_available = _redirect_available(external_session_id)
    if not recorded_path.is_dir() and not redirect_available:
        raise click.ClickException(
            f"Session {session_id} was created in {recorded_path}, but that "
            f"directory no longer exists and Claude transcript "
            f"{external_session_id or '<unknown>'!r} was not found locally. "
            f"Recreate or move the project back before resuming."
        )
    action = _prompt_resume_workspace_action(
        recorded_path=recorded_path,
        current=current,
        redirect_available=redirect_available,
    )
    if action == _RESUME_ACTION_SWITCH:
        _switch_to_recorded_working_directory(recorded_path)
        return
    if action == _RESUME_ACTION_MOVE:
        if external_session_id is None:
            raise click.ClickException(
                "Cannot move Claude transcript: no external session id was found."
            )
        _redirect_claude_transcript_to_current_project(
            session_id=session_id,
            external_session_id=external_session_id,
            current=current,
        )
        return
    raise click.ClickException("Resume cancelled.")


def _prompt_resume_workspace_action(
    *,
    recorded_path: Path,
    current: Path,
    redirect_available: bool,
) -> str:
    """
    Ask how to handle a Claude resume cwd mismatch.

    :param recorded_path: Recorded launch cwd, already resolved.
    :param current: Current cwd, already resolved.
    :param redirect_available: Whether a local Claude transcript for
        the session was found and can be moved into *current*.
    :returns: One of ``"switch"``, ``"move"``, or ``"leave"``.
    """
    options = _resume_workspace_action_options(
        recorded_path=recorded_path,
        current=current,
        redirect_available=redirect_available,
    )
    if _stream_is_tty(sys.stdin):
        return _pick_resume_workspace_action_prompt_toolkit(
            options,
            recorded_path=recorded_path,
            current=current,
            out=sys.stderr,
            in_=sys.stdin,
        )
    return _prompt_resume_workspace_action_text(
        options,
        recorded_path=recorded_path,
        current=current,
    )


def _resume_workspace_action_options(
    *,
    recorded_path: Path,
    current: Path,
    redirect_available: bool,
) -> list[_ResumeWorkspaceActionOption]:
    """
    Build the valid actions for a cwd-mismatched resume.

    :param recorded_path: Recorded launch cwd, already resolved.
    :param current: Current cwd, already resolved.
    :param redirect_available: Whether a local Claude transcript for
        the session was found and can be moved into *current*.
    :returns: Action options in display order.
    """
    recorded_exists = recorded_path.is_dir()
    options: list[_ResumeWorkspaceActionOption] = []
    if recorded_exists:
        options.append(
            _ResumeWorkspaceActionOption(
                action=_RESUME_ACTION_SWITCH,
                label=f"Switch working directory to {recorded_path}",
            )
        )
    if redirect_available:
        options.append(
            _ResumeWorkspaceActionOption(
                action=_RESUME_ACTION_MOVE,
                label=f"Move conversation to {current}",
            )
        )
    options.append(
        _ResumeWorkspaceActionOption(
            action=_RESUME_ACTION_LEAVE,
            label="Leave",
        )
    )
    return options


def _prompt_resume_workspace_action_text(
    options: list[_ResumeWorkspaceActionOption],
    *,
    recorded_path: Path,
    current: Path,
) -> str:
    """
    Ask for a workspace action using Click's text prompt fallback.

    :param options: Selectable workspace actions in display order.
    :param recorded_path: Recorded launch cwd, already resolved.
    :param current: Current cwd, already resolved.
    :returns: Selected action, e.g. ``"switch"``.
    """
    click.echo(f"\nSession was started in: {recorded_path}", err=True)
    click.echo(f"Current working directory: {current}", err=True)
    click.echo(
        "Claude resume is directory-scoped. Choose an action:",
        err=True,
    )
    for option in options:
        click.echo(f"  {option.action:<6} - {option.label}", err=True)
    action = click.prompt(
        "Resume action",
        type=click.Choice([option.action for option in options]),
        default=options[0].action,
        show_choices=True,
        err=True,
    )
    if not isinstance(action, str):
        raise click.ClickException("Claude resume action must be a string.")
    return action


def _pick_resume_workspace_action_prompt_toolkit(
    options: list[_ResumeWorkspaceActionOption],
    *,
    recorded_path: Path,
    current: Path,
    out: TextIO,
    in_: TextIO,
) -> str:
    """
    Run the interactive workspace action selector.

    :param options: Selectable workspace actions in display order.
    :param recorded_path: Recorded launch cwd, already resolved.
    :param current: Current cwd, already resolved.
    :param out: Output stream for prompt-toolkit rendering.
    :param in_: Input stream for prompt-toolkit keypresses.
    :returns: Selected action, e.g. ``"move"``.
    :raises KeyboardInterrupt: Propagated when the user presses
        Ctrl+C.
    """
    state = _ResumeWorkspaceActionPickerState(options=options)
    app = _resume_workspace_action_application(
        state,
        recorded_path=recorded_path,
        current=current,
        out=out,
        in_=in_,
    )
    return app.run(
        handle_sigint=False,
        set_exception_handler=False,
        in_thread=_has_running_event_loop(),
    )


def _resume_workspace_action_application(
    state: _ResumeWorkspaceActionPickerState,
    *,
    recorded_path: Path,
    current: Path,
    out: TextIO,
    in_: TextIO,
) -> Application[str]:
    """
    Build the prompt-toolkit application for the action selector.

    :param state: Mutable picker state.
    :param recorded_path: Recorded launch cwd, already resolved.
    :param current: Current cwd, already resolved.
    :param out: Output stream for prompt-toolkit rendering.
    :param in_: Input stream for prompt-toolkit keypresses.
    :returns: A :class:`prompt_toolkit.application.Application`.
    """
    from prompt_toolkit.application import Application
    from prompt_toolkit.input.defaults import create_input
    from prompt_toolkit.layout import Layout, Window
    from prompt_toolkit.output.defaults import create_output

    control = _resume_workspace_action_control(
        state,
        recorded_path=recorded_path,
        current=current,
    )
    return Application[str](
        layout=Layout(Window(content=control, wrap_lines=True, always_hide_cursor=True)),
        key_bindings=_resume_workspace_action_key_bindings(state),
        style=_resume_workspace_action_style(),
        include_default_pygments_style=False,
        full_screen=False,
        erase_when_done=False,
        input=create_input(stdin=in_),
        output=create_output(stdout=out),
    )


def _resume_workspace_action_control(
    state: _ResumeWorkspaceActionPickerState,
    *,
    recorded_path: Path,
    current: Path,
) -> FormattedTextControl:
    """
    Build the formatted-text control for the action selector.

    :param state: Mutable picker state.
    :param recorded_path: Recorded launch cwd, already resolved.
    :param current: Current cwd, already resolved.
    :returns: A :class:`prompt_toolkit.layout.controls.FormattedTextControl`.
    """
    from prompt_toolkit.layout.controls import FormattedTextControl

    return FormattedTextControl(
        lambda: _resume_workspace_action_fragments(
            state,
            recorded_path=recorded_path,
            current=current,
        ),
        focusable=True,
    )


def _resume_workspace_action_key_bindings(
    state: _ResumeWorkspaceActionPickerState,
) -> KeyBindings:
    """
    Build keybindings for the workspace action selector.

    :param state: Mutable picker state.
    :returns: A :class:`prompt_toolkit.key_binding.KeyBindings`
        instance.
    """
    from prompt_toolkit.key_binding import KeyBindings

    key_bindings = KeyBindings()
    _bind_resume_workspace_action_navigation(key_bindings, state)
    _bind_resume_workspace_action_completion(key_bindings, state)
    _bind_resume_workspace_action_interrupt(key_bindings)
    return key_bindings


def _bind_resume_workspace_action_navigation(
    key_bindings: KeyBindings,
    state: _ResumeWorkspaceActionPickerState,
) -> None:
    """
    Add movement keys to the workspace action selector.

    :param key_bindings: prompt-toolkit keybinding registry.
    :param state: Mutable picker state.
    :returns: None.
    """

    @key_bindings.add("up")
    @key_bindings.add("k")
    def _move_up(event: KeyPressEvent) -> None:
        """
        Move the highlighted action upward.

        :param event: prompt-toolkit key event.
        :returns: None.
        """
        state.move_selection(-1)
        event.app.invalidate()

    @key_bindings.add("down")
    @key_bindings.add("j")
    def _move_down(event: KeyPressEvent) -> None:
        """
        Move the highlighted action downward.

        :param event: prompt-toolkit key event.
        :returns: None.
        """
        state.move_selection(1)
        event.app.invalidate()


def _bind_resume_workspace_action_completion(
    key_bindings: KeyBindings,
    state: _ResumeWorkspaceActionPickerState,
) -> None:
    """
    Add selection and cancellation keys to the action selector.

    :param key_bindings: prompt-toolkit keybinding registry.
    :param state: Mutable picker state.
    :returns: None.
    """

    @key_bindings.add("enter")
    def _select(event: KeyPressEvent) -> None:
        """
        Select the highlighted action.

        :param event: prompt-toolkit key event.
        :returns: None.
        """
        event.app.exit(result=state.selected_action())

    @key_bindings.add("q")
    @key_bindings.add("escape")
    @key_bindings.add("c-d")
    def _leave(event: KeyPressEvent) -> None:
        """
        Leave without resuming.

        :param event: prompt-toolkit key event.
        :returns: None.
        """
        event.app.exit(result=_RESUME_ACTION_LEAVE)


def _bind_resume_workspace_action_interrupt(key_bindings: KeyBindings) -> None:
    """
    Add Ctrl+C handling to the action selector.

    :param key_bindings: prompt-toolkit keybinding registry.
    :returns: None.
    """

    @key_bindings.add("c-c")
    def _interrupt(event: KeyPressEvent) -> None:
        """
        Propagate Ctrl+C as KeyboardInterrupt.

        :param event: prompt-toolkit key event.
        :returns: None.
        """
        event.app.exit(exception=KeyboardInterrupt)


def _resume_workspace_action_style() -> Style:
    """
    Build prompt-toolkit styles for the workspace action selector.

    :returns: A :class:`prompt_toolkit.styles.Style` instance.
    """
    from prompt_toolkit.styles import Style

    return Style.from_dict(
        {
            "accent": _PICKER_ACCENT,
            "accent-bold": f"{_PICKER_ACCENT} bold",
            "muted": _PICKER_MUTED,
            "selected": f"{_PICKER_ACCENT} bold",
            "title": "bold",
        }
    )


def _resume_workspace_action_fragments(
    state: _ResumeWorkspaceActionPickerState,
    *,
    recorded_path: Path,
    current: Path,
) -> list[tuple[str, str]]:
    """
    Render the workspace action selector as prompt-toolkit fragments.

    :param state: Mutable picker state.
    :param recorded_path: Recorded launch cwd, already resolved.
    :param current: Current cwd, already resolved.
    :returns: ``(style, text)`` fragments for prompt-toolkit.
    """
    fragments: list[tuple[str, str]] = []
    _append_resume_workspace_action_header(
        fragments,
        recorded_path=recorded_path,
        current=current,
    )
    _append_resume_workspace_action_options(fragments, state)
    _append_resume_workspace_action_footer(fragments)
    return fragments


def _append_resume_workspace_action_header(
    fragments: list[tuple[str, str]],
    *,
    recorded_path: Path,
    current: Path,
) -> None:
    """
    Append the action selector header.

    :param fragments: Fragment list being built.
    :param recorded_path: Recorded launch cwd, already resolved.
    :param current: Current cwd, already resolved.
    :returns: None.
    """
    fragments.extend(
        [
            ("class:title", "Resume from another directory\n"),
            ("class:muted", "Started in: "),
            ("", f"{recorded_path}\n"),
            ("class:muted", "Current:    "),
            ("", f"{current}\n\n"),
        ]
    )


def _append_resume_workspace_action_options(
    fragments: list[tuple[str, str]],
    state: _ResumeWorkspaceActionPickerState,
) -> None:
    """
    Append selectable action rows.

    :param fragments: Fragment list being built.
    :param state: Mutable picker state.
    :returns: None.
    """
    for index, option in enumerate(state.options):
        selected = index == state.selected_index
        marker_style = "class:accent-bold" if selected else "class:muted"
        text_style = "class:selected" if selected else ""
        fragments.extend(
            [
                (marker_style, "> " if selected else "  "),
                (text_style, option.label),
                ("", "\n"),
            ]
        )


def _append_resume_workspace_action_footer(fragments: list[tuple[str, str]]) -> None:
    """
    Append the action selector keybinding footer.

    :param fragments: Fragment list being built.
    :returns: None.
    """
    fragments.extend(
        [
            ("", "\n"),
            ("class:muted", "Keys: "),
            ("class:accent-bold", "↑"),
            ("class:muted", "/"),
            ("class:accent-bold", "↓"),
            ("class:muted", " move  ·  "),
            ("class:accent-bold", "Enter"),
            ("class:muted", " select  ·  "),
            ("class:accent-bold", "Esc"),
            ("class:muted", "/"),
            ("class:accent-bold", "q"),
            ("class:muted", " leave\n"),
        ]
    )


def _has_running_event_loop() -> bool:
    """
    Return whether the current thread is already running asyncio.

    prompt-toolkit's synchronous runner calls :func:`asyncio.run` by
    default, so nested use from an active async caller has to run the
    prompt-toolkit application in a worker thread.

    :returns: ``True`` when an asyncio loop is active in this thread.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _stream_is_tty(stream: TextIO) -> bool:
    """
    Return whether *stream* is attached to a terminal.

    :param stream: Text stream to inspect, e.g. ``sys.stdin``.
    :returns: ``True`` when ``stream.isatty()`` reports a TTY.
    """
    return bool(stream.isatty())


def _switch_to_recorded_working_directory(recorded_path: Path) -> None:
    """
    Switch process cwd to *recorded_path* for Claude resume.

    :param recorded_path: Existing recorded launch cwd.
    :returns: None.
    """
    os.chdir(recorded_path)
    click.echo(f"Switched to {recorded_path}.", err=True)


def _fetch_external_session_id_for_redirect(
    *,
    base_url: str | None,
    headers: dict[str, str],
    session_id: str,
) -> str | None:
    """
    Fetch Claude's external session id for optional redirect.

    Redirect is an optional convenience layered on top of the normal
    resume path. If the lookup fails, return ``None`` and leave the
    regular switch / leave behavior available; the later cold resume
    path still performs the authoritative server validation.

    :param base_url: Omnigent server base URL, or ``None`` when unavailable.
    :param headers: HTTP headers for the Omnigent request.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :returns: Claude session id, e.g.
        ``"02857840-6362-408f-b41f-309e396ed7c6"``, or ``None``.
    """
    if base_url is None:
        return None
    try:
        with httpx.Client(
            base_url=base_url,
            headers=headers,
            timeout=10.0,
            trust_env=not is_loopback_url(base_url),
        ) as client:
            resp = client.get(f"/v1/sessions/{url_component(session_id)}")
        if resp.status_code >= 400:
            return None
        payload = resp.json()
    except Exception:
        _logger.warning(
            "failed to fetch external Claude session id for redirect; session=%s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return None
    external_session_id = payload.get("external_session_id") if isinstance(payload, dict) else None
    if not isinstance(external_session_id, str) or not external_session_id:
        return None
    return external_session_id


def _redirect_available(external_session_id: str | None) -> bool:
    """
    Return whether a Claude transcript can be redirected.

    :param external_session_id: Claude session id, or ``None``.
    :returns: ``True`` when a matching local transcript exists.
    """
    if external_session_id is None:
        return False
    return _find_claude_transcript(external_session_id) is not None


def _redirect_claude_transcript_to_current_project(
    *,
    session_id: str,
    external_session_id: str,
    current: Path,
) -> Path:
    """
    Move a Claude transcript into the current cwd's Claude project.

    The moved JSONL gets top-level ``cwd`` fields rewritten to
    *current* so Claude sees the session as belonging to the current
    project directory. The old transcript file is removed after the
    new file is safely in place; a Claude session id has exactly one
    local project owner.

    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param external_session_id: Claude session id / transcript stem,
        e.g. ``"02857840-6362-408f-b41f-309e396ed7c6"``.
    :param current: Current cwd, already resolved.
    :returns: Path to the moved transcript, or the original while a background job holds it.
    :raises click.ClickException: If the source transcript is missing
        or unsafe.
    """
    target_dir = _claude_project_dir_for_cwd(current)
    target = target_dir / f"{external_session_id}.jsonl"
    source = _find_claude_transcript(external_session_id, exclude=target)
    if source is None and target.is_file():
        redirect_launch_state(session_id, str(current))
        return target
    if source is None:
        raise click.ClickException(
            f"Claude transcript {external_session_id!r} was not found under "
            f"{_claude_projects_dir()}."
        )
    if find_background_holder(external_session_id) is not None:
        # Cold resume will rebuild a copy in the requested workspace.
        redirect_launch_state(session_id, str(current))
        click.echo("Keeping the background job's transcript; resuming a copy here.", err=True)
        return source
    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = target.with_suffix(".jsonl.tmp")
    try:
        _copy_transcript_with_cwd(source=source, target=tmp, current=current)
        os.replace(tmp, target)
        source.unlink()
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
    redirect_launch_state(session_id, str(current))
    click.echo(f"Moved Claude transcript to: {target}", err=True)
    return target


def _copy_transcript_with_cwd(
    *,
    source: Path,
    target: Path,
    current: Path,
    new_session_id: str | None = None,
    side_chat_boundary: _SideChatCloneBoundary | None = None,
) -> None:
    """
    Copy *source* JSONL to *target* while rewriting top-level cwd.

    :param source: Existing Claude transcript JSONL.
    :param target: Temporary output path.
    :param current: Current cwd to write into top-level ``cwd`` fields.
    :param new_session_id: When set, also rewrite each record's
        top-level ``sessionId`` to this value, e.g.
        ``"ca414b0e-..."``. Used by :func:`_clone_claude_transcript`
        (forked clone) so the copied transcript belongs to the
        clone's own Claude session id rather than the source's. ``None``
        (the cwd-only redirect/move path) leaves ``sessionId`` untouched.
        The ``uuid`` / ``parentUuid`` chain is preserved verbatim in
        either case. A clone also sheds the source's live background
        sub-agent launch handles (see
        :func:`_detach_cloned_background_launch`) and its ``cost-state``
        records, so the fork counts its own spend from zero; the move keeps
        both, since it is still the same session.
    :param side_chat_boundary: The hidden boundary a side chat's clone must
        carry; the record is resolved from the records as they are copied
        (one pass) and written before *target* is published, so the clone and
        its boundary appear together. ``None`` copies without one. Requires
        *new_session_id*.
    :returns: None.
    :raises click.ClickException: If a transcript line is malformed or the
        boundary cannot be written.
    :raises _SideChatCloneBoundaryDeclined: If the boundary cannot be placed
        on the copied history.
    """
    boundary_scan = None
    if side_chat_boundary is not None:
        if not new_session_id:
            raise click.ClickException(
                "A cloned side-chat boundary requires the clone's session id."
            )
        boundary_scan = _SideChatCloneBoundaryScan(side_chat_boundary, new_session_id)
    current_text = str(current)
    with source.open("r", encoding="utf-8") as src, target.open("w", encoding="utf-8") as dst:
        for line_number, line in enumerate(src, start=1):
            if not line.strip():
                dst.write(line)
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise click.ClickException(
                    f"Cannot redirect malformed Claude transcript {source}: "
                    f"line {line_number} is not valid JSON."
                ) from exc
            if isinstance(payload, dict):
                if (
                    new_session_id is not None
                    and payload.get("type") == _CLAUDE_COST_STATE_RECORD_TYPE
                ):
                    continue
                if isinstance(payload.get("cwd"), str):
                    payload["cwd"] = current_text
                if new_session_id is not None:
                    if isinstance(payload.get("sessionId"), str):
                        payload["sessionId"] = new_session_id
                    _detach_cloned_background_launch(payload)
                _sanitize_cloned_tool_result_record(payload)
                if boundary_scan is not None:
                    boundary_scan.note_record(payload, line_number)
            dst.write(json.dumps(payload, separators=(",", ":")) + "\n")
        if boundary_scan is not None:
            boundary_scan.append_to(dst, current)


def _is_background_subagent_launch(tool_use_result: object) -> bool:
    """
    Whether ``toolUseResult`` metadata is a live background sub-agent handle.

    These are the shapes Claude Code's ``--resume`` scan treats as a background
    agent still owed a ``<task-notification>``: an ``Agent`` launch with
    ``status: "async_launched"``, or a ``Skill`` fork with ``status: "forked"``
    and ``background: true``, each carrying the agent id.

    :param tool_use_result: The record's ``toolUseResult`` value.
    :returns: ``True`` for a background launch handle.
    """
    if not isinstance(tool_use_result, dict):
        return False
    if not isinstance(tool_use_result.get("agentId"), str):
        return False
    status = tool_use_result.get("status")
    return status == "async_launched" or (
        status == "forked" and tool_use_result.get("background") is True
    )


def _detach_cloned_background_launch(payload: _JsonObject) -> None:
    """
    Detach a background sub-agent launch handle from one cloned record, in place.

    On ``--resume`` Claude Code reads ``toolUseResult`` metadata for background
    agents that were launched but never reported back and treats them as
    orphaned by a process exit: it injects a failed/stopped
    ``<task-notification>`` for each (and may restart the agent), and the model
    then answers that notice in the resumed session. A clone is a new Claude
    session that cannot own the source's still-running agents, so the handle is
    replaced with the JSON-safe string form Omnigent writes for rebuilt tool
    results. The model-visible ``tool_result`` content is left as it was.

    :param payload: One decoded transcript record (mutated).
    :returns: None.
    """
    if not _is_background_subagent_launch(payload.get("toolUseResult")):
        return
    message = payload.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    result_text = ""
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict) and block.get("type") == "tool_result":
            inner = block.get("content")
            if isinstance(inner, str):
                result_text = inner
            elif inner is not None:
                result_text = json.dumps(inner, separators=(",", ":"))
            break
    payload["toolUseResult"] = _json_safe_tool_use_result(result_text)


def _sanitize_cloned_tool_result_record(payload: _JsonObject) -> None:
    """
    Repair image duplication in one copied transcript record, in place.

    A fork clone byte-copies the source JSONL, so a record written before the
    ``toolUseResult`` redaction fix would replay its base64 twice on the clone's
    first ``--resume``. Two routes: content whose payload rehydrates into an
    image block is normalized and its duplicated metadata repaired; a truncated
    payload — which cannot rehydrate — is collapsed via
    :func:`strip_unparseable_image_output` and its metadata rewritten from the
    collapsed form. That second route is the only case where a record carrying
    no recoverable payload is still touched.

    :param payload: One decoded transcript record (mutated).
    :returns: None.
    """
    message = payload.get("message")
    if not isinstance(message, dict):
        return
    content = message.get("content")
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        inner = block.get("content")
        if isinstance(inner, str):
            collapsed = strip_unparseable_image_output(inner)
            if collapsed != inner:
                # Truncated (possibly error-prefixed) image payload: the
                # placeholder replaces it in both content and metadata.
                collapsed_blocks = tool_result_content_blocks(collapsed).blocks
                if collapsed_blocks is not None:
                    block["content"] = collapsed_blocks
                    payload["toolUseResult"] = _json_safe_tool_use_result(collapsed)
                    continue
            rehydrated = tool_result_content_blocks(inner)
        elif isinstance(inner, list):
            rehydrated = blocks_from_parsed_list(inner)
        else:
            continue
        blocks = rehydrated.blocks
        if blocks is None:
            continue
        payloads = image_payloads_in_blocks(blocks)
        if rehydrated.dropped_oversized_image and not payloads:
            # Normalization dropped the payload for a placeholder, so there is
            # nothing left to search the metadata for — rewrite both from it.
            block["content"] = blocks
            payload["toolUseResult"] = json.dumps(
                _redact_binary_blocks(blocks), separators=(",", ":")
            )
            continue
        if not payloads:
            continue
        block["content"] = blocks
        _repair_cloned_tool_use_result(payload, blocks, payloads)


#: A wrapped payload's line breaks, in every spelling they reach metadata as.
#: Escape sequences must go as a unit — dropping the backslash alone would leave
#: a literal ``n`` inside the payload — and the backslash run is variable because
#: a string literal nested in another escapes each break twice.
_WRAPPED_LINE_BREAK = re.compile(r"\\+[nrtf]")
_LITERAL_NOISE = re.compile(r"[\\\s]+")


def _carries_any_payload(text: str, payloads: list[str]) -> bool:
    """
    Whether *text* still holds one of *payloads*, in any base64 spelling.

    :param text: Serialized metadata to search.
    :param payloads: Canonical base64 payloads from the structured content.
    :returns: True when a payload is present wrapped, unpadded, or verbatim.
    """
    compact = _LITERAL_NOISE.sub("", _WRAPPED_LINE_BREAK.sub("", text))
    return any(item in compact or item.rstrip("=") in compact for item in payloads)


def _blank_read_file_payload(value: object, payloads: list[str]) -> object:
    """
    Blank a duplicated payload in Claude Code's own Read metadata.

    Image and PDF Read results store ``{"type": ..., "file": {"base64": ...}}``;
    current Claude Code writes ``base64`` empty, the shape its renderer expects.

    :param value: A record's ``toolUseResult`` object.
    :param payloads: Base64 payloads present in the structured content.
    :returns: *value* with ``file.base64`` emptied, or *value* unchanged.
    """
    if not isinstance(value, dict):
        return value
    file_meta = value.get("file")
    if not isinstance(file_meta, dict):
        return value
    data = file_meta.get("base64")
    if not isinstance(data, str) or not _carries_any_payload(data, payloads):
        return value
    return {**value, "file": {**file_meta, "base64": ""}}


def _repair_cloned_tool_use_result(
    payload: _JsonObject,
    blocks: list[_JsonObject],
    payloads: list[str],
) -> None:
    """
    Remove a duplicated image payload from a cloned record's metadata.

    Rewritten only when the metadata still carries a payload present in the
    structured content. Matching is spelling-insensitive: the content blocks hold
    canonical base64 while the metadata may hold the producer's wrapped or
    unpadded original, so an exact substring test would miss the duplicate it is
    meant to find. A redacted passthrough is preferred, keeping Claude Code's Read
    metadata shape via :func:`_blank_read_file_payload`; when the payload survives
    that (a JSON string literal wrapping mixed text-plus-image, which structured
    redaction cannot reach), the canonical redacted block list replaces it.

    :param payload: The transcript record (mutated).
    :param blocks: The normalized image-bearing content blocks.
    :param payloads: Base64 payloads present in *blocks*.
    :returns: None.
    """
    tool_use_result = payload.get("toolUseResult")
    if isinstance(tool_use_result, str):
        result_text = tool_use_result
    elif isinstance(tool_use_result, (dict, list)):
        result_text = json.dumps(tool_use_result)
    else:
        return
    if not _carries_any_payload(result_text, payloads):
        return
    if isinstance(tool_use_result, str):
        candidate: object = _json_safe_tool_use_result(tool_use_result)
    else:
        candidate = _redact_binary_blocks(_blank_read_file_payload(tool_use_result, payloads))
    candidate_text = candidate if isinstance(candidate, str) else json.dumps(candidate)
    if _carries_any_payload(candidate_text, payloads):
        candidate = json.dumps(_redact_binary_blocks(blocks), separators=(",", ":"))
    payload["toolUseResult"] = candidate


def _clone_claude_transcript(
    *,
    source_external_session_id: str,
    target_external_session_id: str,
    clone_workspace: Path,
    side_chat_boundary: _SideChatCloneBoundary | None = None,
) -> Path | None:
    """
    Clone a source Claude transcript into the clone's project dir.

    Used to carry a forked claude-native session's history into the
    clone. We copy the source transcript ourselves into the clone's OWN
    project dir (``~/.claude/projects/<enc(clone_workspace)>/``) under a
    uuid we assign, rewriting per-record ``sessionId`` →
    *target_external_session_id* and ``cwd`` → *clone_workspace* (the
    ``uuid`` / ``parentUuid`` chain is preserved). The clone then
    launches plain ``--resume <target_external_session_id>``. Writing
    the file ourselves (rather than asking Claude to branch the source
    via ``--fork-session``) is what makes the worktree case work and
    avoids a double-render: the file is fully written before launch, so
    the forwarder's ``start_at_end`` seeks past the copied prefix, and
    it lives in the clone's own project dir, so cwd-scoped ``--resume``
    finds it regardless of which dir/worktree the clone runs in. See
    designs/FORK_SESSION_UX.md.

    :param source_external_session_id: The SOURCE session's Claude id /
        transcript stem to copy from, e.g.
        ``"d39070df-e10a-4de9-b078-a11b35d5b1fc"``.
    :param target_external_session_id: The uuid to assign the clone's
        copied transcript, e.g. ``"ca414b0e-..."``. Must be a safe
        transcript stem; the clone's ``external_session_id`` is set to
        this so a later relaunch resumes it via the normal cold-resume
        path.
    :param clone_workspace: The resolved directory the clone will run
        in (its worktree or same dir). Determines the destination
        project dir and the rewritten ``cwd`` value. Pass an
        already-resolved path (symlinks collapsed) so the project-dir
        encoding matches what Claude computes.
    :param side_chat_boundary: The hidden boundary a side chat's clone
        must carry after its copied history. When it cannot be placed —
        no chained record to hang it on — the clone is not written and
        ``None`` is returned, so the caller's item-history rebuild path
        takes over and inherited history is never resumed unfenced.
    :returns: Path to the written clone transcript, or ``None`` when the
        target id is unsafe, the source transcript can't be found on
        this host, or the side-chat boundary can't be placed (caller
        launches fresh / rebuilds in those cases).
    :raises click.ClickException: If the source transcript is malformed
        or the clone can't be written.
    """
    if not _CLAUDE_SESSION_ID_RE.fullmatch(target_external_session_id):
        return None
    source = _find_claude_transcript(source_external_session_id)
    if source is None:
        return None
    target_dir = _claude_project_dir_for_cwd(clone_workspace)
    target = target_dir / f"{target_external_session_id}.jsonl"
    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = target.with_suffix(".jsonl.tmp")
    try:
        _copy_transcript_with_cwd(
            source=source,
            target=tmp,
            current=clone_workspace,
            new_session_id=target_external_session_id,
            side_chat_boundary=side_chat_boundary,
        )
        os.replace(tmp, target)
    except _SideChatCloneBoundaryDeclined as exc:
        # The tmp file never became the clone, so inherited history can
        # only resume through a transcript that carries the boundary.
        _logger.warning(
            "Not cloning Claude transcript for side chat %s (%s); "
            "falling back to the item-history rebuild",
            side_chat_boundary.omnigent_session_id if side_chat_boundary else "?",
            exc,
        )
        return None
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
    return target


# Claude Code chains only these transcript record types into the conversation
# its ``--resume`` rebuilds; every other JSONL row (api-request, last-prompt,
# file-history-snapshot, cost-state, ...) is bookkeeping outside the chain.
# ``progress`` rows ride the chain but never become resume points: Claude
# Code's own checkpoint writer skips them when it tracks the live leaf.
_CLAUDE_CHAINED_RECORD_TYPES = frozenset({"user", "assistant", "system", "attachment", "progress"})
_CLAUDE_LEAF_RECORD_TYPES = _CLAUDE_CHAINED_RECORD_TYPES - {"progress"}


@dataclass(frozen=True)
class _SideChatCloneBoundary:
    """
    Inputs for the hidden boundary a side chat's cloned transcript carries.

    :param omnigent_session_id: The side chat's Omnigent conversation id,
        used with the clone's Claude session id in the boundary record's
        stable uuid.
    :param text: The boundary text, e.g. the reference-only instruction.
    :param bridge_dir: Launch bridge path identifying the attachment cache.
    """

    omnigent_session_id: str
    text: str
    bridge_dir: Path


class _SideChatCloneBoundaryDeclined(Exception):
    """The clone cannot carry the boundary, so it must not be published."""


def _parse_claude_timestamp(value: str) -> datetime | None:
    """
    Parse a Claude transcript timestamp, tolerating a missing zone.

    :param value: Timestamp string, e.g. ``"2026-11-30T10:00:01.000Z"``.
    :returns: Aware datetime (naive input is read as UTC), or ``None``.
    """
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _is_claude_compact_boundary(record: _JsonObject) -> bool:
    """Whether *record* is a ``compact_boundary`` row."""
    return record.get("type") == "system" and record.get("subtype") == "compact_boundary"


def _is_claude_fork_briefing(record: _JsonObject) -> bool:
    """Whether *record* is a fork briefing, which the loader keeps off the live leaf."""
    attachment = record.get("attachment")
    return (
        record.get("type") == "attachment"
        and isinstance(attachment, dict)
        and (attachment.get("type") == "fork_briefing")
    )


class _SideChatCloneBoundaryScan:
    """
    Resolve where a cloned transcript's hidden boundary record chains on.

    Watches each record as the clone copies it (a single pass) and mirrors the
    leaf choice Claude Code's ``--resume`` makes: the newest chained record
    when it descends from the latest ``last-prompt`` checkpoint; the
    checkpoint's own record when the checkpoint row ends the file or rewound
    mid-file (an explicit end-of-file checkpoint still agrees at load time,
    and a rewind's abandoned branch can sit later in the file); and the newest
    chained record when no usable checkpoint exists. ``compact_boundary`` rows
    and checkpoint withdrawals reset the checkpoint, as the loader does.
    ``progress`` rows and fork briefings never become the leaf.

    :param spec: The boundary the side chat's clone must carry.
    :param clone_session_id: The clone's Claude session id, for the record
        fields and the stable uuid.
    """

    def __init__(self, spec: _SideChatCloneBoundary, clone_session_id: str) -> None:
        self._spec = spec
        self._clone_session_id = clone_session_id
        self._item = _side_chat_reference_boundary_item(spec.text)
        self._boundary_uuid = _synthetic_claude_transcript_uuid(
            session_id=spec.omnigent_session_id,
            external_session_id=clone_session_id,
            item=self._item,
            index=0,
        )
        # Chained uuid -> its parentUuid; the ancestry walk needs nothing else,
        # so large tool-result payloads stream straight to the clone file.
        self._parent_links: dict[str, str | None] = {}
        self._leaf_candidates: set[str] = set()
        self._last_candidate: str | None = None
        self._last_candidate_row: int = -1
        self._checkpoint_leaf: str | None = None
        self._checkpoint_rewound = False
        self._checkpoint_explicit = False
        self._checkpoint_row: int = -1
        self._newest_timestamp: str | None = None
        self._newest_timestamp_at: datetime | None = None

    def note_record(self, record: _JsonObject, row_index: int) -> None:
        """Track one record that is about to be written into the clone."""
        if record.get("type") == "last-prompt":
            leaf = record.get("leafUuid")
            if isinstance(leaf, str) and leaf:
                self._checkpoint_leaf = leaf
                self._checkpoint_rewound = record.get("rewound") is True
                self._checkpoint_explicit = record.get("explicit") is True
                self._checkpoint_row = row_index
            elif leaf is None and record.get("explicit") is True:
                # A withdrawal clears Claude Code's checkpoint entirely.
                self._checkpoint_leaf = None
                self._checkpoint_rewound = False
                self._checkpoint_explicit = False
                self._checkpoint_row = -1
            return
        uuid = record.get("uuid")
        if not isinstance(uuid, str) or not uuid or record.get("isSidechain"):
            return
        if uuid == self._boundary_uuid:
            # Never let this clone's own boundary count as inherited history.
            return
        if record.get("type") not in _CLAUDE_CHAINED_RECORD_TYPES:
            return
        parent = record.get("parentUuid")
        self._parent_links[uuid] = parent if isinstance(parent, str) and parent else None
        if record.get("type") in _CLAUDE_LEAF_RECORD_TYPES and not _is_claude_fork_briefing(
            record
        ):
            self._leaf_candidates.add(uuid)
            self._last_candidate = uuid
            self._last_candidate_row = row_index
        timestamp = record.get("timestamp")
        if isinstance(timestamp, str):
            parsed = _parse_claude_timestamp(timestamp)
            if parsed is not None and (
                self._newest_timestamp_at is None or parsed > self._newest_timestamp_at
            ):
                self._newest_timestamp_at = parsed
                self._newest_timestamp = timestamp
        if _is_claude_compact_boundary(record):
            # The post-compaction segment starts its own chain and checkpoints.
            self._checkpoint_leaf = None
            self._checkpoint_rewound = False
            self._checkpoint_explicit = False
            self._checkpoint_row = -1

    def _reaches(self, leaf_uuid: str, ancestor_uuid: str) -> bool:
        """Whether *leaf_uuid*'s parentUuid chain passes through *ancestor_uuid*."""
        seen: set[str] = set()
        current: str | None = leaf_uuid
        while current is not None and current in self._parent_links and current not in seen:
            if current == ancestor_uuid:
                return True
            seen.add(current)
            current = self._parent_links[current]
        return False

    def resolve_leaf(self) -> str | None:
        """The record Claude resumes from once the boundary chains onto it."""
        checkpoint = self._checkpoint_leaf
        if checkpoint is not None and checkpoint in self._leaf_candidates:
            if self._last_candidate_row < self._checkpoint_row and (
                self._checkpoint_rewound or self._checkpoint_explicit
            ):
                # The checkpoint row ends the file or cut its tail off, and an
                # explicit or rewound checkpoint still agrees at load time
                # (no live row follows to reset that), so Claude resumes the
                # checkpoint's record and drops whatever sits past it.
                return checkpoint
            if self._last_candidate is not None and self._reaches(
                self._last_candidate, checkpoint
            ):
                return self._last_candidate
            return checkpoint
        return self._last_candidate

    def append_to(self, handle: TextIO, cwd: Path) -> None:
        """
        Write the boundary record after the copied history.

        Any chained record reaches the model — hidden (``isMeta``) messages
        included, which is how this boundary itself travels — so a leaf to
        chain onto is all the copied history needs to be worth fencing.

        :param handle: Open clone temp file, positioned after the last record.
        :param cwd: Resolved clone cwd recorded in the record.
        :raises _SideChatCloneBoundaryDeclined: When no chained record exists
            to hang the boundary on.
        :raises click.ClickException: When the boundary text produces no record.
        """
        leaf = self.resolve_leaf()
        if leaf is None:
            raise _SideChatCloneBoundaryDeclined(
                "the cloned history has no chained record to attach the boundary to"
            )
        record = _side_chat_reference_boundary_record(
            self._item,
            session_id=self._clone_session_id,
            record_uuid=self._boundary_uuid,
            parent_uuid=leaf,
            cwd=cwd,
            bridge_dir=self._spec.bridge_dir,
        )
        if record is None:
            raise click.ClickException(
                "The side-chat boundary text produced no transcript record."
            )
        record_timestamp = _parse_claude_timestamp(str(record.get("timestamp", "")))
        if (
            self._newest_timestamp is not None
            and record_timestamp is not None
            and self._newest_timestamp_at is not None
            and record_timestamp < self._newest_timestamp_at
        ):
            # Resume picks its starting record by newest timestamp, so a clock
            # behind the cloned history must not demote the boundary.
            record["timestamp"] = self._newest_timestamp
        handle.write(json.dumps(record, separators=(",", ":")) + "\n")


def _find_claude_transcript(
    external_session_id: str, *, exclude: Path | None = None
) -> Path | None:
    """
    Find a local Claude transcript by session id.

    :param external_session_id: Claude session id / transcript stem,
        e.g. ``"02857840-6362-408f-b41f-309e396ed7c6"``.
    :param exclude: Transcript path to ignore, e.g. the redirect
        target for the current cwd. ``None`` means include all matches.
    :returns: Transcript path, or ``None`` when absent.
    """
    if not _CLAUDE_SESSION_ID_RE.fullmatch(external_session_id):
        return None
    projects_dir = _claude_projects_dir()
    if not projects_dir.is_dir():
        return None
    matches: list[Path] = []
    filename = f"{external_session_id}.jsonl"
    excluded = exclude.resolve() if exclude is not None else None
    for project_dir in projects_dir.iterdir():
        if not project_dir.is_dir():
            continue
        candidate = project_dir / filename
        if candidate.is_file() and (excluded is None or candidate.resolve() != excluded):
            matches.append(candidate)
    if not matches:
        return None
    matches.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return matches[0]


def _claude_projects_dir() -> Path:
    """
    Return the directory Claude Code keeps its project transcripts in.

    Mirrors Claude's own resolution: ``$CLAUDE_CONFIG_DIR/projects`` when set,
    otherwise ``~/.claude/projects``.

    :returns: The projects directory (not guaranteed to exist).
    """
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() / "projects" if configured else _CLAUDE_PROJECTS_DIR


def _claude_project_dir_for_cwd(cwd: Path) -> Path:
    """
    Return Claude's project transcript directory for *cwd*.

    Claude Code stores transcripts under
    ``<projects dir>/<sanitized-cwd>/`` (see :func:`_claude_projects_dir`).
    The observed sanitizer replaces non-alphanumeric path characters with ``-``.

    :param cwd: Absolute cwd, e.g. ``Path("/home/me/repo")``.
    :returns: Claude project transcript directory.
    """
    return _claude_projects_dir() / _sanitize_claude_project_name(str(cwd))


def _sanitize_claude_project_name(path: str) -> str:
    """
    Sanitize an absolute path the way Claude names project dirs.

    :param path: Absolute path, e.g. ``"/home/me/repo"``.
    :returns: Sanitized name, e.g. ``"-home-me-repo"``.
    """
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _record_launch_for_fresh_session(session_id: str) -> None:
    """
    Persist the wrapper's current cwd as the session's launch state.

    Called on the fresh-session path after
    :func:`_prepare_claude_terminal` returns a new conversation id
    but before attaching the terminal. The recorded value drives
    the resume-time chdir prompt on subsequent invocations.

    Best-effort: a failed write is logged and swallowed. The launch
    state is a UX nicety, not a correctness primitive -- a single-
    inode write failure shouldn't crash the wrapper between session
    creation and attach (the user would be left with a usable
    session they can't terminate cleanly). The fallout from a
    missing record is just "no chdir prompt on resume", which is
    the same as a legacy session.

    :param session_id: Newly created Omnigent conversation id, e.g.
        ``"conv_abc123"``.
    :returns: None.
    """
    try:
        write_launch_state(session_id, str(Path.cwd().resolve()))
    except OSError:
        # File-system error (read-only fs, disk full, permission
        # denied). Log and proceed -- attach still works; the user
        # just won't get the chdir prompt on resume.
        _logger.warning(
            "failed to record launch state for %s",
            session_id,
            exc_info=True,
        )


def _strip_resume_from_claude_args(args: tuple[str, ...]) -> tuple[str, ...]:
    """
    Strip any stray ``--resume`` / ``-r`` (and value) from raw args.

    Defense in depth: a user routing ``--resume`` past Click (e.g.
    ``omnigent claude -- --resume <id>``) must not have it reach
    upstream Claude, which would apply it to its own session-id
    namespace.

    :param args: Raw ``claude_args`` from Click pass-through.
    :returns: Args with stray ``--resume`` / ``-r`` removed.
    """
    out: list[str] = []
    consume_value = False
    for arg in args:
        if consume_value:
            consume_value = False
            # Only swallow the next token if it looks like a value, not a flag.
            # ``-- --resume --foo`` should drop ``--resume`` but keep ``--foo``.
            if not arg.startswith("-"):
                _logger.warning("Stripped stray --resume value %r from claude args.", arg)
                continue
        if arg in ("--resume", "-r"):
            _logger.warning(
                "Stripped stray %s from claude args; use `omnigent claude --resume`.", arg
            )
            consume_value = True
            continue
        if arg.startswith(("--resume=", "-r=")):
            _logger.warning("Stripped stray %s from claude args.", arg.split("=", 1)[0])
            continue
        out.append(arg)
    return tuple(out)


@contextlib.contextmanager
def reusing_live_claude_discovery(max_age_s: float) -> Iterator[None]:
    """
    Let config resolution in this block reuse a live model discovery up to *max_age_s* old.

    :param max_age_s: Oldest discovery to reuse, e.g.
        :data:`PRELAUNCH_LIVE_DISCOVERY_MAX_AGE_S`.
    """
    token = _live_discovery_max_age_s.set(max_age_s)
    try:
        yield
    finally:
        _live_discovery_max_age_s.reset(token)


def _live_claude_catalog(profile: str, workspace_url: str) -> DatabricksClaudeCatalog:
    """
    The workspace's live Claude catalog, reusing a recent one when the caller allows.

    Concurrent resolves share one attempt; failures hold for 60 seconds before retrying.

    :param profile: Databricks CLI profile name, e.g. ``"<your-profile>"``.
    :param workspace_url: The profile's workspace URL, e.g. ``"https://example.com"``.
    :returns: The catalog from :func:`discover_databricks_claude_catalog`.
    """
    from omnigent.models.databricks_model_discovery import discover_databricks_claude_catalog
    from omnigent.runtime.credentials.databricks import resolve_databricks_workspace

    key = (profile, workspace_url)
    with _live_claude_discovery_lock:
        now = time.monotonic()
        remembered = _live_claude_discovery.get(key)
        if remembered is not None and now - remembered[0] < _live_discovery_max_age_s.get():
            return remembered[1]
        attempt = _live_claude_discovery_attempts.get(profile)
        shared_attempt = (
            attempt is not None
            and attempt.workspace_url == workspace_url
            and (
                (
                    not attempt.result.done()
                    and now - attempt.started_at < _LIVE_DISCOVERY_ABANDON_AFTER_S
                )
                or now < attempt.retry_after
            )
        )
        if not shared_attempt:
            attempt = _ClaudeDiscoveryAttempt(workspace_url, started_at=now)
            _live_claude_discovery_attempts[profile] = attempt
    assert attempt is not None
    if shared_attempt:
        return attempt.result.result(timeout=_LIVE_DISCOVERY_WAIT_TIMEOUT_S)
    try:
        creds = resolve_databricks_workspace(profile)
        catalog = discover_databricks_claude_catalog(creds.host, creds.token)
    except Exception as exc:
        attempt.retry_after = time.monotonic() + _FAILED_LIVE_DISCOVERY_HOLD_S
        attempt.result.set_exception(exc)
        raise
    except BaseException as exc:
        attempt.result.set_exception(exc)
        raise
    with _live_claude_discovery_lock:
        if _live_claude_discovery_attempts.get(profile) is attempt:
            _live_claude_discovery[key] = (time.monotonic(), catalog)
    attempt.result.set_result(catalog)
    return catalog


def _ucode_config_for_profile(
    profile: str | None,
    *,
    refresh_models: bool = True,
) -> ClaudeNativeUcodeConfig | None:
    """
    Resolve native Claude Code launch config from ucode state.

    The profile remains the explicit workspace selector. If no
    profile is selected, or the profile has no matching ucode state,
    the native wrapper leaves Claude Code's normal provider
    configuration alone.

    :param profile: Databricks CLI profile name, e.g.
        ``"<your-profile>"``.
    :param refresh_models: Query Databricks for the workspace's current Claude
        model services before building the launch config. Tests and non-launch
        lookups may disable it to use the cached ucode mapping directly.
    :returns: Ucode-derived launch config, or ``None`` when no matching
        ucode state exists.
    :raises click.ClickException: If the selected workspace has a
        malformed Claude ucode agent entry.
    """
    if not profile:
        return None

    from omnigent.onboarding.databricks_config import get_workspace_url_for_profile
    from omnigent.onboarding.ucode_state import read_ucode_state

    workspace_url = get_workspace_url_for_profile(profile)
    if workspace_url is None:
        return None
    workspace_state = read_ucode_state(workspace_url)
    if workspace_state is None:
        return None
    agent_state = workspace_state.agent(_UCODE_CLAUDE_AGENT_NAME)
    if agent_state is None:
        raise click.ClickException(
            f"ucode state for profile {profile!r} does not include a Claude agent entry. "
            f"Run `{cli_invocation()} setup --internal-beta` to refresh ucode configuration."
        )

    base_url = agent_state.env.get(_ANTHROPIC_BASE_URL_ENV) or agent_state.base_url
    if base_url is None:
        base_url = agent_state.base_urls.get(_UCODE_CLAUDE_AGENT_NAME)
    if not base_url:
        raise click.ClickException(
            f"ucode state for profile {profile!r} is missing Claude base URL "
            f"({_ANTHROPIC_BASE_URL_ENV} / base_url). "
            f"Run `{cli_invocation()} setup --internal-beta` to refresh ucode configuration."
        )
    if not agent_state.auth_command:
        raise click.ClickException(
            f"ucode state for profile {profile!r} is missing Claude auth_command. "
            f"Run `{cli_invocation()} setup --internal-beta` to refresh ucode configuration."
        )

    refresh_interval_ms = (
        agent_state.auth_refresh_interval_ms or _DEFAULT_UCODE_AUTH_REFRESH_INTERVAL_MS
    )
    claude_models = dict(workspace_state.claude_models)
    routable_models: tuple[str, ...] = ()
    catalog_stale = False
    if refresh_models:
        live_models: dict[str, str] | None = None
        try:
            live_catalog = _live_claude_catalog(profile, workspace_url)
            # A copy: the fable filter below must not edit the remembered catalog.
            live_models = dict(live_catalog.families)
            routable_models = live_catalog.model_ids
        except Exception as exc:
            catalog_stale = True
            # Recoverable fallback; frames are debug-only so a TTY-mirrored
            # host console stays concise.
            _logger.warning(
                "native-claude: live Databricks model discovery failed for profile %r; "
                "using cached ucode models (%s)",
                profile,
                exc,
                exc_info=_logger.isEnabledFor(logging.DEBUG),
            )
        if live_models is not None:
            if not workspace_state.fable_enabled:
                live_models.pop("fable", None)
                routable_models = tuple(
                    model_id for model_id in routable_models if "fable" not in model_id.lower()
                )
            if not live_models:
                raise click.ClickException(
                    f"Databricks profile {profile!r} exposes no Claude model services. "
                    "Ask a workspace admin to grant access, or run `ucode configure` "
                    "after Claude models are enabled."
                )
            claude_models = live_models

    env: dict[str, str] = {
        _ANTHROPIC_BASE_URL_ENV: base_url,
        _CLAUDE_CODE_API_KEY_HELPER_TTL_ENV: str(refresh_interval_ms),
        # This path always launches in gateway mode (CLAUDE_CODE_USE_GATEWAY=1),
        # in which Claude Code negotiates the anthropic-beta set with the gateway
        # rather than sending every flag blindly — so we do NOT disable
        # experimental betas here. Disabling them also turns off MCP tool search
        # (it rides on ``advanced-tool-use``), which reloads every MCP tool
        # schema eagerly and inflates the context window. The Databricks gateway
        # now accepts the flags Claude Code sends under CLAUDE_CODE_USE_GATEWAY=1
        # (advanced-tool-use / prompt-caching-scope / advisor-tool), so the
        # earlier ``CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS`` workaround for
        # 400 "invalid beta flag" is no longer needed on this path.
        _CLAUDE_CODE_USE_GATEWAY_ENV: "1",
        # The gateway rejects the advisor tool on the Opus route, and Omnigent
        # does not offer one, so a user-set advisor model would fail every turn.
        _CLAUDE_CODE_DISABLE_ADVISOR_TOOL_ENV: "1",
        _CLAUDE_CODE_CUSTOM_HEADERS_ENV: "\n".join(
            value
            for value in (
                _DATABRICKS_CODING_AGENT_HEADER,
                agent_state.env.get(_CLAUDE_CODE_CUSTOM_HEADERS_ENV),
            )
            if value
        ),
    }
    if is_databricks_ai_gateway_url(base_url):
        env[_CLAUDE_CODE_CUSTOM_HEADERS_ENV] = with_gateway_attribution_lines(
            env[_CLAUDE_CODE_CUSTOM_HEADERS_ENV], CLAUDE_CODE_AGENT, via_ug=True
        )
    # Pin each Claude Code model-tier alias to the corresponding Databricks
    # gateway model ID so that the /model picker natively shows gateway model
    # names.  Without this Claude Code normalises the picked model to a
    # canonical Anthropic name (e.g. "claude-opus-4-7[1m]") that the
    # Databricks gateway rejects.
    for tier, env_var in _UCODE_CLAUDE_TIER_TO_ENV.items():
        model_id = claude_models.get(tier)
        if model_id:
            env[env_var] = model_id
    custom_model_id = claude_models.get(_UCODE_CLAUDE_CUSTOM_TIER)
    if custom_model_id:
        env[_ANTHROPIC_CUSTOM_MODEL_OPTION_ENV] = custom_model_id
        env[_ANTHROPIC_CUSTOM_MODEL_OPTION_NAME_ENV] = _UCODE_CLAUDE_CUSTOM_TIER_LABEL
    # Preserve the cached default's family while refreshing its version. If it
    # is unavailable, use ucode's normal family precedence (Opus, Sonnet,
    # Haiku, then opt-in Fable) before the legacy hardcoded fallback.
    configured_default = agent_state.model
    default_model: str | None = None
    if configured_default:
        normalized_default = configured_default.removesuffix("[1m]")
        default_model = next(
            (
                model_id
                for model_id in claude_models.values()
                if model_id.removesuffix("[1m]") == normalized_default
            ),
            None,
        )
        default_parts = re.split(r"[^a-z0-9]+", configured_default.lower())
        if default_model is None:
            for tier in _UCODE_CLAUDE_TIER_TO_ENV:
                if tier in default_parts and tier in claude_models:
                    default_model = claude_models[tier]
                    break
    if default_model is None:
        default_model = next(
            (
                claude_models[tier]
                for tier in ("opus", "sonnet", "haiku", "fable")
                if tier in claude_models
            ),
            None,
        )
    # When ucode caches no model and live discovery was unavailable, default it
    # so Claude Code doesn't fall back to a host-config Anthropic id the gateway
    # rejects.
    return ClaudeNativeUcodeConfig(
        env=env,
        api_key_helper=_profile_pinned_auth_command(
            agent_state.auth_command, workspace_url, profile
        ),
        model=default_model
        or configured_default
        or model_catalog.resolve_catalog_model("databricks", family="claude").model_id,
        routable_models=routable_models,
        # Databricks discovery reports ids that wrap the canonical Claude id.
        # Keep that translation here; launch consumers treat ids as opaque.
        model_overrides=served_canonical_overrides(routable_models),
        catalog_stale=catalog_stale,
    )


def _profile_pinned_auth_command(
    auth_command: str,
    workspace_url: str,
    profile: str,
) -> str:
    """Pin a Databricks-CLI token helper to the profile the config named.

    ucode writes its own token command into ``~/.ucode/state.json``, and it
    selects the workspace however ucode was configured — often by host. The
    server's router client instead authenticates as the ``kind: databricks``
    provider's named profile. When two ``~/.databrickscfg`` profiles point at
    one host, those are two different identities: re-authing one leaves the
    other's token expired, and the pane and the router disagree about whether
    the workspace is reachable. The named profile is the authority, so the
    helper is regenerated against it.

    Preference, not exclusion: the named profile may itself hold no usable
    credential (the config names ``DEFAULT`` while the user authenticated under
    another profile), so ucode's recorded command stays in the helper as the
    last resort. Without it the pane 401s on the first turn.

    Only the recognizable ``databricks auth token`` shape is rewritten — an
    enterprise deployment can configure a wholly different token command, and
    this has no business guessing at its selector.

    :param auth_command: The token command ucode recorded for this agent.
    :param workspace_url: The profile's workspace, e.g.
        ``"https://example.databricks.com"``.
    :param profile: The ``~/.databrickscfg`` profile the config named.
    :returns: The command to install as ``apiKeyHelper``.
    """
    if "databricks auth token" not in auth_command:
        return auth_command
    from omnigent.inner.databricks_executor import databricks_bearer_token_command

    pinned = databricks_bearer_token_command(workspace_url, profile)
    if pinned == auth_command:
        return auth_command
    _logger.info(
        "native-claude: pinning the token helper to Databricks profile %r "
        "(ucode's recorded command selects the workspace its own way)",
        profile,
    )
    return databricks_bearer_token_command(workspace_url, profile, fallback_command=auth_command)


def _provider_config_for_native_claude(entry: ProviderEntry) -> ClaudeNativeUcodeConfig | None:
    """Build native Claude Code launch config from a generic provider.

    The OSS counterpart to :func:`_ucode_config_for_profile`: it takes a
    resolved ``key`` / ``gateway`` / ``local`` provider serving the
    ``anthropic`` surface and injects the same knobs the native CLI needs —
    ``ANTHROPIC_BASE_URL`` plus a token ``apiKeyHelper`` and the default
    model — so a Claude Code terminal launched by ``omnigent`` routes
    through the configured provider exactly like the in-process claude-sdk
    harness does (:func:`omnigent.runtime.workflow.configure_agent_harness_with_provider`).

    :param entry: A resolved provider entry. Only ``key`` / ``gateway`` /
        ``local`` kinds serving the ``anthropic`` family produce a config.
    :returns: The launch config, or ``None`` when the provider does not
        serve the anthropic surface or carries no usable credential (the
        caller then falls back to the CLI's own login).
    """
    from omnigent.onboarding.provider_config import ANTHROPIC_FAMILY

    family = entry.family(ANTHROPIC_FAMILY)
    if family is None:
        _logger.warning(
            "native-claude: provider %r is the Claude default but does not serve the "
            "anthropic surface — falling back to Claude Code's own login.",
            entry.name,
        )
        return None
    # Token delivery mirrors the claude-sdk executor: a dynamic auth_command
    # is used verbatim; a static key becomes a ``printf`` apiKeyHelper (the
    # runner env allowlist excludes ANTHROPIC_API_KEY, so the key must reach
    # Claude Code via the helper, not the environment).
    if family.auth_command:
        api_key_helper = family.auth_command
    elif family.api_key:
        api_key_helper = f"printf %s {shlex.quote(family.api_key)}"
    else:
        _logger.warning(
            "native-claude: provider %r is the Claude default but has no usable "
            "credential — falling back to Claude Code's own login.",
            entry.name,
        )
        return None
    log_info_once(
        _logger,
        "native-claude routing: provider %r (base_url=%s, model=%s)",
        entry.name,
        family.base_url,
        family.default_model,
    )
    # Pin the alias vocabulary to the entry's declared models, so ``/model``
    # and the harness probe resolve aliases inside this gateway's routable
    # set instead of falling back to canonical Anthropic ids the gateway
    # rejects. The ``models:`` map's flat tier keys (``opus``/``sonnet``/…)
    # pin their aliases directly; ``models.default`` pins its own family's
    # alias when nothing else declared that family.
    pin_env: dict[str, str] = {}
    for alias, env_var in ALIAS_MODEL_ENV_VARS.items():
        pinned = family.models.get(alias)
        if isinstance(pinned, str) and pinned.strip():
            pin_env[env_var] = pinned.strip()
    if family.default_model:
        default_alias = claude_model_alias(family.default_model, env={})
        base_alias = (default_alias or "").partition("[")[0]
        default_env_var = ALIAS_MODEL_ENV_VARS.get(base_alias)
        if default_env_var:
            pin_env.setdefault(default_env_var, family.default_model)
    # Inherited custom headers authenticate the ambient endpoint, not this provider.
    gateway_env = {_CLAUDE_CODE_CUSTOM_HEADERS_ENV: ""}
    if is_databricks_ai_gateway_url(family.base_url):
        gateway_env[_CLAUDE_CODE_DISABLE_ADVISOR_TOOL_ENV] = "1"
        gateway_env[_CLAUDE_CODE_CUSTOM_HEADERS_ENV] = with_gateway_attribution_lines(
            None, CLAUDE_CODE_AGENT, via_ug=is_ug_route(family.base_url)
        )
    return ClaudeNativeUcodeConfig(
        env={
            _ANTHROPIC_BASE_URL_ENV: family.base_url,
            **pin_env,
            **gateway_env,
            # Disable beta flags gateways reject (400 "invalid beta flag");
            # skip when CLAUDE_CODE_USE_GATEWAY=1 to keep tool search enabled.
            **(
                {_CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS_ENV: "1"}
                if os.environ.get("CLAUDE_CODE_USE_GATEWAY") != "1"
                else {}
            ),
        },
        api_key_helper=api_key_helper,
        model=family.default_model,
        # The declared models are exactly what this entry can route.
        routable_models=tuple(
            dict.fromkeys(
                [
                    *pin_env.values(),
                    *([family.default_model] if family.default_model else []),
                ]
            )
        ),
        # Record the endpoint the pre-launch picker can enumerate live; no I/O
        # happens here so session launch/resume stay off the network.
        listing_provider=model_catalog.ResolvedModelProvider(
            kind=entry.kind,
            family=ANTHROPIC_FAMILY,
            base_url=family.base_url,
            api_key=family.api_key,
            auth_command=family.auth_command,
            detail=f"provider {entry.name!r}",
        ),
    )


def _bedrock_config_for_native_claude(entry: ProviderEntry) -> ClaudeNativeUcodeConfig | None:
    """Build native Claude Code launch config for Bedrock-style gateways.

    AWS Bedrock and Bedrock-compatible gateways (like enterprise AI gateways)
    use a different set of environment variables than the standard Anthropic API:
    - ``ANTHROPIC_BEDROCK_BASE_URL`` instead of ``ANTHROPIC_BASE_URL``
    - ``AWS_BEARER_TOKEN_BEDROCK`` for the credential (a static ``api_key``
      or the resolved stdout of an ``auth_command``)
    - ``CLAUDE_CODE_USE_BEDROCK=1`` to enable Bedrock mode

    A ``base_url`` is required (it becomes ``ANTHROPIC_BEDROCK_BASE_URL``), so
    this targets gateways with an explicit endpoint; for direct AWS Bedrock,
    point it at the regional runtime endpoint
    (``https://bedrock-runtime.<region>.amazonaws.com``). The configured
    ``models.default`` must be a Bedrock model id / inference profile such as
    ``us.anthropic.claude-opus-4-5-20251101-v1:0`` — friendly aliases like
    ``claude-opus-4.5`` are rejected by Bedrock.

    An ``auth_command`` is resolved to a token once, at launch — Bedrock mode
    reads the token from the env and never re-invokes a helper — so a
    short-lived/rotating token won't refresh mid-session; prefer a long-lived
    credential for long runs.

    :param entry: A resolved provider entry with ``kind="bedrock"``.
    :returns: The launch config, or ``None`` when the provider does not serve
        the anthropic surface or carries no usable credential.
    """
    from omnigent.onboarding.provider_config import ANTHROPIC_FAMILY

    family = entry.family(ANTHROPIC_FAMILY)
    if family is None:
        _logger.warning(
            "native-claude: bedrock provider %r does not serve the anthropic surface "
            "— falling back to Claude Code's own login.",
            entry.name,
        )
        return None
    # A family carries exactly one of api_key / api_key_ref / auth_command;
    # api_key_ref is collapsed into api_key at resolution, but auth_command is
    # left for the consumer. Bedrock mode reads the token from the env and
    # ignores any apiKeyHelper, so (unlike the sibling gateway path) we resolve
    # the auth_command to a concrete token here, once, at launch.
    token = family.api_key
    if not token and family.auth_command:
        try:
            result = subprocess.run(
                ["/bin/sh", "-c", family.auth_command],
                capture_output=True,
                text=True,
                timeout=_BEDROCK_AUTH_COMMAND_TIMEOUT_S,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            # CalledProcessError / TimeoutExpired carry captured stderr; surface
            # it so a misconfigured auth_command is diagnosable. stdout (which
            # would hold the minted token) is deliberately never logged.
            stderr = getattr(exc, "stderr", None)
            _logger.warning(
                "native-claude: bedrock provider %r auth_command failed (%s)%s "
                "— falling back to Claude Code's own login.",
                entry.name,
                exc,
                f"\nstderr: {stderr.strip()}" if stderr else "",
            )
            return None
        token = result.stdout.strip()
    if not token:
        _logger.warning(
            "native-claude: bedrock provider %r has no usable credential "
            "— falling back to Claude Code's own login.",
            entry.name,
        )
        return None
    if family.default_model is None:
        _logger.warning(
            "native-claude: bedrock provider %r sets no models.default — Claude Code "
            "will choose its own default model, which is usually not enabled on a "
            "Bedrock account. Set models.default to a Bedrock inference-profile id.",
            entry.name,
        )
    log_info_once(
        _logger,
        "native-claude routing: bedrock provider %r (base_url=%s, model=%s)",
        entry.name,
        family.base_url,
        family.default_model,
    )
    return ClaudeNativeUcodeConfig(
        env={
            _ANTHROPIC_BEDROCK_BASE_URL_ENV: family.base_url,
            _AWS_BEARER_TOKEN_BEDROCK_ENV: token,
            _CLAUDE_CODE_USE_BEDROCK_ENV: "1",
            # Inherited custom headers authenticate the ambient endpoint, not Bedrock.
            _CLAUDE_CODE_CUSTOM_HEADERS_ENV: "",
            # Disable beta flags gateways reject (400 "invalid beta flag");
            # skip when CLAUDE_CODE_USE_GATEWAY=1 to keep tool search enabled.
            **(
                {_CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS_ENV: "1"}
                if os.environ.get("CLAUDE_CODE_USE_GATEWAY") != "1"
                else {}
            ),
        },
        # No apiKeyHelper: Bedrock mode authenticates from the env token above.
        model=family.default_model,
    )


def _native_claude_config_from_entry(
    entry: ProviderEntry,
    *,
    refresh_models: bool = True,
) -> ClaudeNativeUcodeConfig | None:
    """Map a resolved provider entry to a native Claude launch config.

    - ``key`` / ``gateway`` / ``local`` → provider gateway config
      (:func:`_provider_config_for_native_claude`).
    - ``bedrock`` → Bedrock-style gateway config
      (:func:`_bedrock_config_for_native_claude`).
    - ``databricks`` → the existing ucode path keyed on the provider profile.
    - ``subscription`` → use the ``claude`` CLI's login without inherited API
      credentials, or defer to Claude's configured gateway/cloud transport.

    :param entry: The resolved provider entry.
    :param refresh_models: Forwarded to the ucode path's model discovery; pass
        ``False`` for a network-free lookup.
    :returns: The launch config, or ``None`` to use Claude's own login.
    """
    from omnigent.onboarding.provider_config import (
        BEDROCK_KIND,
        DATABRICKS_KIND,
        GATEWAY_KIND,
        KEY_KIND,
        LOCAL_KIND,
    )

    if entry.kind in (KEY_KIND, GATEWAY_KIND, LOCAL_KIND):
        return _provider_config_for_native_claude(entry)
    if entry.kind == BEDROCK_KIND:
        return _bedrock_config_for_native_claude(entry)
    if entry.kind == DATABRICKS_KIND:
        log_info_once(_logger, "native-claude routing: Databricks ucode profile %r", entry.profile)
        return _ucode_config_for_profile(entry.profile, refresh_models=refresh_models)
    if managed_claude_gateway_signal()[1] or claude_ambient_transport().leaves_login():
        log_info_once(
            _logger,
            "native-claude routing: Claude Code's configured auth (provider %r)",
            entry.name,
        )
        return None
    log_info_once(
        _logger, "native-claude routing: Claude CLI login (subscription provider %r)", entry.name
    )
    return ClaudeNativeUcodeConfig(env={}, subscription_auth=True)


# Refresh cadence for the broker-backed apiKeyHelper on the managed connect
# path. The broker vends a ~1h OAuth access token; re-mint well before expiry so
# a long session never presents an expired bearer to the gateway.
_BROKER_APIKEY_HELPER_TTL_MS = 900_000


# A managed connect deployment can pin the gateway serving-endpoint model (e.g.
# ``databricks-claude-sonnet-4-6``) so sessions default to a model the workspace
# actually serves, rather than the bundled catalog default (which may name a
# family the workspace has not deployed). Mirrors the opencode gateway env var.
# Discovering the served model from the gateway is a follow-up cleanup.
_DATABRICKS_GATEWAY_MODEL_ENV = "OMNIGENT_DATABRICKS_GATEWAY_MODEL"


# Routing/model env keys the connect-broker path accepts from the *writable* ucode
# ``state.json``. An explicit allowlist (mirroring the discipline of
# ``_ucode_config_for_profile``), not a prefix match: it must exclude credential
# keys — ``ANTHROPIC_API_KEY`` (raw key + the broker apiKeyHelper hard-fails
# ``build_native_claude_terminal_env``) and ``ANTHROPIC_AUTH_TOKEN`` (would
# override the helper) — and arbitrary process env.
_CONNECT_BROKER_UCODE_ENV_ALLOWLIST = frozenset(
    {
        _ANTHROPIC_BASE_URL_ENV,
        _CLAUDE_CODE_USE_GATEWAY_ENV,
        _CLAUDE_CODE_CUSTOM_HEADERS_ENV,
        _ANTHROPIC_MODEL_ENV,
        _ANTHROPIC_DEFAULT_FABLE_MODEL_ENV,
        _ANTHROPIC_DEFAULT_OPUS_MODEL_ENV,
        _ANTHROPIC_DEFAULT_SONNET_MODEL_ENV,
        _ANTHROPIC_DEFAULT_HAIKU_MODEL_ENV,
        _ANTHROPIC_CUSTOM_MODEL_OPTION_ENV,
        _ANTHROPIC_CUSTOM_MODEL_OPTION_NAME_ENV,
    }
)


def _connect_broker_default_model() -> str | None:
    """Use only the deployment's configured gateway model as a default."""
    return os.environ.get(_DATABRICKS_GATEWAY_MODEL_ENV, "").strip() or None


def _connect_broker_claude_config() -> ClaudeNativeUcodeConfig | None:
    """Gateway config for a managed host connected via the credential broker.

    When the owner links Databricks through the connect flow, ``omnigent host``
    writes a host-only ``[omnigent]`` ``~/.databrickscfg`` profile (workspace
    host, no token), a broker sidecar, and exports ``DATABRICKS_CONFIG_PROFILE``
    — but configures no ucode / spec / global-auth provider. Without this,
    :func:`resolve_native_claude_config` finds nothing and native Claude Code
    falls back to its own login, never reaching the owner's workspace gateway.

    Bridge it: derive the gateway base URL from the profile's workspace host and
    mint the bearer on demand from the broker
    (:func:`omnigent.host.databricks_credential.broker_token_command`, which
    re-fetches the server-refreshed token each call), so Claude Code auto-connects
    to Databricks model serving as the owner and refreshes per the helper TTL.
    Returns ``None`` off the managed connect path (profile is not the host connect
    profile, or no broker sidecar is present).
    """
    from omnigent.host.databricks_credential import (
        HOST_DATABRICKS_PROFILE,
        broker_token_command,
        https_url_on_workspace_host,
    )
    from omnigent.inner.databricks_executor import _read_databrickscfg_host

    # Gate on the on-disk [omnigent] profile + broker sidecar, NOT on the
    # ``DATABRICKS_CONFIG_PROFILE`` env var: that var is deliberately stripped
    # from the runner/terminal process (a set profile makes MCP WorkspaceClients
    # prefer its cached OAuth over their own token), so keying off it misses the
    # very process that builds the Claude terminal. The host-only profile +
    # sidecar that ``configure_host_databricks`` writes are the reliable
    # managed-connect signal and survive that strip. The host-only profile holds
    # no token, so it can't reintroduce the MCP collision the strip prevents.
    workspace_host = _read_databrickscfg_host(HOST_DATABRICKS_PROFILE)
    if not workspace_host:
        return None
    api_key_helper = broker_token_command(workspace_host)
    if not api_key_helper:
        return None  # no broker sidecar → not a managed connect host
    workspace_host = workspace_host.rstrip("/")

    # Prefer the gateway config ucode generated at host boot (see
    # ``omnigent.onboarding.ucode_setup.configure_ucode_for_sandbox``): ucode owns
    # the base URL/route, coding-agent headers, and the discovered served model.
    # We still mint the bearer through our own broker ``apiKeyHelper`` and launch
    # Claude Code ourselves (bridge intact), so this consumes ucode's config
    # without ucode launching or authenticating the binary. Fall back to a
    # hand-built config when ucode wrote nothing usable (configure still running,
    # skipped, or absent).
    env = {
        _ANTHROPIC_BASE_URL_ENV: f"{workspace_host}/ai-gateway/anthropic",
        _CLAUDE_CODE_USE_GATEWAY_ENV: "1",
        _CLAUDE_CODE_DISABLE_ADVISOR_TOOL_ENV: "1",
        _CLAUDE_CODE_CUSTOM_HEADERS_ENV: _DATABRICKS_CODING_AGENT_HEADER,
    }
    model = None
    adopted_ug_route = False

    from omnigent.onboarding.ucode_state import read_ucode_state

    workspace_state = read_ucode_state(workspace_host)
    agent_state = workspace_state.agent(_UCODE_CLAUDE_AGENT_NAME) if workspace_state else None
    if agent_state is not None:
        state_base_url = agent_state.env.get(_ANTHROPIC_BASE_URL_ENV) or agent_state.base_url
        # Security: state.json is writable, and the broker bearer (apiKeyHelper)
        # is presented to whatever ANTHROPIC_BASE_URL resolves to. Only adopt
        # ucode's env/model when its base URL is HTTPS on the connected workspace
        # host (mirrors the opencode guard); otherwise keep the profile-derived
        # route rather than forwarding the bearer to an unverified origin.
        if state_base_url and https_url_on_workspace_host(state_base_url, workspace_host):
            # Adopt only the explicit routing/model keys from the writable
            # state.json — never credential keys or arbitrary process env — then
            # re-pin the base URL to the guarded value.
            allowed = {
                k: v
                for k, v in agent_state.env.items()
                if k in _CONNECT_BROKER_UCODE_ENV_ALLOWLIST
            }
            env = {**env, **allowed, _ANTHROPIC_BASE_URL_ENV: state_base_url}
            adopted_ug_route = True
            # Adopt the served model only alongside a trusted base URL.
            if agent_state.model:
                model = agent_state.model
        elif state_base_url:
            _logger.warning(
                "native-claude connect: ignoring ucode state base URL (not HTTPS on the "
                "connected workspace host) — using the profile-derived gateway route.",
            )

    if is_databricks_ai_gateway_url(env[_ANTHROPIC_BASE_URL_ENV]):
        env[_CLAUDE_CODE_CUSTOM_HEADERS_ENV] = with_gateway_attribution_lines(
            env.get(_CLAUDE_CODE_CUSTOM_HEADERS_ENV),
            CLAUDE_CODE_AGENT,
            via_ug=adopted_ug_route,
        )
    env[_CLAUDE_CODE_API_KEY_HELPER_TTL_ENV] = str(_BROKER_APIKEY_HELPER_TTL_MS)
    model = model or env.get(_ANTHROPIC_MODEL_ENV) or _connect_broker_default_model()
    return ClaudeNativeUcodeConfig(env=env, api_key_helper=api_key_helper, model=model)


def resolve_native_claude_config(
    *,
    spec: AgentSpec | None,
    refresh_models: bool = True,
) -> ClaudeNativeUcodeConfig | None:
    """Resolve the native Claude Code launch config across all offerings.

    The single entry point both native-claude launch paths use (the CLI
    ``omnigent claude`` and the runner's host-spawned auto-create), so the
    native harness honors ``omnigent setup`` exactly like the in-process
    claude-sdk harness. Precedence mirrors
    :func:`omnigent.runtime.workflow._resolve_provider_for_build`:

    1. when a *spec* is given, its resolved provider (spec ``executor.auth``
       → explicit per-family default → global ``auth:`` → ``databricks-*``
       model → ambient detection), falling back to the spec's own
       ``executor.profile`` (ucode) when it routed to legacy databricks;
    2. when spec-less (``omnigent claude``): an explicit per-family default
       → global ``auth:`` (→ ucode, or ``None`` when Claude Code managed
       gateway settings own routing) → ambient detection. A spec that pins no
       auth/profile also takes the global ``auth:`` step after step 1;
    3. otherwise ``None`` (Claude's own login).

    Credentials are controlled exclusively by the spec or by
    ``omnigent setup`` provider config — there is no CLI/env profile
    override.

    :param spec: The agent spec, or ``None`` for the bare ``omnigent
        claude`` launch.
    :param refresh_models: Query Databricks for the workspace's current Claude
        model services while resolving the ucode config. Capability checks that
        only need the routing shape pass ``False`` to stay network-free.
    :returns: The launch config, or ``None`` to use Claude's own login.
    """
    from omnigent.host.databricks_credential import api_key_auth_precludes_broker
    from omnigent.inference_config import (
        binding_for_harness,
        load_runtime_inference_config,
        resolve_bound_model,
        resolve_bound_provider,
    )
    from omnigent.onboarding.ambient import claude_managed_gateway_routes
    from omnigent.onboarding.detected import effective_config_with_detected
    from omnigent.onboarding.provider_config import (
        default_provider_for_harness,
        load_config,
    )
    from omnigent.runtime.workflow import _load_global_auth, _resolve_provider_for_build
    from omnigent.spec.types import DatabricksAuth

    inference_config = load_runtime_inference_config(load_config())
    binding = binding_for_harness(inference_config, "claude-native")
    if binding is not None:
        bound = resolve_bound_provider(
            inference_config, "claude-native", spec.executor.auth if spec is not None else None
        )
        assert bound is not None
        resolve_bound_model(
            inference_config, "claude-native", spec.executor.model if spec is not None else None
        )
        resolved = _native_claude_config_from_entry(bound, refresh_models=refresh_models)
        if resolved is None:
            raise ValueError(f"Configured provider {bound.name!r} cannot route Claude Code.")
        if binding.model_allowlist is not None:
            resolved = replace(resolved, routable_models=binding.model_allowlist)
        return resolved

    # 1. Spec-driven: reuse the harness routing precedence verbatim. A
    #    non-None entry decides the config (including None for CLI-owned
    #    transports); a None entry means the spec routed to databricks /
    #    global auth → fall back to the spec's own ucode profile.
    if spec is not None:
        entry = _resolve_provider_for_build(
            spec, harness_type="claude-sdk", actual_harness="claude-native"
        )
        if entry is not None:
            return _native_claude_config_from_entry(entry, refresh_models=refresh_models)
        ucode_config = _ucode_config_for_profile(
            spec.executor.profile, refresh_models=refresh_models
        )
        if ucode_config is not None:
            return ucode_config
        if spec.executor.auth is None and not (
            spec.executor.profile or spec.executor.config.get("profile")
        ):
            # A spec that pins no route must match the spec-less New Chat
            # preview (step 2), which also routes a global databricks ``auth:``.
            global_auth = _load_global_auth()
            if isinstance(global_auth, DatabricksAuth):
                if claude_managed_gateway_routes(_managed_settings_paths()):
                    return None
                ucode_config = _ucode_config_for_profile(
                    global_auth.profile, refresh_models=refresh_models
                )
                if ucode_config is not None:
                    return ucode_config
        # The spec named no provider and no usable ucode profile — fall through to
        # the managed-connect-host broker fallback (step 4) rather than giving up.
    else:
        # 2. Spec-less (omnigent claude): explicit default wins first.
        explicit = load_config()
        entry = default_provider_for_harness(explicit, "claude-sdk")
        if entry is not None:
            return _native_claude_config_from_entry(entry, refresh_models=refresh_models)
        # A global databricks auth block → ucode.
        global_auth = _load_global_auth()
        if isinstance(global_auth, DatabricksAuth):
            if claude_managed_gateway_routes(_managed_settings_paths()):
                # Claude Code's managed settings override any env we pass, so a
                # ucode route would only mislabel where inference goes.
                return None
            return _ucode_config_for_profile(global_auth.profile, refresh_models=refresh_models)
        if global_auth is not None:
            # A global api_key auth: let Claude's own login handle it (parity
            # with the subscription path); the in-process harness would inject
            # it, but the native CLI uses its configured account.
            return None
        # 3. Ambient detection (first run without configure).
        entry = default_provider_for_harness(
            effective_config_with_detected(explicit), "claude-sdk"
        )
        if entry is not None:
            return _native_claude_config_from_entry(entry, refresh_models=refresh_models)
    # 4. Managed connect host: no provider config, but the host linked Databricks
    #    via the connect flow (host-only [omnigent] profile + broker sidecar).
    #    Route Claude Code through the owner's gateway, minting via the broker —
    #    unless an explicit API key (spec-level or global) is configured, which
    #    Claude's own login threads and must not be silently rerouted (the
    #    spec-less branch returns None above for the same reason; this covers the
    #    spec branch, where _resolve_provider_for_build also returns None for it).
    if not api_key_auth_precludes_broker(spec):
        broker_config = _connect_broker_claude_config()
        if broker_config is not None:
            log_info_once(
                _logger,
                "native-claude routing: managed connect host — Databricks Unity Gateway via the "
                "credential broker (host-only [omnigent] profile + broker sidecar).",
            )
            return broker_config
    log_info_once(
        _logger,
        "native-claude routing: Claude CLI login (no provider configured for the Claude "
        "harness, no Databricks profile). Run `omnigent setup --no-internal-beta` to route "
        "through a provider.",
    )
    return None


def _materialize_claude_agent_spec(tmpdir: Path) -> Path:
    """
    Write the terminal-first session agent spec used by ``omnigent claude``.

    :param tmpdir: Temporary directory for the generated YAML file.
    :returns: Path to a generated YAML spec.
    """
    yaml_path = tmpdir / "claude-native-ui.yaml"
    raw = {
        "name": _AGENT_NAME,
        "prompt": (
            "Claude Code is running in the session terminal. Web UI messages are "
            "forwarded into that Claude Code process through the native bridge."
        ),
        "executor": {
            "harness": "claude-native",
            # Conservative pre-first-turn default; the forwarder
            # overrides it via ``external_session_usage`` once the
            # real model + ``[1m]`` alias are observed.
            "context_window": 200_000,
        },
        # Opt the native session into the child-session spawn writes
        # (sys_session_create / sys_session_send / sys_session_close)
        # so the wrapped Claude Code can author agent configs and
        # launch them as sub-agent sessions. The relay derives its
        # advertised tool set from this spec via ToolManager.
        "spawn": True,
        # Without an ``os_env`` block, the runner's filesystem APIs
        # (``/resources/environments/default/filesystem`` and siblings)
        # return 404 — see ``_require_os_env`` in
        # ``omnigent/runner/app.py``. Claude Code already operates
        # on the user's workspace with full filesystem access, so the
        # caller process / no sandbox combination matches reality and
        # enables the web UI's files panel.
        "os_env": {
            "type": "caller_process",
            "cwd": ".",
            "sandbox": {"type": "none"},
        },
        # Declare a default shell terminal so the relay advertises the
        # ``sys_terminal_*`` family to the wrapped Claude Code (the
        # relay's gate is a non-empty ``terminals:`` block on this
        # spec). Its command follows the user's ``$SHELL`` (zsh/fish/bash);
        # caller process / no sandbox matches the ``os_env`` stance above —
        # the native CLI already runs unsandboxed on the user's workspace.
        "terminals": native_shell_terminal_spec(),
    }
    yaml_path.write_text(yaml.safe_dump(raw, sort_keys=False))
    return yaml_path


def _wrapper_spec_startup_instructions(spec_path: Path) -> str:
    """Compose author instructions and stable guidance for the wrapper's session.

    Reuses :func:`omnigent.spec.load` (the same loader
    :func:`~omnigent.cli._bundle` and the server use for both an agent-image
    directory and a standalone single-file YAML) so the value matches exactly
    what ``AgentSpec.instructions`` resolves to — including the
    ``instructions:`` file precedence over ``prompt:`` — rather than
    re-reading the raw YAML ad hoc.

    :param spec_path: The generated/current wrapper agent spec (a
        standalone YAML file or an agent-image directory).
    :returns: Startup instructions, with framework guidance if the spec fails.
    """
    from omnigent.runtime.prompt import build_native_startup_instructions
    from omnigent.spec import load as load_agent_spec

    try:
        spec = load_agent_spec(spec_path, expand_env=False)
    except Exception:
        _logger.warning(
            "Could not resolve instructions from wrapper spec %s",
            spec_path,
            exc_info=True,
        )
        return build_native_startup_instructions(None)
    return build_native_startup_instructions(spec)


def _run_with_local_server(
    spec_path: Path,
    *,
    session_id: str | None,
    resume_picker: bool,
    claude_args: tuple[str, ...],
    command: str,
    claude_config: ClaudeNativeUcodeConfig | None = None,
    auto_open_conversation: bool = False,
    startup_profiler: StartupProfiler | None = None,
) -> None:
    """
    Start a local Omnigent server, launch Claude, and attach to it.

    :param spec_path: Generated Claude wrapper agent spec.
    :param session_id: Optional existing session id.
    :param resume_picker: When ``True`` and ``session_id is None``, run the picker.
    :param claude_args: Claude CLI args.
    :param command: Executable to run in the terminal resource.
    :param claude_config: Optional ucode-derived Claude Code config.
    :param auto_open_conversation: When ``True``, open the
        browser conversation URL after the session is prepared.
    :param startup_profiler: Optional startup profiler for timing
        marks. ``None`` disables output.
    :returns: None.
    """
    from omnigent.chat import (
        _bundle_agent,
        _start_local_server,
        _stop_local_server,
        _wait_for_server,
    )

    startup_profiler = startup_profiler or StartupProfiler(name="omnigent claude", enabled=False)
    startup_profiler.mark("local server selecting port")
    port, listener = local_server.reserve_local_server_port()
    startup_profiler.mark("local server port selected", detail=f"port={port}")
    try:
        server_handle = _start_local_server(spec_path, port, ephemeral=False, listener=listener)
    finally:
        # The child holds its own copy of the listening socket once spawned.
        if listener is not None:
            listener.close()
    startup_profiler.mark("local server process started")
    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_for_server(port, server_handle)
        startup_profiler.mark("local server healthy")
        resolved_session_id = _resolve_session_id_for_resume(
            base_url=base_url,
            headers={},
            session_id=session_id,
            resume_picker=resume_picker,
        )
        startup_profiler.mark(
            "session resolved",
            detail="fresh" if resolved_session_id is None else "resume",
        )
        if resolved_session_id is None and resume_picker and session_id is None:
            # Picker cancelled — exit before creating a session the user declined.
            return
        if resolved_session_id is not None:
            # Resume path: bring the wrapper's cwd in line with the
            # session's recorded launch cwd BEFORE the bundle / runner
            # / terminal-launch steps sample ``Path.cwd()``. Local
            # server is already up at this point but is cwd-
            # independent (writes to ``~/.omnigent/``), so chdiring
            # now is safe.
            _align_working_directory_with_session(
                resolved_session_id,
                base_url=base_url,
                headers={},
            )
            startup_profiler.mark("resume workspace aligned")
        with runner_startup_progress(initial_message="Preparing Claude...") as progress:
            _mark_startup_step(
                startup_profiler,
                "bundling local agent",
                startup_progress=progress,
            )
            bundle = None if resolved_session_id is not None else _bundle_agent(spec_path)
            _mark_startup_step(
                startup_profiler,
                "local agent bundle ready",
                startup_progress=progress,
            )
            _mark_startup_step(
                startup_profiler,
                "preparing local terminal",
                startup_progress=progress,
            )
            prepared = asyncio.run(
                _prepare_claude_terminal(
                    base_url=base_url,
                    headers={},
                    session_id=resolved_session_id,
                    runner_id=server_handle.runner_id,
                    session_bundle=bundle,
                    claude_args=claude_args,
                    command=command,
                    claude_config=claude_config,
                    startup_profiler=startup_profiler,
                    startup_progress=progress,
                    append_system_prompt=_wrapper_spec_startup_instructions(spec_path),
                )
            )
            _mark_startup_step(
                startup_profiler,
                "local terminal prepared",
                startup_progress=progress,
                detail=_tmux_profile_detail(prepared),
            )
        if resolved_session_id is None:
            # Fresh-session path: now that the server has assigned a
            # conv id, persist the cwd we used at create time so a
            # future ``--resume`` can detect mismatches.
            _record_launch_for_fresh_session(prepared.session_id)
            startup_profiler.mark("fresh session launch state recorded")
        click.echo(f"Web UI: {conversation_url(base_url, prepared.session_id)}", err=True)
        startup_profiler.mark("web ui url printed")
        open_conversation_link_if_enabled(
            base_url=base_url,
            conversation_id=prepared.session_id,
            enabled=auto_open_conversation,
            warn=lambda message: click.echo(message, err=True),
        )
        startup_profiler.mark("opening terminal attach")
        asyncio.run(
            _attach_with_transcript_forwarder(
                base_url=base_url,
                headers={},
                prepared=prepared,
                agent_name=_AGENT_NAME,
                attach_url=_attach_url(base_url, prepared.session_id, prepared.terminal_id),
                attach=attach_local_terminal,
                startup_profiler=startup_profiler,
            )
        )
        if resolved_session_id is None:
            active_session_id = read_active_session_id(prepared.bridge_dir) or prepared.session_id
            echo_native_resume_hint(
                native_command="claude",
                session_id=active_session_id,
            )
    finally:
        _stop_local_server(server_handle)


def _tmux_profile_detail(prepared: PreparedClaudeTerminal) -> str:
    """
    Return profile detail for the terminal attach path.

    :param prepared: Prepared Claude terminal details.
    :returns: Human-readable attach-path detail, e.g.
        ``"direct-tmux target=main"`` or ``"websocket attach"``.
    """
    if (
        isinstance(prepared.tmux_socket, Path)
        and prepared.tmux_target is not None
        and _can_attach_direct_tmux(prepared)
    ):
        return f"direct-tmux target={prepared.tmux_target}"
    if prepared.tmux_socket is not None and prepared.tmux_target is not None:
        return "websocket attach (tmux socket not local)"
    return "websocket attach"


class _AttachOutcome(Enum):
    """How a local Claude attach session ended.

    Distinguishes a user *detach* (tmux still alive, the runner should
    keep serving the web UI) from a real exit so the remote launcher
    can decide whether to tear the local runner down.

    :cvar EXITED: The user quit (stdin EOF / Ctrl-D), the terminal is
        gone, or the WS closed for a reason that ends the session. The
        launcher tears down the runner and Omnigent terminal resource.
    :cvar DETACHED: The user detached from tmux (close code 4405). The
        tmux session — and therefore Claude — is still running; the
        launcher adopts the runner so it outlives the local CLI and the
        web UI stays connected.
    """

    EXITED = "exited"
    DETACHED = "detached"


def _can_attach_direct_tmux(prepared: PreparedClaudeTerminal) -> bool:
    """
    Return whether this process can attach to the runner tmux directly.

    ``True`` only when the runner advertised a tmux socket + target, the
    socket exists on this host (so the runner shares this machine), and
    ``tmux`` is on PATH. This is the same-machine fast path: it wires the
    local TTY straight to the runner's tmux pane instead of relaying
    every keystroke over the WebSocket terminal bridge. A remote runner's
    socket won't exist locally, so this returns ``False`` and the caller
    falls back to the WebSocket attach. Mirrors the Codex wrapper's
    :func:`omnigent.harnesses.codex_native.main._can_attach_direct_tmux`.

    :param prepared: Prepared terminal details.
    :returns: ``True`` when a direct local tmux attach is possible.
    """
    return (
        prepared.tmux_socket is not None
        and prepared.tmux_target is not None
        and prepared.tmux_socket.exists()
        and shutil.which("tmux") is not None
    )


async def _attach_direct_tmux(
    socket_path: Path,
    tmux_target: str,
    *,
    startup_profiler: StartupProfiler | None = None,
) -> _AttachOutcome:
    """
    Attach the current terminal directly to the runner-owned tmux pane.

    Lower latency than the WebSocket PTY relay because there is no
    server round-trip — the local TTY drives the runner's private tmux
    server over its Unix socket. ``TMUX`` is dropped from the child
    environment so a user who runs ``omnigent claude`` from inside
    their own tmux can still attach to Omnigent' server. After the
    ``tmux attach`` child exits, a ``has-session`` probe distinguishes a
    user *detach* (session still alive → keep the Omnigent terminal resource
    live) from Claude *exiting* (session gone → caller closes the
    resource), matching the WebSocket path's 4405-vs-4404 semantics.

    :param socket_path: Runner tmux server socket path.
    :param tmux_target: tmux ``-t`` target to attach, e.g. ``"main"``.
    :param startup_profiler: Optional startup profiler for timing
        marks. ``None`` disables output.
    :returns: :attr:`_AttachOutcome.DETACHED` when the tmux session
        outlives the attach (user detached), else
        :attr:`_AttachOutcome.EXITED`.
    """
    from omnigent.terminals.ws_common import _check_pane_dead_definitive, _tmux_session_alive

    startup_profiler = startup_profiler or StartupProfiler(name="omnigent claude", enabled=False)
    env = dict(os.environ)
    env.pop("TMUX", None)
    startup_profiler.mark("starting tmux attach subprocess", detail=f"target={tmux_target}")
    process = await asyncio.create_subprocess_exec(
        "tmux",
        "-S",
        str(socket_path),
        "-f",
        os.devnull,
        "attach",
        "-t",
        tmux_target,
        env=env,
    )
    watcher: asyncio.Task[None] | None = None
    try:
        record_startup_event("terminal_attach_started")
        startup_profiler.mark("tmux attach subprocess started")

        # Poll for a dead pane in the background. With ``remain-on-exit on``,
        # the tmux session outlives the inner CLI, so attach never exits alone.
        async def _kill_when_pane_dead() -> None:
            _POLL_INTERVAL_S = 0.5
            while True:
                await asyncio.sleep(_POLL_INTERVAL_S)
                if process.returncode is not None:
                    return  # already exited naturally
                is_dead = await _check_pane_dead_definitive(str(socket_path), tmux_target)
                if is_dead is True:
                    _logger.debug("direct-tmux: pane is dead; killing tmux attach child")
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    return

        watcher = asyncio.create_task(_kill_when_pane_dead(), name="direct-tmux-pane-watcher")
        await process.wait()
        startup_profiler.mark("tmux attach subprocess exited")
        record_startup_event("terminal_attach_exited", exit_code=process.returncode)
        # Use the tri-state probe so a dead pane (session alive, pane_dead=1) is
        # treated as EXITED rather than DETACHED.
        pane_dead = await _check_pane_dead_definitive(str(socket_path), tmux_target)
        if pane_dead is True:
            return _AttachOutcome.EXITED
        if pane_dead is None:
            # Inconclusive probe — fall back to session-existence check.
            if not await _tmux_session_alive(str(socket_path), tmux_target):
                return _AttachOutcome.EXITED
        return _AttachOutcome.DETACHED
    except BaseException:
        cleanup = asyncio.create_task(
            terminate_direct_subprocess(
                process,
                terminate_timeout=_DIRECT_TMUX_ATTACH_TERMINATE_TIMEOUT_S,
                kill_timeout=_DIRECT_TMUX_ATTACH_KILL_TIMEOUT_S,
            ),
            name="direct-tmux-attach-cleanup",
        )
        await await_cleanup_task(cleanup)
        raise
    finally:
        if watcher is not None:
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass
            except Exception:  # watcher failure is secondary to attach outcome
                _logger.warning(
                    "direct-tmux pane watcher failed during attach cleanup", exc_info=True
                )


async def _attach_with_transcript_forwarder(
    *,
    base_url: str,
    headers: dict[str, str],
    prepared: PreparedClaudeTerminal,
    agent_name: str,
    attach_url: str,
    attach: _TerminalAttach,
    recover: Callable[[], Awaitable[None]] | None = None,
    auth: httpx.Auth | None = None,
    run_transcript_forwarder: bool = True,
    startup_profiler: StartupProfiler | None = None,
) -> _AttachOutcome:
    """
    Attach to the terminal and optionally mirror Claude transcript output.

    The attach is wrapped in :func:`_attach_with_reconnect` so a
    server bounce does not end the session — the local runner +
    tmux survive the bounce, and the runner's tunnel reconnects on
    its own backoff. On exit the forwarder is cancelled and the
    AP-side terminal resource is best-effort marked stopped (skipped
    on reattach — the launcher owns teardown).

    :param base_url: Omnigent server base URL.
    :param headers: Static HTTP auth headers for Omnigent requests. For
        long-lived remote sessions, ``auth`` (not ``headers``) is the
        authoritative source of the bearer token so OAuth tokens
        refresh transparently per request.
    :param prepared: Prepared terminal details.
    :param agent_name: Agent/model name for mirrored Claude output.
    :param attach_url: Terminal WebSocket URL.
    :param attach: Async attach callable, usually
        :func:`attach_local_terminal`.
    :param recover: Optional async callback invoked between attach
        attempts. ``None`` disables reconnect (local-server flow).
    :param auth: Optional httpx Auth that mints a fresh bearer token
        per request, e.g. ``_server_auth(profile)``. Forwarded to the
        transcript forwarder's HTTP client so Omnigent posts continue to
        authenticate after Databricks OAuth token expiry (~1h).
    :param run_transcript_forwarder: Whether this attach process owns
        Claude transcript forwarding. ``False`` for daemon/runner-owned
        launches, where the runner already started the forwarder for
        the same bridge and a second tailer would duplicate messages.
    :param startup_profiler: Optional startup profiler for timing
        marks. ``None`` disables output.
    :returns: How the session ended — :attr:`_AttachOutcome.DETACHED`
        when the user detached from tmux (runner kept alive), else
        :attr:`_AttachOutcome.EXITED`.
    """
    startup_profiler = startup_profiler or StartupProfiler(name="omnigent claude", enabled=False)
    # ``start_at_end`` covers both reattach (terminal still live,
    # transcript JSONL still growing) and cold resume (new terminal
    # but ``claude --resume <sid>`` reopens the prior transcript so
    # offset 0 contains turns Omnigent already has from the previous run).
    # See ``PreparedClaudeTerminal.cold_resumed`` for the duplicate-
    # broadcast hazard this avoids.
    skip_existing_transcript = prepared.reattached or prepared.cold_resumed
    forwarder: asyncio.Task[None] | None = None
    if run_transcript_forwarder:
        forwarder = asyncio.create_task(
            supervise_forwarder(
                base_url=base_url,
                headers=headers,
                session_id=prepared.session_id,
                bridge_dir=prepared.bridge_dir,
                agent_name=agent_name,
                start_at_end=skip_existing_transcript,
                auth=auth,
            ),
            name="claude-native-transcript-forwarder",
        )
        startup_profiler.mark("transcript forwarder started")
    else:
        startup_profiler.mark("transcript forwarder skipped")
    outcome = _AttachOutcome.EXITED
    try:
        if _can_attach_direct_tmux(prepared):
            # Same machine as the runner: attach straight to its tmux
            # pane for a lower-latency TTY than the WebSocket PTY relay.
            # Transcript forwarding is owned by whichever process launched
            # the terminal; this attach path only handles the TTY.
            # A remote runner's socket won't exist locally, so we take
            # the WebSocket path instead.
            if prepared.tmux_socket is None or prepared.tmux_target is None:
                # Unreachable — ``_can_attach_direct_tmux`` already
                # checked both — but narrows the types for the call below.
                raise click.ClickException("Claude tmux attach metadata was incomplete.")
            startup_profiler.mark(
                "opening direct tmux attach",
                detail=f"target={prepared.tmux_target}",
            )
            outcome = await _attach_direct_tmux(
                prepared.tmux_socket,
                prepared.tmux_target,
                startup_profiler=startup_profiler,
            )
        else:
            startup_profiler.mark("opening websocket terminal attach")
            outcome = await _attach_with_reconnect(
                attach=attach,
                attach_url=attach_url,
                headers=headers,
                recover=recover,
                session_name="Claude",
                base_url=base_url,
                session_id=prepared.session_id,
                terminal_id=prepared.terminal_id,
                bridge_dir=prepared.bridge_dir,
                close_attach_on_terminal_gone=attach is attach_local_terminal,
            )
    finally:
        if forwarder is not None:
            forwarder.cancel()
            try:
                await forwarder
            except asyncio.CancelledError:
                pass
            except Exception:
                # The forwarder is best-effort mirroring. A bug there
                # (corrupt transcript JSONL, file-system error, anything
                # uncaught in the parser) must not skip the Omnigent terminal
                # stop call below — otherwise the web UI shows a phantom
                # live terminal after the wrapper exits.
                _logger.warning(
                    "claude-native transcript forwarder raised on shutdown",
                    exc_info=True,
                )
        # On detach the tmux session — and Claude — is still running, so
        # the Omnigent terminal resource must stay live (the web UI keeps
        # rendering it). Only mark it stopped on a real exit.
        if not prepared.reattached and outcome is not _AttachOutcome.DETACHED:
            active_session_id = read_active_session_id(prepared.bridge_dir) or prepared.session_id
            await _close_claude_terminal(
                base_url=base_url,
                headers=headers,
                session_id=active_session_id,
                terminal_id=prepared.terminal_id,
            )
    return outcome


async def _attach_with_reconnect(
    *,
    attach: _TerminalAttach,
    attach_url: str,
    headers: dict[str, str],
    recover: Callable[[], Awaitable[None]] | None,
    session_name: str = "Claude",
    base_url: str | None = None,
    session_id: str | None = None,
    terminal_id: str | None = None,
    bridge_dir: Path | None = None,
    active_session_id_reader: Callable[[], str | None] | None = None,
    close_attach_on_terminal_gone: bool = False,
) -> _AttachOutcome:
    """
    Attach to the terminal WebSocket, reconnecting on transient failures.

    The loop exits on user EOF, on SIGTERM/SIGHUP, on tmux detach
    (4405 close), or when the terminal is gone (4404 close, or
    post-close probe reports missing / not-running). Other outcomes —
    connection refused, abnormal close, clean close during a server
    bounce — back off and reattach. A 1013 close, sent while the
    session's runner isn't connected, is reported once and backs off to
    a minute. ``recover=None`` disables reconnect
    entirely (the local-server flow owns the server lifecycle and has
    nothing to reconnect to); the loop runs ``attach`` once and returns.

    :param attach: One attach attempt; signature
        ``(url, *, headers) -> bool``. ``True`` = user-requested
        exit, ``False`` = WS closed for any other reason. Runtime
        callable is :func:`attach_local_terminal`.
    :param attach_url: ``ws://`` / ``wss://`` terminal-attach URL.
    :param headers: WebSocket handshake headers. Mutated in place by
        ``recover`` so the next handshake sees the refreshed bearer;
        do not rebind.
    :param recover: Optional async callback invoked between attempts
        (not before the first). ``None`` disables reconnect; the
        loop returns after one ``attach`` call. Callback exceptions
        are logged and the loop still retries.
    :param session_name: User-facing native session name used in reconnect
        messages, e.g. ``"Claude"`` or ``"Codex"``.
    :param base_url: Omnigent server URL for the post-close terminal probe;
        ``None`` disables the probe.
    :param session_id: Session/conversation id for the probe path.
    :param terminal_id: Terminal resource id for the probe path.
    :param bridge_dir: Native Claude bridge directory. When provided,
        each reconnect reads the active session id so attaches follow
        ``/clear`` terminal transfers.
    :param active_session_id_reader: Optional callback that returns
        the latest active Omnigent session id, e.g. ``"conv_new"``. This is
        used by other terminal-first wrappers that share the reconnect
        loop but store active session state outside Claude's bridge.
    :param close_attach_on_terminal_gone: When ``True``, pass a
        client-side terminal-gone watcher into
        :func:`attach_local_terminal`. The watcher closes the local
        WebSocket as soon as the terminal resource reports stopped, so
        CLI exit does not wait for delayed server-side close
        propagation.
    :returns: :attr:`_AttachOutcome.DETACHED` when the user detached
        from tmux (the runner should be kept alive); otherwise
        :attr:`_AttachOutcome.EXITED`.
    """
    delay = _ATTACH_INITIAL_RECONNECT_DELAY_S
    first_attempt = True
    waiting_shown = False
    while True:
        current_session_id = session_id
        if active_session_id_reader is not None:
            current_session_id = active_session_id_reader() or current_session_id
        elif bridge_dir is not None:
            current_session_id = read_active_session_id(bridge_dir) or current_session_id
        current_attach_url = attach_url
        if base_url is not None and current_session_id is not None and terminal_id is not None:
            current_attach_url = _attach_url(base_url, current_session_id, terminal_id)
        if not first_attempt and recover is not None:
            try:
                await recover()
            except Exception:
                _logger.warning(
                    "%s-native reconnect recovery callback raised; retrying attach anyway",
                    session_name.lower(),
                    exc_info=True,
                )
        first_attempt = False
        attach_started = _attach_clock()
        # How long an established attach lasted; a failed handshake or connect attached nothing.
        attached_for = 0.0
        unavailable_reason: str | None = None
        try:
            if (
                close_attach_on_terminal_gone
                and base_url is not None
                and current_session_id is not None
                and terminal_id is not None
            ):

                async def _terminal_gone_probe(
                    *,
                    probe_session_id: str = current_session_id,
                ) -> bool:
                    """
                    Check whether the terminal resource is gone.

                    :param probe_session_id: Session id captured for
                        this attach attempt, e.g. ``"conv_abc123"``.
                    :returns: ``True`` when the Omnigent terminal resource
                        is definitively stopped.
                    """
                    return await _is_terminal_resource_gone(
                        base_url=base_url,
                        headers=headers,
                        session_id=probe_session_id,
                        terminal_id=terminal_id,
                        timeout_s=_CLAUDE_TERMINAL_GONE_WATCH_HTTP_TIMEOUT_S,
                    )

                user_requested_exit = await attach(
                    current_attach_url,
                    headers=headers,
                    terminal_gone_probe=_terminal_gone_probe,
                )
            else:
                user_requested_exit = await attach(current_attach_url, headers=headers)
        except ConnectionClosed as exc:
            attached_for = _attach_clock() - attach_started
            if _is_terminal_detached_close(exc):
                # The user detached from tmux: the session (and Claude)
                # is still alive. Do NOT reconnect or tear anything
                # down — the caller keeps the runner serving the web UI.
                _logger.info("claude-native terminal detached (close 4405); leaving session live")
                return _AttachOutcome.DETACHED
            if _is_terminal_not_found_close(exc):
                latest_session_id = None
                if active_session_id_reader is not None:
                    latest_session_id = active_session_id_reader()
                elif bridge_dir is not None:
                    latest_session_id = read_active_session_id(bridge_dir)
                if latest_session_id and latest_session_id != current_session_id:
                    continue
                _logger.info("claude-native terminal is gone (close 4404); ending session")
                return _AttachOutcome.EXITED
            if recover is None:
                raise
            if exc.rcvd is not None and exc.rcvd.code == _WS_CLOSE_TRY_AGAIN_LATER:
                unavailable_reason = exc.rcvd.reason or "try again later"
            else:
                click.echo(
                    f"\n{session_name} session connection lost ({exc}); reconnecting...",
                    err=True,
                )
        except (WebSocketException, OSError, ConnectionError) as exc:
            if recover is None:
                raise
            click.echo(
                f"\n{session_name} session connection lost "
                f"({type(exc).__name__}: {exc}); reconnecting...",
                err=True,
            )
        else:
            attached_for = _attach_clock() - attach_started
            if user_requested_exit or recover is None:
                return _AttachOutcome.EXITED
            if base_url is not None and current_session_id is not None and terminal_id is not None:
                terminal_gone = await _is_terminal_resource_gone(
                    base_url=base_url,
                    headers=headers,
                    session_id=current_session_id,
                    terminal_id=terminal_id,
                )
                if terminal_gone:
                    _logger.info(
                        "claude-native terminal resource is gone after clean close; ending session"
                    )
                    return _AttachOutcome.EXITED
            click.echo(
                f"\n{session_name} session connection closed by server; reconnecting...",
                err=True,
            )
        if attached_for >= _ATTACH_HEALTHY_S:
            delay = _ATTACH_INITIAL_RECONNECT_DELAY_S
            waiting_shown = False
        if unavailable_reason is None:
            await _sleep(min(delay, _ATTACH_MAX_RECONNECT_DELAY_S))
            delay = min(delay * 2, _ATTACH_MAX_RECONNECT_DELAY_S)
            continue
        # The server says try again later, e.g. the runner is offline: say so once, then
        # wait longer each time, with jitter so many waiting CLIs don't redial together.
        if not waiting_shown:
            click.echo(
                f"\n{session_name} session unavailable ({unavailable_reason}); "
                "waiting to reconnect...",
                err=True,
            )
            waiting_shown = True
        await _sleep(retry_wait_seconds(None, backoff=delay))
        delay = min(delay * 2, _ATTACH_MAX_UNAVAILABLE_RECONNECT_DELAY_S)


async def _is_terminal_resource_gone(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    terminal_id: str,
    timeout_s: float = 10.0,
) -> bool:
    """
    Probe the AP-side terminal resource to detect normal exit.

    Called by :func:`_attach_with_reconnect` after a *clean* server-side
    close (the WS ended without raising). That state is ambiguous: it
    can mean a server bounce mid-session (the wrapper should retry) or
    a clean tmux exit because Claude quit (the wrapper should stop).
    The runner's terminal-attach route emits close code ``4404`` when
    the resource is already marked stopped before attach, but a
    teardown that races attach can produce a code-``1000`` bridge close.
    This GET disambiguates the two states.

    HTTP / connection errors are treated as "not gone" so a server
    that's still bouncing (probe also fails) keeps the wrapper in the
    retry loop instead of exiting prematurely. The 4404 close code
    remains the authoritative kill signal handled in
    :func:`_attach_with_reconnect`.

    :param base_url: Omnigent server base URL.
    :param headers: HTTP auth headers for the Omnigent server. Mutated in
        place by the recover callback in remote mode; passing the
        same dict reference picks up the current bearer.
    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param terminal_id: Terminal resource id, e.g.
        ``"terminal_claude_main"``.
    :param timeout_s: HTTP timeout in seconds for the probe,
        e.g. ``1.0`` for the attach-time watcher.
    :returns: ``True`` when the resource is definitively gone (404 or
        ``metadata.running is False``). ``False`` for any other
        response, including transport errors, so the loop keeps
        retrying.
    """
    path = (
        f"/v1/sessions/{url_component(session_id)}"
        f"/resources/terminals/{url_component(terminal_id)}"
    )
    from omnigent.cli_auth import open_server_client

    try:
        async with open_server_client(
            base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout_s),
        ) as client:
            resp = await client.get(path)
    except (httpx.HTTPError, OSError):
        # Server is likely still bouncing; let the loop retry the
        # attach. The eventual 4404 close (or a subsequent successful
        # attach) decides the outcome.
        return False
    if resp.status_code == 404:
        return True
    if resp.status_code != 200:
        return False
    try:
        payload = resp.json()
    except ValueError:
        return False
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        return False
    return metadata.get("running") is False


async def _sleep(seconds: float) -> None:
    """
    Stubbable indirection for :func:`asyncio.sleep` in the reconnect
    loop — see ``omnigent-testing`` skill rule 14 for why globally
    patching ``asyncio.sleep`` is banned.

    :param seconds: Delay in seconds.
    :returns: None after the sleep completes.
    """
    await asyncio.sleep(seconds)


# Stubbable clock for the reconnect loop's healthy-attach check, like :func:`_sleep`.
_attach_clock = time.monotonic


def _is_terminal_not_found_close(exc: ConnectionClosed) -> bool:
    """
    Return whether *exc* indicates the terminal resource is gone.

    The runner closes the attach WebSocket with code
    ``WS_CLOSE_TERMINAL_NOT_FOUND`` (``4404``) when there is no
    matching terminal in its resource registry — typically because
    Claude exited and the tmux session terminated. Reconnecting in
    that state would just hit the same close, so the reconnect loop
    treats this code as a terminal exit signal.

    :param exc: WebSocket close exception raised during attach.
    :returns: ``True`` when the close code matches ``4404``;
        ``False`` otherwise (including when the close code is
        unavailable, e.g. for a TCP-level disconnect).
    """
    rcvd = exc.rcvd
    if rcvd is None:
        return False
    return rcvd.code == WS_CLOSE_TERMINAL_NOT_FOUND


def _is_terminal_detached_close(exc: ConnectionClosed) -> bool:
    """
    Return whether *exc* indicates the user detached from tmux.

    The runner's terminal bridge closes the attach WebSocket with code
    ``WS_CLOSE_TERMINAL_DETACHED`` (``4405``) when the control client exits but
    the tmux pane remains alive. Unlike a 4404
    (terminal gone), this must NOT end the session: the runner keeps
    running so the web UI stays connected.

    :param exc: WebSocket close exception raised during attach.
    :returns: ``True`` when the close code matches ``4405``;
        ``False`` otherwise (including when the close code is
        unavailable, e.g. for a TCP-level disconnect).
    """
    rcvd = exc.rcvd
    if rcvd is None:
        return False
    return rcvd.code == WS_CLOSE_TERMINAL_DETACHED


async def _close_claude_terminal(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    terminal_id: str,
) -> None:
    """
    Best-effort close of the AP-side Claude terminal resource on exit.

    Issued after the local attach loop returns so subsequent web
    attaches see the resource as stopped rather than waiting on
    runner-disconnect signaling. Failures are intentionally silenced —
    the local wrapper is already exiting and a stop notification is
    not load-bearing.
    """
    path = (
        f"/v1/sessions/{url_component(session_id)}"
        f"/resources/terminals/{url_component(terminal_id)}"
    )
    from omnigent.cli_auth import open_server_client

    with contextlib.suppress(Exception):
        async with open_server_client(
            base_url, headers=headers, timeout=httpx.Timeout(10.0)
        ) as client:
            await client.delete(path)


# ── daemon-routed launch (HOST_BY_DEFAULT) ─────────────────
#
# The remote-server flow spawns the runner via the connect daemon
# (``omnigent host``) rather than this CLI: ensure the daemon, ask
# the server to launch a runner on this host, wait for it to come
# online, then wait for the runner to auto-create the Claude terminal
# (``_auto_create_claude_terminal`` in ``runner/app.py``, which also
# applies the ucode gateway auth from the runner's profile) before
# attaching. See designs/NATIVE_RUNNER_SERVER_LAUNCH.md.


async def _newest_session_error_item(
    client: httpx.AsyncClient,
    session_id: str,
) -> tuple[str, str] | None:
    """
    Return the newest persisted error item as ``(item_id, message)``.

    When a native terminal launch fails, the runner persists a
    ``type="error"`` conversation item carrying the diagnosis and the
    last captured pane output (e.g. claude's own startup error). This
    reads it so the terminal-ready wait can surface the real cause on
    the user's TTY. Best-effort: any transport failure, non-200, or
    unexpected payload yields ``None``.

    :param client: HTTP client pointed at the Omnigent server.
    :param session_id: Session id, e.g. ``"conv_abc123"``.
    :returns: The newest error item's ``(id, message)``, or ``None``
        when the session has none (or the read failed).
    """
    try:
        resp = await client.get(
            f"/v1/sessions/{url_component(session_id)}/items",
            params={"limit": 5, "order": "desc"},
            timeout=30.0,
        )
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    try:
        payload = resp.json()
    except ValueError:
        return None
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "error":
            continue
        item_id = item.get("id")
        message = item.get("message")
        if isinstance(item_id, str) and isinstance(message, str) and message:
            return item_id, message
    return None


async def _wait_for_claude_terminal_ready(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    timeout_s: float,
) -> str:
    """
    Poll until the runner has auto-created the Claude terminal.

    A daemon-spawned runner brings the terminal up itself
    (``_auto_create_claude_terminal``) once it is notified of the
    session, so the CLI waits for the resource to appear rather than
    creating it.

    A launch that dies (e.g. ``claude`` exits at argv parse) never
    produces a running terminal, but the runner does persist the
    failure as an error item with the captured pane output. The wait
    watches for an error item that lands after it started and fails
    fast with that real cause, instead of burning the full timeout and
    reporting only a generic message.

    :param client: HTTP client pointed at the Omnigent server.
    :param session_id: Session id, e.g. ``"conv_abc123"``.
    :param timeout_s: Max seconds to wait, e.g. ``60.0``.
    :returns: The terminal resource id, e.g. ``"terminal_claude_main"``.
    :raises click.ClickException: If the launch failed (with the
        runner's recorded cause) or no terminal appears in time.
    """
    deadline = asyncio.get_event_loop().time() + timeout_s
    intervals = daemon_poll_intervals()
    # Errors persisted before the wait began (e.g. a resumed session's old
    # failure) are not this launch's outcome; only fail fast on a new one.
    baseline = await _newest_session_error_item(client, session_id)
    baseline_id = baseline[0] if baseline is not None else None

    def _launch_failure(error: tuple[str, str] | None) -> str | None:
        if error is None or error[0] == baseline_id:
            return None
        return error[1]

    while asyncio.get_event_loop().time() < deadline:
        terminal_id = await _find_running_claude_terminal(client, session_id)
        if terminal_id is not None:
            return terminal_id
        failure = _launch_failure(await _newest_session_error_item(client, session_id))
        if failure is not None:
            raise click.ClickException(
                f"The runner could not start the Claude terminal for {session_id!r}:\n\n{failure}"
            )
        await asyncio.sleep(next(intervals))
    failure = _launch_failure(await _newest_session_error_item(client, session_id))
    if failure is not None:
        raise click.ClickException(
            f"The runner could not start the Claude terminal for {session_id!r}:\n\n{failure}"
        )
    raise click.ClickException(
        f"The runner did not create the Claude terminal for {session_id!r} "
        f"within {timeout_s:.0f}s."
    )


async def _wait_for_runner_online_with_startup_event(
    client: httpx.AsyncClient,
    runner_id: str,
) -> None:
    """Wait for the runner tunnel and record its actual completion time."""
    await wait_for_runner_online(client, runner_id, timeout_s=_DAEMON_RUNNER_ONLINE_TIMEOUT_S)
    record_startup_event("runner_connected")


async def _ensure_claude_terminal_on_runner(
    client: httpx.AsyncClient,
    session_id: str,
) -> None:
    """
    Ask the bound runner to ensure the session's Claude terminal exists.

    Used on the resume path: when the CLI reattaches to a session whose
    daemon runner is still online but whose terminal was torn down (the
    auto-create only fires on session-start, not on runner reuse), this
    POSTs an "ensure" request — no ``spec`` and no ``bridge_inject_dir``,
    which the runner routes to ``_auto_create_claude_terminal`` (the full
    native setup, incl. cold resume) rather than a generic launch. The
    runner makes it idempotent: it returns the live terminal if one is
    already running, so this is a cheap no-op for the common
    runner-and-terminal-still-alive resume.

    Best-effort: a failure here is not fatal — the subsequent
    :func:`_wait_for_claude_terminal_ready` poll surfaces the clear error
    if the terminal still never appears.

    :param client: HTTP client pointed at the Omnigent server.
    :param session_id: Session id, e.g. ``"conv_abc123"``.
    :returns: None.
    """
    with contextlib.suppress(httpx.HTTPError):
        await client.post(
            f"/v1/sessions/{url_component(session_id)}/resources/terminals",
            # ``ensure_native_terminal`` is the explicit signal that routes this
            # to the full claude-native auto-create (incl. cold resume) on the
            # runner. A bare ``{terminal, session_key}`` body is ambiguous with
            # a plain generic launch, so the runner keys on this marker — not on
            # the absence of ``spec``/``bridge_inject_dir``.
            json={"terminal": "claude", "session_key": "main", "ensure_native_terminal": True},
            timeout=60.0,
        )


async def _prepare_claude_terminal_via_daemon(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str | None,
    session_bundle: bytes | None,
    claude_args: tuple[str, ...],
    host_id: str,
    workspace: str,
    startup_profiler: StartupProfiler | None = None,
    startup_progress: RunnerStartupProgress | None = None,
    project_id: str | None = None,
) -> PreparedClaudeTerminal:
    """
    Create/resolve a session and bring its terminal up via the daemon.

    Unlike :func:`_prepare_claude_terminal` (which binds a CLI-spawned
    runner and POSTs the terminal itself), this persists the launch args
    on the session and lets the daemon-spawned runner bring the terminal
    up — applying those args, the persisted model, cold resume, and the
    ucode gateway auth, all runner-side. The session is created *without*
    a bridge-id label so the bridge dir keys by session id, matching the
    runner's auto-create convention. See
    designs/NATIVE_RUNNER_SERVER_LAUNCH.md.

    :param base_url: Omnigent server base URL.
    :param headers: Static HTTP auth headers for Omnigent requests.
    :param session_id: Existing session id to resume, or ``None`` to
        create a fresh session from *session_bundle*.
    :param session_bundle: Gzipped agent bundle, required when
        *session_id* is ``None``.
    :param claude_args: User pass-through ``claude`` args. ``--resume``
        is stripped (the runner derives it from the session's
        ``external_session_id``); the rest are persisted as the
        session's ``terminal_launch_args`` so the runner launches with
        them. On resume, non-empty args replace the stored set
        (last-write-wins); empty reuses the stored set.
    :param host_id: This machine's host id, e.g. ``"host_abc123"``.
    :param workspace: Absolute host path for the runner cwd, e.g.
        ``"/Users/me/proj"``.
    :param startup_profiler: Optional startup profiler for timing
        marks. ``None`` disables output.
    :param startup_progress: Optional user-visible progress renderer,
        e.g. a handle from :func:`runner_startup_progress`.
    :param project_id: Project to file a fresh session in, e.g.
        ``"proj_abc123"``. Unused when resuming *session_id*.
    :returns: Prepared terminal details (with tmux coordinates when the
        runner is local, enabling the direct-attach fast path).
    :raises click.ClickException: If any setup step fails.
    """
    from omnigent.harnesses.claude_native.bridge import bridge_dir_for_conversation_id

    startup_profiler = startup_profiler or StartupProfiler(name="omnigent claude", enabled=False)
    persist_args = list(_strip_resume_from_claude_args(claude_args))
    timeout = httpx.Timeout(30.0, read=120.0)
    async with open_daemon_client(base_url, headers, host_id, timeout=timeout) as client:
        startup_profiler.mark("daemon prepare http client ready")
        # Resuming an existing session must not re-close its terminal on
        # exit; a fresh launch owns teardown.
        reattached = session_id is not None
        fresh_session = session_id is None
        if session_id is not None:
            record_startup_event("session_resolved", session_id=session_id)
        if session_id is None:
            if session_bundle is None:
                raise click.ClickException("Creating a Claude session requires a session bundle.")
            # Session creation (POST /v1/sessions, ~2s), daemon tunnel
            # start (~2s), and host-online polling (~0.2s) are mutually
            # independent — run all three concurrently so they collapse to
            # max(session_create, daemon_start) instead of their sum.
            _mark_startup_step(
                startup_profiler,
                "creating daemon claude session and waiting for host online",
                startup_progress=startup_progress,
                progress_message="Creating Claude session...",
            )
            session_id, _ = await asyncio.gather(
                _create_claude_session(
                    client,
                    session_bundle,
                    bridge_id=None,
                    claude_args=tuple(persist_args),
                    terminal_launch_args=persist_args or None,
                    project_id=project_id,
                ),
                wait_for_host_online(client, host_id, timeout_s=_DAEMON_HOST_ONLINE_TIMEOUT_S),
            )
            _mark_startup_step(
                startup_profiler,
                "daemon claude session created and host online",
                startup_progress=startup_progress,
            )
        elif persist_args:
            # Resume with new flags: replace the stored args
            # (last-write-wins). No new flags → leave the stored set so
            # the runner reuses them.
            _mark_startup_step(
                startup_profiler,
                "persisting resume launch args",
                startup_progress=startup_progress,
                progress_message="Updating Claude session...",
            )
            await client.patch(
                f"/v1/sessions/{url_component(session_id)}",
                json={"terminal_launch_args": persist_args},
            )
            _mark_startup_step(
                startup_profiler,
                "resume launch args persisted",
                startup_progress=startup_progress,
            )
            _mark_startup_step(
                startup_profiler,
                "waiting for host online",
                startup_progress=startup_progress,
            )
            await wait_for_host_online(client, host_id, timeout_s=_DAEMON_HOST_ONLINE_TIMEOUT_S)
            _mark_startup_step(
                startup_profiler,
                "host online",
                startup_progress=startup_progress,
            )
        else:
            # Resume with no new flags: just wait for the host.
            _mark_startup_step(
                startup_profiler,
                "waiting for host online",
                startup_progress=startup_progress,
            )
            await wait_for_host_online(client, host_id, timeout_s=_DAEMON_HOST_ONLINE_TIMEOUT_S)
            _mark_startup_step(
                startup_profiler,
                "host online",
                startup_progress=startup_progress,
            )
        _mark_startup_step(
            startup_profiler,
            "launching or reusing daemon runner",
            startup_progress=startup_progress,
            progress_message="Starting runner...",
        )
        record_startup_event("runner_requested", session_id=session_id)
        runner_id = await launch_or_reuse_daemon_runner(
            client,
            host_id=host_id,
            session_id=session_id,
            workspace=workspace,
            fresh=fresh_session,
        )
        record_startup_event("session_runner_bound")
        _mark_startup_step(
            startup_profiler,
            "daemon runner launch requested",
            startup_progress=startup_progress,
            detail=f"runner={runner_id}",
        )
        if reattached:
            # Resume: runner must be online before we ask it to ensure the
            # terminal (the POST goes to the runner via the server relay).
            _mark_startup_step(
                startup_profiler,
                "waiting for runner online",
                startup_progress=startup_progress,
                progress_message="Waiting for runner...",
            )
            await _wait_for_runner_online_with_startup_event(client, runner_id)
            _mark_startup_step(
                startup_profiler,
                "daemon runner online",
                startup_progress=startup_progress,
            )
            # Resume onto an already-online daemon runner reuses it without
            # re-running the session-start auto-create, so a runner whose
            # terminal was torn down (e.g. after a ``-p`` one-shot) comes
            # back terminal-less and the wait below would time out. Ask the
            # runner to ensure the claude terminal: idempotent (returns the
            # live one if present) and otherwise auto-creates it with cold
            # resume so history is restored.
            _mark_startup_step(
                startup_profiler,
                "ensuring resumed terminal on runner",
                startup_progress=startup_progress,
                progress_message="Restoring Claude terminal...",
            )
            await _ensure_claude_terminal_on_runner(client, session_id)
            _mark_startup_step(
                startup_profiler,
                "resumed terminal ensure requested",
                startup_progress=startup_progress,
            )
            _mark_startup_step(
                startup_profiler,
                "waiting for claude terminal ready",
                startup_progress=startup_progress,
                progress_message="Starting Claude terminal...",
            )
            terminal_id = await _wait_for_claude_terminal_ready(
                client, session_id, timeout_s=_DAEMON_TERMINAL_READY_TIMEOUT_S
            )
        else:
            # Fresh launch: the runner auto-creates the terminal on session-start,
            # so runner-online and terminal-ready are sequential from the runner's
            # side but independent from the CLI's perspective — the terminal poll
            # returns None (404) until the runner creates it. Run both concurrently:
            # wait_for_runner_online provides the fail-fast dead-runner signal;
            # _wait_for_claude_terminal_ready drives to completion. The gather
            # propagates any runner failure immediately, cancelling the terminal wait.
            _mark_startup_step(
                startup_profiler,
                "waiting for runner online and claude terminal ready",
                startup_progress=startup_progress,
                progress_message="Starting Claude terminal...",
            )
            _, terminal_id = await asyncio.gather(
                _wait_for_runner_online_with_startup_event(client, runner_id),
                _wait_for_claude_terminal_ready(
                    client, session_id, timeout_s=_DAEMON_TERMINAL_READY_TIMEOUT_S
                ),
            )
        record_startup_event("terminal_available", session_id=session_id)
        _mark_startup_step(
            startup_profiler,
            "claude terminal ready",
            startup_progress=startup_progress,
            progress_message="Claude terminal ready.",
        )
        tmux = await _read_claude_terminal_tmux(client, session_id)
        _mark_startup_step(
            startup_profiler,
            "daemon terminal tmux metadata read",
            startup_progress=startup_progress,
        )
    return PreparedClaudeTerminal(
        session_id=session_id,
        terminal_id=terminal_id,
        bridge_dir=bridge_dir_for_conversation_id(session_id),
        reattached=reattached,
        tmux_socket=tmux.socket,
        tmux_target=tmux.target,
    )


def _run_with_remote_server(
    base_url: str,
    spec_path: Path,
    *,
    session_id: str | None,
    resume_picker: bool,
    claude_args: tuple[str, ...],
    prompt: str | None = None,
    auto_open_conversation: bool = False,
    startup_profiler: StartupProfiler | None = None,
    project_id: str | None = None,
) -> None:
    """
    Launch Claude on a remote Omnigent server via the connect daemon.

    Ensures the connect daemon is running for *base_url*, then routes
    the runner launch through it (HOST_BY_DEFAULT): the daemon — not
    this CLI — spawns the runner, which brings the Claude terminal up
    itself (applying the persisted launch args, model, cold resume, and
    the ucode gateway auth from the provider config). The CLI
    creates/resolves the session, persists the pass-through args, waits
    for the daemon-spawned runner + its auto-created terminal, and
    attaches (directly to the runner's tmux when it is local, else over
    the WebSocket terminal bridge). See designs/NATIVE_RUNNER_SERVER_LAUNCH.md.

    :param base_url: Remote Omnigent server base URL without a trailing
        slash, e.g. ``"https://example.databricks.com"``.
    :param spec_path: Generated Claude wrapper agent spec.
    :param session_id: Optional existing session id.
    :param resume_picker: When ``True`` and ``session_id is None``, run the picker.
    :param claude_args: Claude CLI args, persisted on the session as
        ``terminal_launch_args`` for the runner to apply. (The runner
        launches ``claude`` itself and derives the ucode config from the
        provider config, so this path takes neither a ``command`` nor a
        ``claude_config``.)
    :param prompt: Optional message to submit once after preparation,
        outside terminal attach/reconnect attempts.
    :param auto_open_conversation: When ``True``, open the browser
        conversation URL after the session is prepared.
    :param startup_profiler: Optional startup profiler for timing
        marks. ``None`` disables output.
    :param project_id: Project to file a new session in, e.g. ``"proj_abc123"``.
    :returns: None.
    """
    from omnigent.chat import _bundle_agent, _remote_headers, _server_auth
    from omnigent.host.identity import load_or_create_host_identity

    startup_profiler = startup_profiler or StartupProfiler(name="omnigent claude", enabled=False)
    # This machine's host id keys the WebSocket attach handshake (and its
    # reconnects) to the replica holding the runner's tunnel. A browser WS can't
    # set request headers, but the CLI can, so this rides the header — the
    # builder emits it only on a host-sharded deployment.
    host_id = load_or_create_host_identity().host_id
    startup_profiler.mark("remote headers resolving")
    headers = _remote_headers(server_url=base_url, host_id=host_id)
    startup_profiler.mark("remote headers resolved")
    # ``headers`` carries the bearer for the WebSocket attach handshake
    # (refreshed in place by ``_recover``). For HTTP requests we additionally
    # supply an ``httpx.Auth`` that mints a fresh token per request, so the
    # long-lived transcript-forwarder client survives the ~1h Databricks
    # OAuth token TTL.
    startup_profiler.mark("remote auth resolving")
    forwarder_auth = _server_auth(server_url=base_url)
    startup_profiler.mark("remote auth resolved")
    prepared: PreparedClaudeTerminal | None = None
    # Bound before the attach call so the ``finally`` can read it even
    # if setup raises early; only a real tmux detach flips it.
    outcome = _AttachOutcome.EXITED
    attach_completed = False
    should_print_resume_hint = False
    try:
        startup_profiler.mark("resolving remote session")
        resolved_session_id = _resolve_session_id_for_resume(
            base_url=base_url,
            headers=headers,
            session_id=session_id,
            resume_picker=resume_picker,
        )
        startup_profiler.mark(
            "remote session resolved",
            detail="fresh" if resolved_session_id is None else "resume",
        )
        if resolved_session_id is None and resume_picker and session_id is None:
            # Picker cancelled — don't launch a runner or fresh session.
            return
        should_print_resume_hint = resolved_session_id is None
        with runner_startup_progress(initial_message="Preparing Claude...") as progress:
            if resolved_session_id is not None:
                # Align cwd with the resumed session before we sample
                # ``Path.cwd()`` for the runner workspace below.
                _align_working_directory_with_session(
                    resolved_session_id,
                    base_url=base_url,
                    headers=headers,
                )
                _mark_startup_step(
                    startup_profiler,
                    "remote resume workspace aligned",
                    startup_progress=progress,
                )
            _mark_startup_step(
                startup_profiler,
                "host identity loaded",
                startup_progress=progress,
                detail=f"host={host_id}",
            )

            _mark_startup_step(
                startup_profiler,
                "bundling remote agent",
                startup_progress=progress,
            )
            bundle = None if resolved_session_id is not None else _bundle_agent(spec_path)
            _mark_startup_step(
                startup_profiler,
                "remote agent bundle ready",
                startup_progress=progress,
            )
            try:
                _mark_startup_step(
                    startup_profiler,
                    "preparing daemon terminal",
                    startup_progress=progress,
                )
                prepared = asyncio.run(
                    _prepare_claude_terminal_via_daemon(
                        base_url=base_url,
                        headers=headers,
                        session_id=resolved_session_id,
                        session_bundle=bundle,
                        claude_args=claude_args,
                        host_id=host_id,
                        workspace=str(Path.cwd().resolve()),
                        startup_profiler=startup_profiler,
                        startup_progress=progress,
                        project_id=project_id,
                    )
                )
                _mark_startup_step(
                    startup_profiler,
                    "daemon terminal prepared",
                    startup_progress=progress,
                    detail=_tmux_profile_detail(prepared),
                )
            except httpx.ConnectError as exc:
                # The first server contact (session create) could not open a
                # TCP connection — the Omnigent server at this URL isn't reachable.
                # Fail loud with the URL instead of a raw httpx traceback.
                raise click.ClickException(
                    f"Could not reach the omnigent server at {base_url}. "
                    "Confirm the server is running and reachable from here "
                    f"(e.g. `curl {base_url}/health`), and that --server is correct."
                ) from exc
        if resolved_session_id is None:
            _record_launch_for_fresh_session(prepared.session_id)
            startup_profiler.mark("fresh remote launch state recorded")
        click.echo(f"Web UI: {conversation_url(base_url, prepared.session_id)}", err=True)
        startup_profiler.mark("remote web ui url printed")
        open_conversation_link_if_enabled(
            base_url=base_url,
            conversation_id=prepared.session_id,
            enabled=auto_open_conversation,
            warn=lambda message: click.echo(message, err=True),
        )

        async def _recover() -> None:
            """
            Refresh the bearer in place between attach attempts.

            The daemon owns the runner lifecycle now, so — unlike the
            old CLI-spawned path — recovery does not restart a runner. It
            only re-resolves the Databricks bearer and mutates the shared
            *headers* dict in place so a reconnect after a server bounce
            or token expiry handshakes with a fresh token. If the
            daemon-spawned runner died, the server relaunches it on the
            next message (host-bound auto-relaunch).
            """
            new_headers = await asyncio.to_thread(
                _remote_headers, server_url=base_url, host_id=host_id
            )
            headers.clear()
            headers.update(new_headers)

        if prompt:
            asyncio.run(
                post_initial_prompt(
                    base_url=base_url,
                    headers=headers,
                    session_id=prepared.session_id,
                    prompt=prompt,
                    auth=forwarder_auth,
                    harness_name="Claude",
                )
            )
            record_startup_event("initial_prompt_submitted")
        startup_profiler.mark("opening remote terminal attach")
        outcome = asyncio.run(
            _attach_with_transcript_forwarder(
                base_url=base_url,
                headers=headers,
                prepared=prepared,
                agent_name=_AGENT_NAME,
                attach_url=_attach_url(base_url, prepared.session_id, prepared.terminal_id),
                attach=attach_local_terminal,
                recover=_recover,
                auth=forwarder_auth,
                run_transcript_forwarder=False,
                startup_profiler=startup_profiler,
            )
        )
        attach_completed = True
    finally:
        # The daemon owns the runner — the CLI no longer adopts or stops
        # it. On detach the session keeps running for the web UI; on a
        # clean exit the server idle-reaps the runner.
        if prepared is not None and outcome is _AttachOutcome.DETACHED:
            active_session_id = read_active_session_id(prepared.bridge_dir) or prepared.session_id
            click.echo(
                f"\nDetached. Agent still running at "
                f"{conversation_url(base_url, active_session_id)}",
                err=True,
            )
            echo_native_resume_hint(
                native_command="claude",
                session_id=active_session_id,
                server=base_url,
            )
        elif prepared is not None and attach_completed and should_print_resume_hint:
            # Reached only when the attach did NOT detach (the ``if``
            # above handled DETACHED), so this is a clean fresh-session
            # exit — print the resume command for next time.
            active_session_id = read_active_session_id(prepared.bridge_dir) or prepared.session_id
            echo_native_resume_hint(
                native_command="claude",
                session_id=active_session_id,
                server=base_url,
            )


async def _prepare_claude_terminal(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str | None,
    runner_id: str | None,
    session_bundle: bytes | None,
    claude_args: tuple[str, ...],
    command: str,
    claude_config: ClaudeNativeUcodeConfig | None = None,
    startup_profiler: StartupProfiler | None = None,
    startup_progress: RunnerStartupProgress | None = None,
    append_system_prompt: str | None = None,
) -> PreparedClaudeTerminal:
    """
    Create/bind a session and launch its Claude terminal resource.

    :param base_url: Omnigent server base URL.
    :param headers: Static HTTP auth headers for the Omnigent server.
    :param session_id: Optional existing session id.
    :param runner_id: Runner id to bind to the session.
    :param session_bundle: Gzipped agent bundle for new sessions.
        Required when *session_id* is ``None``.
    :param claude_args: Claude CLI args.
    :param command: Executable to run in the terminal resource.
    :param claude_config: Optional ucode-derived Claude Code config.
    :param startup_profiler: Optional startup profiler for timing
        marks. ``None`` disables output.
    :param startup_progress: Optional user-visible progress renderer,
        e.g. a handle from :func:`runner_startup_progress`.
    :param append_system_prompt: Session startup instructions. Fresh launches
        read them from a private prompt file; a resumed conversation uses
        SessionStart context. The hot-reattach fast path below returns before
        this is used, so it never relaunches Claude or re-applies them.
    :returns: Prepared terminal details.
    :raises click.ClickException: If any server operation fails.
    """
    startup_profiler = startup_profiler or StartupProfiler(name="omnigent claude", enabled=False)
    timeout = httpx.Timeout(30.0, read=120.0)
    from omnigent.cli_auth import open_server_client

    async with open_server_client(base_url, headers=headers, timeout=timeout) as client:
        startup_profiler.mark("prepare http client ready")
        cold_resume_args: tuple[str, ...] = ()
        # Cold resume = session existed but no live terminal. Even when
        # ``_resolve_cold_resume_args`` returns ``()`` (no captured
        # external_session_id, so Claude starts a fresh transcript),
        # Omnigent already holds the prior conversation history from the
        # earlier run. The forwarder must not re-read whatever the new
        # transcript file contains at startup and republish it as new
        # Omnigent events. Both subcases — injected ``--resume <claude_sid>``
        # and the warn-and-fallback path — share this hazard, so a
        # single ``cold_resumed`` flag covers both.
        cold_resumed = False
        bridge_id: str | None = None
        if session_id is not None:
            record_startup_event("session_resolved", session_id=session_id)
        if session_id is None:
            if session_bundle is None:
                raise click.ClickException("Creating a Claude session requires a session bundle.")
            _mark_startup_step(
                startup_profiler,
                "creating claude session",
                startup_progress=startup_progress,
                progress_message="Creating Claude session...",
            )
            bridge_id = secrets.token_urlsafe(24)
            session_id = await _create_claude_session(
                client,
                session_bundle,
                bridge_id=bridge_id,
                claude_args=claude_args,
            )
            _mark_startup_step(
                startup_profiler,
                "claude session created",
                startup_progress=startup_progress,
            )
        else:
            _mark_startup_step(
                startup_profiler,
                "fetching resume session labels",
                startup_progress=startup_progress,
                progress_message="Loading Claude session...",
            )
            labels = await _fetch_claude_session_labels(client, session_id)
            _mark_startup_step(
                startup_profiler,
                "resume session labels fetched",
                startup_progress=startup_progress,
            )
            bridge_id = labels.get(BRIDGE_ID_LABEL_KEY) or session_id
            _mark_startup_step(
                startup_profiler,
                "checking existing terminal",
                startup_progress=startup_progress,
            )
            existing_terminal_id = await _find_running_claude_terminal(client, session_id)
            if existing_terminal_id is not None:
                record_startup_event("terminal_available", session_id=session_id)
                _mark_startup_step(
                    startup_profiler,
                    "existing terminal found",
                    startup_progress=startup_progress,
                )
                reattach_tmux = await _read_claude_terminal_tmux(client, session_id)
                _mark_startup_step(
                    startup_profiler,
                    "existing terminal tmux metadata read",
                    startup_progress=startup_progress,
                )
                return PreparedClaudeTerminal(
                    session_id=session_id,
                    terminal_id=existing_terminal_id,
                    bridge_dir=bridge_dir_for_bridge_id(bridge_id),
                    reattached=True,
                    tmux_socket=reattach_tmux.socket,
                    tmux_target=reattach_tmux.target,
                )
            # Session exists but no live terminal — recover claude's prior transcript via --resume.
            _mark_startup_step(
                startup_profiler,
                "resolving cold resume args",
                startup_progress=startup_progress,
                progress_message="Restoring Claude session...",
            )
            cold_resume_args = await _resolve_cold_resume_args(client, session_id)
            _mark_startup_step(
                startup_profiler,
                "cold resume args resolved",
                startup_progress=startup_progress,
            )
            cold_resumed = True

        if runner_id is not None:
            _mark_startup_step(
                startup_profiler,
                "binding session runner",
                startup_progress=startup_progress,
            )
            await _bind_session_runner(client, session_id, runner_id)
            record_startup_event("session_runner_bound")
            _mark_startup_step(
                startup_profiler,
                "session runner bound",
                startup_progress=startup_progress,
            )
        bridge_dir = prepare_bridge_dir(
            session_id,
            bridge_id=bridge_id,
            workspace=Path.cwd(),
            launch_model=claude_config.model if claude_config else None,
            launch_env=claude_config.env if claude_config else None,
            picker_values=stored_claude_picker_values(claude_config),
        )
        _mark_startup_step(
            startup_profiler,
            "bridge dir prepared",
            startup_progress=startup_progress,
        )
        reset_transcript_forward_state(bridge_dir)
        _mark_startup_step(
            startup_profiler,
            "transcript forward state reset",
            startup_progress=startup_progress,
        )
        # Cold-resume args first so user-supplied tail args keep their relative position.
        _mark_startup_step(
            startup_profiler,
            "launching claude terminal",
            startup_progress=startup_progress,
            progress_message="Starting Claude terminal...",
        )
        terminal_id = await _launch_claude_terminal(
            client,
            session_id,
            (*cold_resume_args, *claude_args),
            command=command,
            bridge_dir=bridge_dir,
            claude_config=claude_config,
            append_system_prompt=append_system_prompt,
        )
        record_startup_event("terminal_available", session_id=session_id)
        _mark_startup_step(
            startup_profiler,
            "claude terminal launched",
            startup_progress=startup_progress,
            progress_message="Claude terminal ready.",
        )
        # Read the runner's tmux coordinates while the client is open so
        # the attach step can prefer a direct local tmux attach.
        launch_tmux = await _read_claude_terminal_tmux(client, session_id)
        _mark_startup_step(
            startup_profiler,
            "terminal tmux metadata read",
            startup_progress=startup_progress,
        )
    return PreparedClaudeTerminal(
        session_id=session_id,
        terminal_id=terminal_id,
        bridge_dir=bridge_dir,
        reattached=False,
        cold_resumed=cold_resumed,
        tmux_socket=launch_tmux.socket,
        tmux_target=launch_tmux.target,
    )


async def _fetch_claude_session_labels(
    client: httpx.AsyncClient,
    session_id: str,
) -> dict[str, str]:
    """
    Fetch labels for an existing Claude-native Omnigent session.

    :param client: HTTP client for the Omnigent server.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :returns: Session labels as a string dictionary. Empty when the
        session has no labels.
    :raises click.ClickException: If the session lookup fails.
    """
    resp = await client.get(f"/v1/sessions/{url_component(session_id)}")
    if resp.status_code == 404:
        raise click.ClickException(
            f"Conversation {session_id!r} not found on the server. "
            f"Run `{cli_invocation()} claude` (no --resume) to start a new session.",
        )
    if resp.status_code >= 400:
        raise click.ClickException(
            f"Failed to fetch conversation {session_id!r} "
            f"({resp.status_code}): {error_text(resp)}",
        )
    try:
        payload = resp.json()
    except ValueError as exc:
        raise click.ClickException(
            f"Conversation fetch returned non-JSON body: {exc}",
        ) from exc
    labels = payload.get("labels") if isinstance(payload, dict) else None
    if not isinstance(labels, dict):
        return {}
    return {str(key): str(value) for key, value in labels.items()}


async def _resolve_cold_resume_args(
    client: httpx.AsyncClient,
    session_id: str,
) -> tuple[str, ...]:
    """
    Build the ``claude --resume <sid>`` args for a cold-resume launch.

    Looks up the claude session id captured into
    ``conversations.external_session_id`` and injects it so the new
    terminal reattaches to the prior claude transcript. Fails loud if
    the conversation isn't claude-native; warns and returns empty if
    no external session id was ever captured, or if synthesizing the
    local transcript yields no resumable records (an empty transcript
    would make ``claude --resume`` exit instead of start).

    :param client: HTTP client for the Omnigent server.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :returns: ``("--resume", "<claude_sid>")`` or ``()`` when no id is
        mapped or there is no resumable history.
    :raises click.ClickException: Conversation missing or not claude-native.
    """
    resp = await client.get(f"/v1/sessions/{url_component(session_id)}")
    if resp.status_code == 404:
        raise click.ClickException(
            f"Conversation {session_id!r} not found on the server. "
            f"Run `{cli_invocation()} claude` (no --resume) to start a new session.",
        )
    if resp.status_code >= 400:
        raise click.ClickException(
            f"Failed to fetch conversation {session_id!r} "
            f"({resp.status_code}): {error_text(resp)}",
        )
    try:
        payload = resp.json()
    except ValueError as exc:
        raise click.ClickException(
            f"Conversation fetch returned non-JSON body: {exc}",
        ) from exc
    labels = payload.get("labels") if isinstance(payload, dict) else None
    wrapper = labels.get(_WRAPPER_LABEL_KEY) if isinstance(labels, dict) else None
    if not isinstance(labels, dict) or wrapper != _WRAPPER_LABEL_VALUE:
        raise click.ClickException(
            f"Conversation {session_id!r} is not a claude-native session "
            f"(wrapper={wrapper!r}). Use `{cli_invocation()} run --resume "
            f"{session_id}` to resume it through the right runtime.",
        )
    external_session_id = payload.get("external_session_id")
    if not isinstance(external_session_id, str) or not external_session_id:
        # Omnigent conv survives; claude side starts fresh. Warn on
        # both channels: ``click.echo`` for the foreground user,
        # ``_logger.warning`` for log aggregation (Sentry).
        message = (
            f"claude session id was never captured for {session_id!r}; "
            f"resuming with no prior claude context."
        )
        click.echo(f"warning: {message}", err=True)
        _logger.warning(message)
        return ()
    resume_session_id = _claude_resume_session_id(external_session_id, session_id=session_id)
    # Same fence as the runner path (runner/native/orchestration.py): a side
    # chat's copied parent history is reference context only, so the rebuilt
    # transcript must carry the boundary after it.
    from omnigent.runtime.prompt import SIDE_REFERENCE_ONLY_INSTRUCTIONS
    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY

    reference_boundary = (
        SIDE_REFERENCE_ONLY_INSTRUCTIONS if labels.get(SIDE_CHAT_LABEL_KEY) == "1" else None
    )
    transcript = await _ensure_local_claude_resume_transcript(
        client,
        session_id=session_id,
        external_session_id=resume_session_id,
        workspace=Path.cwd().resolve(),
        bridge_dir=bridge_dir_for_bridge_id(labels.get(BRIDGE_ID_LABEL_KEY) or session_id),
        resume_copy=resume_session_id != external_session_id,
        resume_cost_usd=_claude_resume_cost_from_snapshot(payload),
        reference_boundary=reference_boundary,
    )
    if transcript is None:
        # No resumable records: ``claude --resume`` against an empty (or
        # absent) transcript exits with "No conversation found" instead of
        # starting. Launch fresh — the Omnigent conv survives.
        message = (
            f"no resumable claude history for {session_id!r}; "
            f"resuming with no prior claude context."
        )
        click.echo(f"warning: {message}", err=True)
        _logger.warning(message)
        return ()
    return ("--resume", resume_session_id)


# Namespace for the stable id a held Claude session's resume copy gets.
_CLAUDE_RESUME_COPY_NAMESPACE = uuid.UUID("6f2b0d5e-3c41-4a8e-9b7d-2e5f1a9c4d60")


def _claude_resume_session_id(external_session_id: str, *, session_id: str) -> str:
    """
    Pick the Claude session id a cold resume passes to ``--resume``.

    Claude Code refuses to resume a session one of its background jobs still
    runs, and rebuilding that session's transcript would rewrite the file the
    job appends to; so would an interactive pane that has it open. Such a session
    resumes on a copy instead, rebuilt from the same Omnigent history. The copy id is
    stable per Omnigent session, so repeated resumes reuse one copy transcript, unless
    a live Claude still has that copy open. The Omnigent session keeps its
    ``external_session_id``, so a later resume checks the original again.

    :param external_session_id: The session's Claude id, e.g.
        ``"02857840-6362-408f-b41f-309e396ed7c6"``.
    :param session_id: Omnigent conversation id the resume is for, e.g.
        ``"conv_abc123"``.
    :returns: *external_session_id*, or a copy id when a live Claude process
        holds it.
    """
    try:
        holder = find_background_holder(external_session_id)
        # An interactive pane holds it too, e.g. the continuation a rewind moved the
        # live terminal to: both sessions keep the one native id, and rebuilding its
        # transcript would swap the file under that pane.
        live = holder is not None or session_has_live_process(external_session_id)
    except Exception:  # A registry probe must not change how a resume launches.
        _logger.warning(
            "Could not check Claude's session registry for %s; resuming it in place",
            external_session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return external_session_id
    if not live:
        return external_session_id
    copy_session_id = str(
        uuid.uuid5(_CLAUDE_RESUME_COPY_NAMESPACE, f"{session_id}:{external_session_id.lower()}")
    )
    try:
        copy_in_use = session_has_live_process(copy_session_id)
    except Exception:  # noqa: BLE001 — unknown means the copy may be live
        copy_in_use = True
    if copy_in_use:
        # Rebuilding that transcript would swap the file under the live Claude.
        copy_session_id = str(uuid.uuid4())
    _logger.info(
        "Claude session %s is held by a live process (background job pid=%s kind=%s job=%s); "
        "resuming a copy as %s",
        external_session_id,
        holder.pid if holder else None,
        holder.kind if holder else None,
        holder.job_id if holder else None,
        copy_session_id,
        extra={"session_id": session_id},
    )
    return copy_session_id


def _claude_resume_cost_from_snapshot(snapshot: object) -> float | None:
    """
    Read a session's own recorded cost from its ``GET /v1/sessions`` snapshot.

    :param snapshot: Parsed session response, e.g.
        ``{"native_usage_baseline": {"cumulative_cost_usd": 1.25}}``.
    :returns: The positive own-session cost in USD, or ``None`` when the
        server reports none (an older server, or nothing spent yet).
    """
    baseline = snapshot.get("native_usage_baseline") if isinstance(snapshot, dict) else None
    cost = baseline.get("cumulative_cost_usd") if isinstance(baseline, dict) else None
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return None
    try:
        value = float(cost)
    except OverflowError:  # an integer too large for a float
        return None
    return value if math.isfinite(value) and value > 0 else None


def _claude_cost_state_record(external_session_id: str, cost_usd: float) -> _JsonObject:
    """
    Build the record Claude Code restores its running session cost from.

    Claude appends a ``cost-state`` record when it exits and reads the last one
    back on ``--resume``. It skips a partial record, so every field it writes is
    present; durations and per-model usage start empty because only the total
    is stored.

    :param external_session_id: Claude session id the record belongs to, e.g.
        ``"02857840-6362-408f-b41f-309e396ed7c6"``.
    :param cost_usd: Session cost to resume from, e.g. ``1.25``.
    :returns: The JSONL record.
    """
    return {
        "type": _CLAUDE_COST_STATE_RECORD_TYPE,
        "sessionId": external_session_id,
        "totalCostUSD": cost_usd,
        "totalAPIDuration": 0,
        "totalAPIDurationWithoutRetries": 0,
        "totalToolDuration": 0,
        "totalLinesAdded": 0,
        "totalLinesRemoved": 0,
        "totalDuration": 0,
        "startTime": int(datetime.now(UTC).timestamp() * 1000),
        "hasUnknownModelCost": False,
        "modelUsage": {},
    }


def _open_marker(directory: int, name: str) -> None:
    """Create the empty marker *name* in an open folder without following a link."""
    # Non-blocking, so a planted FIFO fails at once instead of stalling the runner.
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    marker = os.open(name, flags, 0o600, dir_fd=directory)
    try:
        if not stat.S_ISREG(os.fstat(marker).st_mode):
            raise PermissionError(f"resume marker {name!r} is not a regular file")
    finally:
        os.close(marker)


def _create_confined_marker(target_dir: Path, root: Path | None, name: str) -> None:
    """
    Create a resume marker in a sandboxed project folder opened under its pinned root.

    :raises OSError: When the folder or marker can't be reached without following a link.
    """
    if root is None:
        raise PermissionError("transcript root is not pinned")
    directory = open_transcript_directory(target_dir, root)
    try:
        _open_marker(directory, name)
    finally:
        os.close(directory)


def _publish_confined_resume_transcript(
    target_dir: Path,
    root: Path | None,
    name: str,
    records: list[dict[str, object]],
    *,
    marker_name: str | None,
) -> None:
    """
    Write a rebuilt resume transcript into a sandboxed project folder without following links.

    The folder is opened under the session's pinned root, the records go to a fresh,
    exclusively created temporary file, and the result replaces *name* within that folder.

    :param target_dir: The launch's Claude project folder.
    :param root: The session's pinned transcript root; ``None`` refuses the write.
    :param name: The transcript file name, e.g. ``"<claude-session-id>.jsonl"``.
    :param records: The transcript records to write, one JSON object per line.
    :param marker_name: The resume-copy marker to create first, or ``None`` to keep the
        user's original transcript as its backup instead.
    :raises click.ClickException: When the folder or any file can't be written safely.
    """
    try:
        if root is None:
            raise PermissionError("transcript root is not pinned")
        directory = open_transcript_directory(target_dir, root)
    except OSError as exc:
        raise click.ClickException(
            f"Failed to open the Claude resume folder {target_dir}: {exc}"
        ) from exc
    tmp = f"{name}.{secrets.token_hex(8)}.tmp"
    created = False
    write_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        descriptor = os.open(tmp, write_flags, 0o600, dir_fd=directory)
        created = True
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        if marker_name is not None:
            # Publish the marker first so import never sees an unmarked copy.
            _open_marker(directory, marker_name)
        else:
            # A resume copy is Omnigent's own file; only the user's original is kept.
            keep_original_resume_transcript(target_dir / name, directory=directory)
        os.replace(tmp, name, src_dir_fd=directory, dst_dir_fd=directory)
        created = False
    except OSError as exc:
        raise click.ClickException(
            f"Failed to write Claude resume transcript {target_dir / name}: {exc}"
        ) from exc
    finally:
        if created:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=directory)
        os.close(directory)


async def _ensure_local_claude_resume_transcript(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    external_session_id: str,
    workspace: Path,
    bridge_dir: Path | None = None,
    resume_copy: bool = False,
    resume_cost_usd: float | None = None,
    reference_boundary: str | None = None,
    transcript_project_dir: Path | None = None,
) -> Path | None:
    """
    Refresh Claude Code's local JSONL transcript for cold resume.

    Cross-machine resume has the Omnigent conversation and Claude external
    session id on the server, but not Claude Code's local
    ``~/.claude/projects/<cwd>/<sid>.jsonl`` file. Claude's
    ``--resume <sid>`` consults that local project transcript. The
    wrapper always rewrites it from committed Omnigent items before launch so
    Omnigent remains the source of truth when a previous local Claude JSONL
    has diverged.
    The first local transcript it replaces is kept beside it as
    ``<sid>.jsonl.omnigent-backup``.

    :param client: HTTP client pointed at the Omnigent server.
    :param session_id: Omnigent conversation id, e.g.
        ``"conv_abc123"``.
    :param external_session_id: Claude-native session id, e.g.
        ``"02857840-6362-408f-b41f-309e396ed7c6"``.
    :param workspace: Resolved directory Claude will run in — its
        ``~/.claude/projects/<encoded-workspace>/`` is where the
        transcript must land for ``--resume`` to find it. The CLI
        passes ``Path.cwd()``; a runner-side launch passes its
        ``OMNIGENT_RUNNER_WORKSPACE``. Pass an already-resolved
        path (symlinks collapsed) so the project-dir encoding matches
        what Claude computes.
    :param bridge_dir: Launch bridge path identifying the attachment cache.
        Defaults to the legacy session-id bridge when omitted.
    :param resume_copy: Mark a temporary native copy so local import excludes it.
    :param resume_cost_usd: The session's own recorded cost, e.g. ``1.25``.
        The rebuilt transcript carries it so the resumed Claude keeps counting
        from it instead of from zero, and the bridge dir records it so the
        forwarder can tell whether Claude did. ``None`` when there is no cost
        to restore, such as for a fork, which starts its own.
    :param reference_boundary: Hidden note placed after the history a side chat
        copied from its parent, e.g. the reference-only instruction. ``None``
        for sessions that inherited nothing.
    :param transcript_project_dir: The sandboxed launch's pinned project folder;
        ``None`` retains the existing cwd-based lookup.
    :returns: Path to the local transcript that was written; ``None`` if
        *external_session_id* is not a safe transcript stem, or if the AP
        history yields no resumable records (an empty transcript would make
        ``claude --resume`` exit instead of start, so the caller must launch
        fresh).
    :raises click.ClickException: If Omnigent history cannot be fetched or
        the transcript cannot be written.
    """
    if not _CLAUDE_SESSION_ID_RE.fullmatch(external_session_id):
        return None
    from omnigent.harnesses.claude_native.bridge import bridge_dir_for_conversation_id

    resolved_bridge_dir = bridge_dir or bridge_dir_for_conversation_id(session_id)
    # A seeded cost applies only to the launch that seeded it.
    try:
        clear_resume_cost_baseline(resolved_bridge_dir)
    except OSError:
        _logger.warning(
            "Could not clear the previous cold-resume cost for %r", session_id, exc_info=True
        )
    current = workspace
    target_dir = (
        transcript_project_dir
        if transcript_project_dir is not None
        else _claude_project_dir_for_cwd(current)
    )
    target = target_dir / f"{external_session_id}.jsonl"

    try:
        items = await _fetch_all_session_items_for_claude_resume(client, session_id)
    except _ResumeHistoryUnavailableError:
        # After bounded read retries, an intact local transcript can recover
        # unavailable history. Permanent rejections bypass this fallback.
        # Only this launch's sandbox confines the read; a record left by an earlier
        # sandboxed launch doesn't apply, and a sandboxed launch without a root reads nothing.
        sandboxed = transcript_project_dir is not None
        root = sandboxed_transcript_root(resolved_bridge_dir) if sandboxed else None
        if (not sandboxed or root is not None) and _is_resumable_claude_transcript(target, root):
            if resume_copy:
                marker = target.with_suffix(RESUME_COPY_MARKER_SUFFIX)
                if not sandboxed:
                    marker.touch(mode=0o600)
                else:
                    _create_confined_marker(target_dir, root, marker.name)
            _logger.warning(
                "Could not fetch server history for %r; resuming from the "
                "existing local transcript %s",
                session_id,
                target,
            )
            return target
        raise
    from omnigent.inner.native_attachments import resolve_session_item_file_references

    # Items are persisted with unresolved file_id attachment blocks;
    # fetch the bytes back so the rebuilt transcript can reference a
    # live local file instead of silently dropping the attachment.
    items = await resolve_session_item_file_references(client, session_id=session_id, items=items)
    records = _claude_transcript_records_from_session_items(
        items,
        session_id=session_id,
        external_session_id=external_session_id,
        cwd=current,
        bridge_dir=resolved_bridge_dir,
        reference_boundary=reference_boundary,
    )
    # Empty transcript → ``claude --resume`` exits fatally ("No conversation
    # found"), killing the terminal-as-agent. Return None so the caller
    # launches fresh instead of resuming nothing.
    if not records:
        return None
    if resume_cost_usd is not None:
        records.append(_claude_cost_state_record(external_session_id, resume_cost_usd))
    if transcript_project_dir is not None:
        # A sandboxed project folder may be writable by the session, so publish only
        # through a descriptor pinned under its root, never by following a path.
        _publish_confined_resume_transcript(
            target_dir,
            sandboxed_transcript_root(resolved_bridge_dir),
            target.name,
            records,
            marker_name=target.with_suffix(RESUME_COPY_MARKER_SUFFIX).name
            if resume_copy
            else None,
        )
    else:
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = target.with_suffix(".jsonl.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as handle:
                for record in records:
                    handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            if resume_copy:
                # Publish the marker first so import never sees an unmarked copy.
                target.with_suffix(RESUME_COPY_MARKER_SUFFIX).touch(mode=0o600)
            else:
                # A resume copy is Omnigent's own file; only the user's original is kept.
                keep_original_resume_transcript(target)
            os.replace(tmp, target)
        except OSError as exc:
            raise click.ClickException(
                f"Failed to write Claude resume transcript {target}: {exc}"
            ) from exc
        finally:
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()
    if resume_cost_usd is not None:
        try:
            record_resume_cost_baseline(
                resolved_bridge_dir,
                claude_session_id=external_session_id,
                cost_usd=resume_cost_usd,
            )
        except (OSError, RuntimeError):
            # The transcript still restores the cost; only the forwarder's check is lost.
            _logger.warning(
                "Could not record the cold-resume cost for %r", session_id, exc_info=True
            )
    return target


def _is_resumable_claude_transcript(path: Path, transcript_root: Path | None = None) -> bool:
    """
    Whether *path* holds a transcript ``claude --resume`` can start from.

    ``--resume`` against an empty or non-JSONL file exits fatally instead of
    starting, which for claude-native (terminal == agent) kills the session.
    A transcript qualifies when at least one line parses as a JSON object —
    the minimum Claude Code accepts as a conversation record.

    :param path: Candidate ``<sid>.jsonl`` transcript path.
    :param transcript_root: The session's trusted transcript root when sandboxed, so the
        read stays inside it; ``None`` when unsandboxed.
    :returns: ``True`` when the file exists and holds a JSON-object line.
    """
    try:
        with (
            path.open("r", encoding="utf-8")
            if transcript_root is None
            else io.TextIOWrapper(open_transcript(path, transcript_root), encoding="utf-8")
        ) as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    return False
                return isinstance(record, dict)
    except (OSError, UnicodeDecodeError):
        # A binary/non-UTF-8 file raises mid-iteration, outside the per-line
        # JSON guard — it is just as unresumable as non-JSONL content.
        return False
    return False


class _ResumeHistoryUnavailableError(click.ClickException):
    """Server history stayed unreachable after every page-size or 429 retry.

    Distinct from a plain :class:`click.ClickException` so callers can tell
    "the backend cannot serve the rows right now" (a local-transcript
    fallback is safe) apart from permanent rejections (the server explicitly
    rejected the conversation — resuming local history could revive the
    wrong session).
    """


async def _fetch_all_session_items_for_claude_resume(
    client: httpx.AsyncClient,
    session_id: str,
) -> list[_JsonObject]:
    """
    Fetch committed session items in chronological order.

    :param client: HTTP client pointed at the Omnigent server.
    :param session_id: Omnigent conversation id, e.g.
        ``"conv_abc123"``.
    :returns: Flat API item dicts from
        ``GET /v1/sessions/{id}/items``.
    :raises click.ClickException: If an item page cannot be fetched or
        parsed.
    """
    items: list[_JsonObject] = []
    after: str | None = None
    limit = _CLAUDE_RESUME_ITEMS_PAGE_LIMIT
    while True:
        params: dict[str, str | int] = {"limit": limit, "order": "asc"}
        if after is not None:
            params["after"] = after
        try:
            resp = await _request_with_429_retry(
                functools.partial(
                    client.get,
                    f"/v1/sessions/{url_component(session_id)}/items",
                    params=params,
                )
            )
        except httpx.TransportError as exc:
            # A backend choking on one oversized page can also drop the
            # connection mid-response instead of returning a clean 5xx;
            # treat it the same way and retry the page smaller. Broad on
            # purpose: total connectivity loss also degrades to the floor,
            # then the local-transcript fallback rescues the resume.
            if limit > _CLAUDE_RESUME_ITEMS_PAGE_LIMIT_FLOOR:
                limit = max(limit // 2, _CLAUDE_RESUME_ITEMS_PAGE_LIMIT_FLOOR)
                _logger.warning(
                    "History page fetch for %r failed (%s); retrying at smaller limit=%d",
                    session_id,
                    type(exc).__name__,
                    limit,
                )
                continue
            raise _ResumeHistoryUnavailableError(
                f"Failed to fetch history for {session_id!r}: {exc}"
            ) from exc
        if (resp.status_code == 499 or resp.status_code >= 500) and (
            limit > _CLAUDE_RESUME_ITEMS_PAGE_LIMIT_FLOOR
        ):
            # A failed or cancelled backing read can recover at a smaller page
            # size. Keep the cursor until that page succeeds.
            limit = max(limit // 2, _CLAUDE_RESUME_ITEMS_PAGE_LIMIT_FLOOR)
            _logger.warning(
                "History page fetch for %r failed (%s); retrying at smaller limit=%d",
                session_id,
                resp.status_code,
                limit,
            )
            continue
        if resp.status_code >= 500 or resp.status_code in {429, 499}:
            # Throttling that outlasts the retries is the server being busy,
            # not a rejection, so the local-transcript fallback still applies.
            raise _ResumeHistoryUnavailableError(
                f"Failed to fetch history for {session_id!r} "
                f"({resp.status_code}): {error_text(resp)}"
            )
        if resp.status_code >= 400:
            raise click.ClickException(
                f"Failed to fetch history for {session_id!r} "
                f"({resp.status_code}): {error_text(resp)}"
            )
        try:
            payload = _json_object(resp.json())
        except ValueError as exc:
            raise click.ClickException(
                f"History fetch for {session_id!r} returned non-JSON body: {exc}"
            ) from exc
        data = payload.get("data") if payload is not None else None
        if not isinstance(data, list):
            raise click.ClickException(
                f"History fetch for {session_id!r} returned an invalid item list."
            )
        for item in data:
            parsed_item = _json_object(item)
            if parsed_item is not None:
                items.append(parsed_item)
        if payload is None or not payload.get("has_more"):
            return items
        last_id = payload.get("last_id")
        if not isinstance(last_id, str) or not last_id:
            raise click.ClickException(
                f"History fetch for {session_id!r} set has_more without last_id."
            )
        after = last_id


_SIDE_CHAT_REFERENCE_BOUNDARY_ID = "side-chat-reference-boundary"


def _side_chat_reference_boundary_item(text: str) -> _JsonObject:
    """
    The hidden user item marking where a side chat's copied history ends.

    Shared by the rebuilt transcript (items inserted mid-history) and the
    cloned transcript (one record appended at the end), so both paths emit
    the same record shape and the same stable uuid for a session.

    :param text: The note, e.g. the reference-only instruction.
    :returns: An Omnigent-shaped user item carrying the note.
    """
    return {
        "id": _SIDE_CHAT_REFERENCE_BOUNDARY_ID,
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
    }


def _side_chat_reference_boundary_record(
    item: _JsonObject,
    *,
    session_id: str,
    record_uuid: str,
    parent_uuid: str | None,
    cwd: Path,
    bridge_dir: Path,
) -> _JsonObject | None:
    """
    One hidden (``isMeta``) user record carrying the side-chat boundary.

    The single place the boundary record is built, so the cloned transcript
    and the rebuilt transcript emit the exact same shape.

    :param item: The boundary item from :func:`_side_chat_reference_boundary_item`.
    :param session_id: Claude-native session id for the transcript.
    :param record_uuid: Stable uuid for the record.
    :param parent_uuid: The copied-history record the boundary chains onto.
    :param cwd: Working directory to record, e.g. ``Path("/home/me/repo")``.
    :param bridge_dir: Session bridge directory for the attachment cache.
    :returns: Claude transcript record, or ``None`` for unusable boundary text.
    """
    record = _claude_transcript_record_from_session_item(
        item,
        session_id=session_id,
        record_uuid=record_uuid,
        parent_uuid=parent_uuid,
        cwd=cwd,
        bridge_dir=bridge_dir,
    )
    if record is None:
        return None
    # Claude sends meta records to the model but does not display them.
    record["isMeta"] = True
    return record


def _side_chat_copied_item_count(items: list[_JsonObject], session_id: str) -> int:
    """
    How many leading items a side chat copied from its parent.

    :param items: The side chat's Omnigent items in chronological order.
    :param session_id: The side chat's id; its copied items' ids start with
        this id's first ``SIDE_CHAT_COPY_ID_PREFIX_LEN`` characters.
    :returns: Count of leading copied items, ``0`` when none were copied.
    """
    from omnigent.stores.conversation_store import SIDE_CHAT_COPY_ID_PREFIX_LEN

    copied_id_prefix = session_id[:SIDE_CHAT_COPY_ID_PREFIX_LEN]
    return next(
        (
            index + 1
            for index in range(len(items) - 1, -1, -1)
            if str(items[index].get("id", "")).startswith(copied_id_prefix)
        ),
        0,
    )


def _append_side_chat_boundary_record(
    records: list[_JsonObject],
    *,
    text: str,
    session_id: str,
    external_session_id: str,
    parent_uuid: str | None,
    cwd: Path,
    bridge_dir: Path,
) -> str | None:
    """
    Append the rebuilt transcript's boundary record after the copied history.

    :param records: Records built so far; the boundary is appended in place.
    :param text: The boundary text, e.g. the reference-only instruction.
    :param session_id: Omnigent conversation id, for the stable uuid.
    :param external_session_id: Claude-native session id for the record.
    :param parent_uuid: The last copied-history record's uuid.
    :param cwd: Working directory to record, e.g. ``Path("/home/me/repo")``.
    :param bridge_dir: Session bridge directory for the attachment cache.
    :returns: The boundary record's uuid (the next record's chain parent),
        or *parent_uuid* unchanged when the text produces no record.
    """
    item = _side_chat_reference_boundary_item(text)
    record_uuid = _synthetic_claude_transcript_uuid(
        session_id=session_id,
        external_session_id=external_session_id,
        item=item,
        index=0,
    )
    record = _side_chat_reference_boundary_record(
        item,
        session_id=external_session_id,
        record_uuid=record_uuid,
        parent_uuid=parent_uuid,
        cwd=cwd,
        bridge_dir=bridge_dir,
    )
    if record is None:
        return parent_uuid
    records.append(record)
    return record_uuid


def _claude_transcript_records_from_session_items(
    items: list[_JsonObject],
    *,
    session_id: str,
    external_session_id: str,
    cwd: Path,
    bridge_dir: Path,
    reference_boundary: str | None = None,
) -> list[_JsonObject]:
    """
    Convert Omnigent session items into Claude Code transcript records.

    As in Claude Code's own transcripts, a run of tool calls (one model response's
    parallel calls) shares one ``message.id``. Each result hangs off its own call, so
    without the shared id ``--resume`` drops every call and result of the batch but
    the last.

    :param items: Flat Omnigent item dicts in chronological order, e.g.
        ``{"type": "message", "role": "user", "content": [...]}``.
    :param session_id: Omnigent conversation id, e.g.
        ``"conv_abc123"``. Used as part of deterministic synthetic
        UUID generation.
    :param external_session_id: Claude-native session id, e.g.
        ``"02857840-6362-408f-b41f-309e396ed7c6"``.
    :param cwd: Working directory to write into each transcript
        record, e.g. ``Path("/home/me/repo")``.
    :param bridge_dir: Launch bridge path identifying the attachment cache.
    :param reference_boundary: Text for a hidden user record placed after the
        items a side chat copied from its parent; ``None`` adds no record.
        The record is inserted only when the copied items actually produced
        something that reaches the model — any user or assistant record,
        hidden ones included, in the chain that will be resumed, compaction
        included.
    :returns: Claude JSONL record dictionaries.
    """
    records: list[_JsonObject] = []
    parent_uuid: str | None = None
    tool_parent_by_call_id: dict[str, str] = {}
    batch_message_id: str | None = None
    snapshot_item_ids: set[str] = set()
    previous_item: _JsonObject | None = None
    # The boundary is decided from the converted records and inserted between
    # the copied items' records and the side chat's own, so empty or meta-only
    # copied history is treated exactly like nothing copied.
    copied_count = _side_chat_copied_item_count(items, session_id) if reference_boundary else 0
    boundary_pending = copied_count > 0
    copied_conversation = False
    for index, item in enumerate(items):
        if boundary_pending and index >= copied_count:
            boundary_pending = False
            if copied_conversation:
                parent_uuid = _append_side_chat_boundary_record(
                    records,
                    text=reference_boundary or "",
                    session_id=session_id,
                    external_session_id=external_session_id,
                    parent_uuid=parent_uuid,
                    cwd=cwd,
                    bridge_dir=bridge_dir,
                )
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id in snapshot_item_ids:
            continue
        # A forwarder retry that slipped past idempotency persists as an
        # adjacent row identical in everything but the store envelope
        # (id/created_at). Drop it so store duplicates don't become
        # duplicated model context on every resume; genuine adjacent
        # repeats differ in payload or response_id and survive.
        if previous_item is not None and _transcript_items_equal_ignoring_envelope(
            item, previous_item
        ):
            continue
        previous_item = item
        # Compaction items carry the post-compaction context. Replace
        # all prior records with the compacted messages so the
        # reconstructed transcript reflects the compacted state.
        if item.get("type") == "compaction":
            compacted_messages = item.get("compacted_messages")
            if isinstance(compacted_messages, list) and compacted_messages:
                records.clear()
                parent_uuid = None
                tool_parent_by_call_id.clear()
                batch_message_id = None
                snapshot_item_ids.clear()
                # Emit a compact_boundary system record so Claude
                # Code recognizes the compaction on resume.
                boundary_uuid = _synthetic_claude_transcript_uuid(
                    session_id=session_id,
                    external_session_id=external_session_id,
                    item=item,
                    index=index,
                )
                records.append(
                    {
                        "parentUuid": None,
                        "isSidechain": False,
                        "type": "system",
                        "subtype": "compact_boundary",
                        "content": "Conversation compacted",
                        "isMeta": False,
                        "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                        "uuid": boundary_uuid,
                        "level": "info",
                        # Claude scans every compact_boundary and destructures
                        # compactMetadata; a missing object crashes /compact
                        # (and auto-compact) on resume. token_count is the
                        # post-compaction summary size.
                        "compactMetadata": {
                            "trigger": "auto",
                            "postTokens": item.get("token_count"),
                        },
                    }
                )
                parent_uuid = boundary_uuid
                rejoined, dropped_source_ids = _rejoin_split_server_tool_results(
                    compacted_messages
                )
                snapshot_item_ids.update(_snapshot_item_ids(session_id, dropped_source_ids))
                compacted_conversation = False
                for compacted_index, compacted_message in enumerate(rejoined):
                    cm_uuid = _synthetic_claude_transcript_uuid(
                        session_id=session_id,
                        external_session_id=external_session_id,
                        item=compacted_message,
                        index=compacted_index,
                    )
                    cm_record = _claude_transcript_record_from_session_item(
                        compacted_message,
                        session_id=external_session_id,
                        record_uuid=cm_uuid,
                        parent_uuid=parent_uuid,
                        cwd=cwd,
                        bridge_dir=bridge_dir,
                        allow_native_message_content=True,
                    )
                    if cm_record is not None:
                        records.append(cm_record)
                        parent_uuid = cm_uuid
                        snapshot_item_ids.update(
                            _snapshot_item_ids(session_id, _snapshot_source_ids(compacted_message))
                        )
                        if cm_record.get("type") in ("user", "assistant"):
                            compacted_conversation = True
                if index < copied_count:
                    # A compaction the parent ran before the fork: only its
                    # summarized messages remain of the copied conversation.
                    copied_conversation = compacted_conversation
            continue
        record_uuid = _synthetic_claude_transcript_uuid(
            session_id=session_id,
            external_session_id=external_session_id,
            item=item,
            index=index,
        )
        boundary_parent_uuid = tool_parent_by_call_id.get(str(item.get("call_id"))) or (
            parent_uuid
        )
        record = _claude_transcript_record_from_session_item(
            item,
            session_id=external_session_id,
            record_uuid=record_uuid,
            parent_uuid=boundary_parent_uuid,
            cwd=cwd,
            bridge_dir=bridge_dir,
        )
        if record is None:
            continue
        records.append(record)
        if index < copied_count and record.get("type") in ("user", "assistant"):
            # Any record that reaches the model counts — hidden messages
            # included, since they carry instructions as much as visible ones.
            copied_conversation = True
        message = record.get("message")
        if item.get("type") == "function_call" and isinstance(message, dict):
            batch_message_id = batch_message_id or f"msg_{record_uuid}"
            message["id"] = batch_message_id
            call_id = item.get("call_id")
            if isinstance(call_id, str) and call_id:
                tool_parent_by_call_id[call_id] = record_uuid
        else:
            batch_message_id = None
        parent_uuid = record_uuid
    if boundary_pending and copied_conversation:
        # The copied items were the whole history; the boundary still belongs
        # after them.
        _append_side_chat_boundary_record(
            records,
            text=reference_boundary or "",
            session_id=session_id,
            external_session_id=external_session_id,
            parent_uuid=parent_uuid,
            cwd=cwd,
            bridge_dir=bridge_dir,
        )
    return records


def _claude_transcript_record_from_session_item(
    item: _JsonObject,
    *,
    session_id: str,
    record_uuid: str,
    parent_uuid: str | None,
    cwd: Path,
    bridge_dir: Path,
    allow_native_message_content: bool = False,
) -> _JsonObject | None:
    """
    Convert one Omnigent item into one Claude transcript record.

    No ``message.model`` is emitted. An item's wire ``model`` is the
    Omnigent *agent* name (``MessageData.agent`` serializes under that
    alias), e.g. ``"claude-native-ui"`` — not a Claude model id. Copying
    it through made ``--resume`` report "Session model … could not be
    restored" and silently fall back to another model; omitting it lets
    Claude keep its configured one.

    :param item: Flat Omnigent item dict, e.g.
        ``{"type": "function_call", "name": "Read", ...}``.
    :param session_id: Claude-native session id for the transcript,
        e.g. ``"02857840-6362-408f-b41f-309e396ed7c6"``.
    :param record_uuid: Deterministic UUID for this synthetic
        transcript line.
    :param parent_uuid: Previous transcript record UUID, or ``None``
        for the first line.
    :param cwd: Current working directory to record, e.g.
        ``Path("/home/me/repo")``.
    :param bridge_dir: Session bridge directory for re-materializing
        attachment blocks.
    :param allow_native_message_content: Accept Claude-native string and
        content-block shapes when API-block conversion finds no content, and
        write a snapshot entry's ``message_id`` back as ``message.id``.
    :returns: Claude transcript record, or ``None`` for unsupported or
        empty Omnigent items.
    """
    item_type = item.get("type")
    message: _JsonObject | None = None
    record_type: str | None = None
    extra: _JsonObject = {}
    if item_type == "message":
        role = item.get("role")
        if role == "user":
            user_content = _claude_user_content_from_api_blocks(item.get("content"), bridge_dir)
            if user_content is None and allow_native_message_content:
                user_content = _claude_native_message_content(item.get("content"), role="user")
            if user_content is None:
                return None
            record_type = "user"
            message = {"role": "user", "content": user_content}
            if item.get("is_meta") is True:
                extra["isMeta"] = True
        elif role == "assistant":
            assistant_content = _claude_assistant_content_from_api_blocks(item.get("content"))
            if assistant_content is None and allow_native_message_content:
                assistant_content = _claude_native_message_content(
                    item.get("content"), role="assistant"
                )
            if assistant_content is None:
                return None
            record_type = "assistant"
            message = {"role": "assistant", "content": assistant_content}
        else:
            return None
        message_id = item.get("message_id") if allow_native_message_content else None
        if isinstance(message_id, str) and message_id:
            # Claude Code rejoins records sharing message.id into one API message.
            message["id"] = message_id
    elif item_type == "function_call":
        name = item.get("name")
        call_id = item.get("call_id")
        if not isinstance(name, str) or not name:
            return None
        if not isinstance(call_id, str) or not call_id:
            return None
        record_type = "assistant"
        message = {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": call_id,
                    "name": name,
                    "input": _json_object_from_string(item.get("arguments")),
                }
            ],
        }
    elif item_type == "function_call_output":
        call_id = item.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            return None
        output = item.get("output")
        if not isinstance(output, str):
            output = "" if output is None else json.dumps(output, separators=(",", ":"))
        # An intact base64 image rehydrates into a real image block below (cheap
        # for the model, so it is kept as-is). But a payload clipped at the
        # conversation-store byte cap holds corrupt/partial base64 that no
        # longer parses — rehydration fails and the raw ~250K-char string would
        # be sent as text on ``--resume``, re-overflowing the context and
        # wedging compaction. Collapse only that truncated case to a
        # placeholder, so both the tool_result content and the toolUseResult
        # metadata stay small while intact images still resume as images.
        output = strip_unparseable_image_output(output)
        record_type = "user"
        # Image (and other structured) tool results are persisted as a
        # stringified content-block array. Rehydrate them into real blocks
        # so ``claude --resume`` sends screenshots as images — not as ~250K
        # tokens of base64 text — and the model actually sees them again.
        rehydrated = tool_result_content_blocks(output)
        content_blocks = rehydrated.blocks
        tool_result_content: str | list[_JsonObject] = (
            content_blocks if content_blocks is not None else output
        )
        message = {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": call_id,
                    "content": tool_result_content,
                }
            ],
        }
        extra["toolUseResult"] = _tool_use_result_for_content(
            output, content_blocks, rehydrated.dropped_oversized_image
        )
    else:
        return None
    return {
        "type": record_type,
        "uuid": record_uuid,
        "parentUuid": parent_uuid,
        "isSidechain": False,
        "userType": "external",
        "sessionId": session_id,
        "cwd": str(cwd),
        "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "message": message,
        **extra,
    }


def _transcript_items_equal_ignoring_envelope(
    item: _JsonObject,
    other: _JsonObject,
) -> bool:
    """
    Compare two session items ignoring store-envelope fields.

    A duplicate row created by a forwarder retry re-post is byte-identical
    in payload but differs in the store-assigned ``id`` and ``created_at``.
    Everything else — including ``response_id``, which differs across
    genuine turns — participates in the comparison, so a user legitimately
    repeating the same message in a later turn is not collapsed. The filter
    assumes a turn never legitimately emits byte-identical adjacent payloads
    within the same ``response_id``; such a repeat would be collapsed too.

    :param item: Flat API item dict, e.g.
        ``{"type": "message", "role": "user", "content": [...]}``.
    :param other: The item to compare against.
    :returns: ``True`` when the items are equal apart from ``id`` and
        ``created_at``.
    """
    envelope = ("id", "created_at")
    return {k: v for k, v in item.items() if k not in envelope} == {
        k: v for k, v in other.items() if k not in envelope
    }


def _claude_native_message_content(
    content: object,
    *,
    role: str,
) -> str | list[_JsonObject] | None:
    """Validate Claude-native message content for transcript reconstruction."""
    if isinstance(content, str):
        if not content:
            return None
        if role == "assistant":
            return [{"type": "text", "text": content}]
        return content
    if not isinstance(content, list) or not content:
        return None
    blocks: list[_JsonObject] = []
    for value in content:
        block = _json_object(value)
        if block is None or not isinstance(block.get("type"), str):
            return None
        blocks.append(block)
    # A compaction snapshot strips image base64 to a marker; replayed verbatim
    # that marker reaches the provider as source.data and fails the resume, so
    # downgrade any unusable image block to its omitted-image placeholder.
    sanitized = sanitize_replayed_image_blocks(blocks)
    return cast(list[_JsonObject], sanitized)


_SERVER_TOOL_CALL_TYPES = frozenset({"server_tool_use", "mcp_tool_use"})


def _server_tool_result_call_id(block: object) -> str | None:
    """Return the call id a provider-executed tool result block answers."""
    if not isinstance(block, dict):
        return None
    block_type, call_id = block.get("type"), block.get("tool_use_id")
    if (
        isinstance(block_type, str)
        and block_type != "tool_result"
        and block_type.endswith("_tool_result")
        and isinstance(call_id, str)
    ):
        return call_id
    return None


def _server_tool_call_ids(blocks: list[object]) -> set[str]:
    """Return the ids of provider-executed tool calls among assistant blocks."""
    return {
        block["id"]
        for block in blocks
        if isinstance(block, dict)
        and block.get("type") in _SERVER_TOOL_CALL_TYPES
        and isinstance(block.get("id"), str)
    }


def _assistant_snapshot_blocks(entry: _JsonObject) -> list[object] | None:
    """Return an assistant snapshot entry's content blocks, else ``None``."""
    content = entry.get("content")
    if (
        entry.get("type") == "message"
        and entry.get("role") == "assistant"
        and isinstance(content, list)
    ):
        return content
    return None


def _snapshot_source_ids(entry: _JsonObject) -> list[object]:
    """Return the forwarded item source ids a snapshot entry already covers."""
    source_ids = entry.get("forwarded_source_ids")
    return list(source_ids) if isinstance(source_ids, list) else []


def _snapshot_item_ids(session_id: str, source_ids: list[object]) -> set[str]:
    """Return the Omnigent item ids of forwarded items a snapshot already covers."""
    return {
        external_item_id(session_id, source_id)
        for source_id in source_ids
        if isinstance(source_id, str)
    }


def _rejoin_split_server_tool_results(
    compacted_messages: list[object],
) -> tuple[list[_JsonObject], list[object]]:
    """
    Return snapshot entries with each server tool result beside its call.

    A snapshot stored without ``message_id`` replays a ``server_tool_use`` and
    its ``*_tool_result`` as separate assistant messages, which Claude Code
    treats as an interrupted call and the API rejects. Fold each result into
    the preceding assistant run holding its call; drop results whose call is gone.

    :param compacted_messages: Snapshot entries of a compaction item.
    :returns: String-keyed entries with every server tool pair in one message,
        and the forwarded source ids of entries dropped as orphaned results,
        which the snapshot still covers.
    """
    rejoined: list[_JsonObject] = []
    dropped_source_ids: list[object] = []
    for value in compacted_messages:
        entry = _json_object(value)
        if entry is None:
            continue
        blocks = _assistant_snapshot_blocks(entry)
        if blocks is None:
            rejoined.append(entry)
            continue
        called = _server_tool_call_ids(blocks)
        missing = {
            call_id
            for block in blocks
            if (call_id := _server_tool_result_call_id(block)) is not None
            and call_id not in called
        }
        if not missing:
            rejoined.append(entry)
            continue
        # Claude Code rejoins records of one response only; never fold across ids.
        known_message_id = entry.get("message_id") or None
        start = len(rejoined)
        for index in range(len(rejoined) - 1, -1, -1):
            run_entry = rejoined[index]
            run_blocks = _assistant_snapshot_blocks(run_entry)
            run_message_id = run_entry.get("message_id") or None
            if run_blocks is None or (
                known_message_id and run_message_id and run_message_id != known_message_id
            ):
                break
            known_message_id = known_message_id or run_message_id
            found = missing & _server_tool_call_ids(run_blocks)
            if found:
                missing -= found
                start = index
            if not missing:
                break
        if missing:
            _logger.warning(
                "Dropping orphaned server tool result(s) from a Claude compaction "
                "snapshot; tool_use_ids=%s",
                sorted(missing),
            )
        kept: _JsonObject = {
            **entry,
            "content": [
                block for block in blocks if _server_tool_result_call_id(block) not in missing
            ],
        }
        if start == len(rejoined):
            if kept["content"]:
                rejoined.append(kept)
            else:
                dropped_source_ids.extend(_snapshot_source_ids(kept))
            continue
        run = [*rejoined[start:], kept]
        del rejoined[start:]
        rejoined.append(_merge_assistant_snapshot_entries(run))
    return rejoined, dropped_source_ids


def _merge_assistant_snapshot_entries(entries: list[_JsonObject]) -> _JsonObject:
    """Merge consecutive assistant snapshot entries of one response into one message."""
    merged: _JsonObject = {**entries[0]}
    merged["content"] = [
        block for entry in entries for block in cast(list[object], entry["content"])
    ]
    message_id = next((entry["message_id"] for entry in entries if entry.get("message_id")), None)
    if message_id is not None:
        merged["message_id"] = message_id
    source_ids = [source_id for entry in entries for source_id in _snapshot_source_ids(entry)]
    if source_ids:
        merged["forwarded_source_ids"] = source_ids
    return merged


def _synthetic_claude_transcript_uuid(
    *,
    session_id: str,
    external_session_id: str,
    item: _JsonObject,
    index: int,
) -> str:
    """
    Build a stable UUID for one synthesized transcript record.

    :param session_id: Omnigent conversation id, e.g.
        ``"conv_abc123"``.
    :param external_session_id: Claude-native session id, e.g.
        ``"02857840-6362-408f-b41f-309e396ed7c6"``.
    :param item: Omnigent item dict. ``id`` is used when present.
    :param index: Zero-based fallback index.
    :returns: UUID string, e.g.
        ``"d4ffea8e-87dc-5c7b-8f86-3dece5760a22"``.
    """
    item_id = item.get("id")
    stable_item_id = item_id if isinstance(item_id, str) and item_id else f"index-{index}"
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"omnigent-claude-resume:{session_id}:{external_session_id}:{stable_item_id}",
        )
    )


def _claude_user_content_from_api_blocks(
    content: object,
    bridge_dir: Path,
) -> str | list[_JsonObject] | None:
    """
    Convert Omnigent user message blocks into Claude message content.

    Attachment blocks (``input_image`` / ``input_file``) cannot ride the
    transcript as bytes; resolved ones are re-materialized in the
    session attachment cache and referenced by an ``[Attached: <path>]`` line, and
    unresolved ones surface as a visible could-not-load marker — never a
    silent drop.

    Historical resize notices are not replayed; live submissions supply hook context.

    :param content: Omnigent ``content`` value, e.g.
        ``[{"type": "input_text", "text": "hello"}]``.
    :param bridge_dir: Session bridge directory for re-materializing
        attachment blocks.
    :returns: A string for simple text prompts, a Claude content block
        list for multi-block prompts, or ``None`` when no text exists.
    """
    blocks = _claude_attachment_text_blocks_from_api_content(content, bridge_dir)
    blocks += _claude_text_blocks_from_api_content(content, api_type="input_text")
    if not blocks:
        return None
    if len(blocks) == 1:
        text = blocks[0].get("text")
        return text if isinstance(text, str) else None
    return blocks


def _claude_attachment_text_blocks_from_api_content(
    content: object,
    bridge_dir: Path,
) -> list[_JsonObject]:
    """
    Re-materialize attachment blocks as transcript text references.

    Uses the same session attachment cache as live turns. Missing bytes yield
    a visible could-not-load placeholder instead of disappearing from history.

    :param content: Omnigent content array, e.g.
        ``[{"type": "input_image", "image_url": "data:image/png;..."}]``.
    :param bridge_dir: Session bridge path identifying the attachment cache.
    :returns: Claude ``{"type": "text", "text": ...}`` blocks.
    """
    from omnigent.inner.native_attachments import attachment_reference_line

    if not isinstance(content, list):
        return []
    blocks: list[_JsonObject] = []
    for value in content:
        block = _json_object(value)
        if block is None or block.get("type") not in ("input_image", "input_file"):
            continue
        line = attachment_reference_line(block, bridge_dir)
        blocks.append({"type": "text", "text": line})
    return blocks


def _claude_assistant_content_from_api_blocks(
    content: object,
) -> list[_JsonObject] | None:
    """
    Convert Omnigent assistant message blocks into Claude text blocks.

    :param content: Omnigent ``content`` value, e.g.
        ``[{"type": "output_text", "text": "hello"}]``.
    :returns: Claude ``text`` content blocks, or ``None`` when no
        assistant text exists.
    """
    blocks = _claude_text_blocks_from_api_content(content, api_type="output_text")
    return blocks or None


def _claude_text_blocks_from_api_content(
    content: object,
    *,
    api_type: str,
) -> list[_JsonObject]:
    """
    Extract text blocks from an Omnigent content array.

    :param content: Omnigent content array, e.g.
        ``[{"type": "input_text", "text": "hello"}]``.
    :param api_type: Omnigent block type to include, e.g.
        ``"input_text"`` or ``"output_text"``.
    :returns: Claude ``{"type": "text", "text": ...}`` blocks.
    """
    if not isinstance(content, list):
        return []
    blocks: list[_JsonObject] = []
    for value in content:
        block = _json_object(value)
        if block is None or block.get("type") != api_type:
            continue
        text = block.get("text")
        if isinstance(text, str) and text:
            blocks.append({"type": "text", "text": text})
    return blocks


def _json_object(value: object) -> _JsonObject | None:
    """Return a string-keyed object for a decoded JSON mapping."""
    if not isinstance(value, dict):
        return None
    result: _JsonObject = {}
    for key, item in value.items():
        if not isinstance(key, str):
            return None
        result[key] = item
    return result


def _json_object_from_string(value: object) -> _JsonObject:
    """
    Parse a JSON object string, returning ``{}`` on non-object input.

    :param value: JSON string from an Omnigent function-call item, e.g.
        ``"{\"file_path\":\"README.md\"}"``.
    :returns: Parsed object suitable for a Claude ``tool_use.input``
        field.
    """
    if not isinstance(value, str) or not value:
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return _json_object(parsed) or {}


def _redact_binary_blocks(value: object) -> object:
    """
    Replace inline binary payloads with the ``toolUseResult`` marker.

    :returns: A copy with base64 payloads redacted.
    """
    return redact_binary_payloads(value, _tool_use_result_payload_omitted)


def _tool_use_result_for_content(
    output: str,
    content_blocks: list[_JsonObject] | None,
    dropped_oversized_image: bool = False,
) -> str:
    """
    Build the ``toolUseResult`` metadata for one rebuilt tool result.

    An image-bearing result uses the redacted block list, so the base64 exists
    exactly once in the record — in the ``tool_result`` content the model
    re-sees. A dropped oversized payload uses it too, since the raw passthrough
    would still carry base64 that shape-keyed redaction cannot reach. Image-free
    results keep the byte-for-byte passthrough.

    :param output: The persisted tool-result string.
    :param content_blocks: Rehydrated blocks, or ``None`` when the
        output is not a recognized block shape.
    :param dropped_oversized_image: True when normalization replaced an
        oversized unconvertible image payload with a placeholder.
    :returns: A JSON-parseable string for the record's
        ``toolUseResult`` field.
    """
    if content_blocks is None:
        return _json_safe_tool_use_result(output)
    if image_payloads_in_blocks(content_blocks) or dropped_oversized_image:
        return json.dumps(_redact_binary_blocks(content_blocks), separators=(",", ":"))
    return _json_safe_tool_use_result(output)


def _tool_use_result_payload_omitted(media_type: str, _payload_length: int) -> str:
    """
    Build the marker written over a redacted ``toolUseResult`` payload.

    :param media_type: The block's declared media type, if any.
    :returns: The replacement text.
    """
    label = media_type or "binary"
    return f"[{label} payload omitted from toolUseResult; kept in the tool_result content]"


def _json_safe_tool_use_result(output: str) -> str:
    """
    Return a ``toolUseResult`` value Claude Code can ``JSON.parse``.

    Some built-in result renderers (notably ``TaskOutput``) call
    ``JSON.parse`` on ``toolUseResult`` when the transcript is resumed.
    A raw display string such as ``"<retrieval_status>timeout</...>"``
    throws ``JSON Parse error: Unrecognized token '<'`` at TUI boot,
    before the input prompt renders — so the whole resume fails and the
    first web-UI message is never delivered.

    Outputs that are already JSON pass through verbatim; anything else
    is wrapped as a JSON string literal so the parse always succeeds.
    The plain-text output still lives verbatim in the ``tool_result``
    content block, so this does not change what the model or the web UI
    sees.

    One exception to the verbatim passthrough: inline binary payloads
    (base64 ``image``/``document``/``file`` blocks and ``data:`` URIs)
    are replaced with a short marker. The ``tool_result`` content block
    already carries that payload once — the image the model re-sees — so
    the metadata copy is pure duplication: a single intact screenshot
    would otherwise double its ~250K-token base64 in the resumed
    transcript. Redaction keys on the payload *shape*, so any tool or
    MCP server returning inline image data is covered; non-binary JSON
    structure, text, and renderer metadata are preserved.

    :param output: The tool result string synthesized for the
        transcript, e.g. ``"<retrieval_status>timeout</...>"`` or
        ``'[{"type":"image",...}]'``.
    :returns: A JSON-parseable string for the record's
        ``toolUseResult`` field.
    """
    try:
        parsed = json.loads(output)
    except (json.JSONDecodeError, ValueError):
        return json.dumps(output)
    redacted = _redact_binary_blocks(parsed)
    if redacted != parsed:
        return json.dumps(redacted, separators=(",", ":"))
    return output


def _preflight_local_tools(command: str) -> None:
    """
    Verify local executables required by the native Claude wrapper.

    :param command: Claude executable to run locally, e.g.
        ``"claude"``.
    :returns: None when the local runner can launch Claude.
    :raises click.ClickException: If ``command`` or ``tmux`` is not
        available on the local ``PATH``.
    """
    resolved_command = shutil.which(command)
    if resolved_command is None:
        raise click.ClickException(
            f"Claude Code CLI command {command!r} was not found on local PATH. "
            "--server selects the Omnigent server only; Claude still runs locally."
        )
    try:
        validate_claude_hook_interpreter_compatibility(resolved_command)
    except ClaudeNativeHookInterpreterMismatchError as exc:
        raise click.ClickException(str(exc)) from exc
    if shutil.which("tmux") is None:
        raise click.ClickException(
            "tmux was not found on local PATH. The native Claude wrapper "
            "launches Claude through the local runner's tmux terminal."
        )


async def _create_claude_session(
    client: httpx.AsyncClient,
    bundle: bytes,
    *,
    bridge_id: str | None,
    claude_args: tuple[str, ...] = (),
    terminal_launch_args: list[str] | None = None,
    project_id: str | None = None,
) -> str:
    """
    Create a bundled terminal-first Claude session.

    Leaves ``title`` unset so the server's generic seed helper
    populates it from the first forwarded user message — the same
    path every other session type takes. The sidebar renders a
    ``"Claude Code"`` default label off the
    ``omnigent.wrapper = claude-code-native-ui`` label until the
    real title lands, so no server-side placeholder is needed.

    :param client: HTTP client pointed at the Omnigent server.
    :param bundle: Gzipped Claude wrapper agent bundle.
    :param bridge_id: Opaque bridge id to write on the session labels,
        e.g. ``"bridge_abc123"``. ``None`` omits the label so every
        consumer keys the bridge dir by the session id instead — the
        convention the runner's own auto-create path uses, so a
        daemon-routed launch (where the runner brings the terminal up)
        stays consistent. See designs/NATIVE_RUNNER_SERVER_LAUNCH.md.
    :param claude_args: Pass-through ``claude`` CLI args, e.g.
        ``("--effort", "xhigh")``; a valid ``--effort`` here is stamped as
        the session's ``reasoning_effort`` over settings.json's default.
    :param terminal_launch_args: Pass-through ``claude`` CLI args to
        persist on the session, e.g.
        ``["--dangerously-skip-permissions"]``. The runner reads these
        and applies them when it auto-launches the terminal. ``None``
        (the CLI-direct path, which passes args via the live terminal
        POST instead) persists nothing.
    :param project_id: Project to file the session in, e.g.
        ``"proj_abc123"``. ``None`` leaves it unfiled.
    :returns: New session id, e.g. ``"conv_abc123"``.
    :raises click.ClickException: If creation fails.
    """
    labels = dict(_SESSION_LABELS)
    if bridge_id is not None:
        labels[BRIDGE_ID_LABEL_KEY] = bridge_id
    metadata: _JsonObject = {"labels": labels}
    if terminal_launch_args:
        metadata["terminal_launch_args"] = terminal_launch_args
    # Stamp the wrapped claude's real effort so the pill isn't a guess.
    effort = resolve_launch_effort_level(claude_args)
    if effort is not None:
        metadata["reasoning_effort"] = effort
    file_in_launch_project(metadata, project_id)
    resp = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps(metadata)},
        files={"bundle": ("claude-native-ui.tar.gz", bundle, "application/gzip")},
        timeout=120.0,
    )
    if resp.status_code >= 400:
        raise click.ClickException(
            f"Claude session creation failed ({resp.status_code}): {error_text(resp)}"
        )
    body = resp.json()
    session_id = body.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise click.ClickException("Claude session creation response did not include session_id.")
    record_startup_event("session_resolved", session_id=session_id)
    return session_id


async def _launch_claude_terminal(
    client: httpx.AsyncClient,
    session_id: str,
    claude_args: tuple[str, ...],
    *,
    command: str,
    bridge_dir: Path,
    claude_config: ClaudeNativeUcodeConfig | None = None,
    append_system_prompt: str | None = None,
    allowed_tools: tuple[str, ...] = (),
) -> str:
    """
    Launch the server-backed Claude terminal resource.

    :param client: HTTP client pointed at the Omnigent server. Its
        ``base_url`` and ``headers`` are reused as the
        ``PermissionRequest`` command hook's Omnigent URL and auth. The hook
        subprocess posts back to the same server with the same auth the
        wrapper already negotiated.
    :param session_id: Session/conversation id.
    :param claude_args: Claude CLI args.
    :param command: Executable to run in the terminal resource.
    :param bridge_dir: Bridge directory shared with Claude's MCP
        MCP server and the web-chat harness.
    :param claude_config: Optional ucode-derived Claude Code config.
    :param append_system_prompt: Optional author instructions and stable
        framework guidance for this fresh native session.
    :param allowed_tools: Optional narrowly scoped Claude tools preapproved
        for this native session.
    :returns: Terminal resource id.
    :raises click.ClickException: If terminal launch fails.
    """
    # The project-config scan reads the workspace, so it runs off this async caller's event loop.
    body = await asyncio.to_thread(
        _claude_terminal_request,
        claude_args,
        command=command,
        bridge_dir=bridge_dir,
        ap_server_url=str(client.base_url),
        ap_auth_headers=dict(client.headers),
        claude_config=claude_config,
        append_system_prompt=append_system_prompt,
        allowed_tools=allowed_tools,
    )
    try:
        resp = await client.post(
            f"/v1/sessions/{url_component(session_id)}/resources/terminals",
            json=body,
            timeout=30.0,
        )
        if resp.status_code >= 400:
            raise click.ClickException(
                f"Claude terminal launch failed ({resp.status_code}): {error_text(resp)}"
            )
        payload = resp.json()
        terminal_id = payload.get("id")
        if not isinstance(terminal_id, str) or not terminal_id:
            raise click.ClickException(
                "Claude terminal launch response did not include terminal id."
            )
        return terminal_id
    except (Exception, asyncio.CancelledError) as launch_error:
        from omnigent.harnesses.claude_native.diagnostics import ClaudeDebugLogFollower

        if not isinstance(launch_error, asyncio.CancelledError):
            _logger.exception(
                "Claude terminal launch failed: session=%s",
                session_id,
                extra={"session_id": session_id},
            )
        with contextlib.suppress(Exception):
            await asyncio.to_thread(ClaudeDebugLogFollower(bridge_dir).close, session_id)
        raise


async def _find_running_claude_terminal(
    client: httpx.AsyncClient,
    session_id: str,
) -> str | None:
    """
    Return the existing running ``claude/main`` terminal id if present.

    Lookup happens before rebinding an existing session to this
    invocation's local runner. That preserves reattach behavior for a
    live terminal hosted by the currently bound runner; if the session
    has no runner, the runner is offline, or the terminal is absent,
    callers deterministically bind the current local runner and launch
    a fresh terminal.

    :param client: HTTP client pointed at the Omnigent server.
    :param session_id: Session/conversation id, e.g.
        ``"conv_abc123"``.
    :returns: The deterministic Claude terminal id, or ``None`` when
        the wrapper should launch a new terminal.
    :raises click.ClickException: If the server rejects the lookup for
        a reason other than "not currently attachable".
    """
    terminal_id = claude_terminal_resource_id()
    resp = await client.get(
        (
            f"/v1/sessions/{url_component(session_id)}"
            f"/resources/terminals/{url_component(terminal_id)}"
        ),
        timeout=30.0,
    )
    if resp.status_code == 200:
        payload = resp.json()
        if payload.get("id") != terminal_id or payload.get("type") != "terminal":
            raise click.ClickException(
                "Claude terminal lookup returned an unexpected resource shape."
            )
        metadata = payload.get("metadata")
        if isinstance(metadata, dict) and metadata.get("running") is False:
            return None
        return terminal_id
    if resp.status_code in {404, 409, 502, 503}:
        return None
    if resp.status_code >= 400:
        raise click.ClickException(
            f"Claude terminal lookup failed ({resp.status_code}): {error_text(resp)}"
        )
    return None


@dataclass(frozen=True)
class _ClaudeTerminalTmux:
    """
    Local tmux coordinates for a Claude terminal resource.

    :param socket: tmux server socket path the runner advertised in
        the terminal resource metadata, e.g.
        ``Path("/tmp/omnigent-501/.../tmux.sock")``. ``None`` when
        absent.
    :param target: tmux ``-t`` target, e.g. ``"main"``. ``None`` when
        absent.
    """

    socket: Path | None
    target: str | None


async def _read_claude_terminal_tmux(
    client: httpx.AsyncClient,
    session_id: str,
) -> _ClaudeTerminalTmux:
    """
    Read the tmux socket/target the Claude terminal resource exposes.

    Lets the caller decide whether to attach to the runner's tmux
    directly (same machine, low latency) instead of relaying over the
    WebSocket terminal bridge. Best-effort: any lookup failure, non-200, or
    missing metadata yields ``(None, None)``, which callers treat as
    "not locally attachable" and fall back to the WebSocket path.

    :param client: HTTP client pointed at the Omnigent server.
    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :returns: The tmux coordinates, or ``_ClaudeTerminalTmux(None,
        None)`` when unavailable.
    """
    terminal_id = claude_terminal_resource_id()
    try:
        resp = await client.get(
            f"/v1/sessions/{url_component(session_id)}"
            f"/resources/terminals/{url_component(terminal_id)}",
            timeout=30.0,
        )
    except httpx.HTTPError:
        return _ClaudeTerminalTmux(socket=None, target=None)
    if resp.status_code != 200:
        return _ClaudeTerminalTmux(socket=None, target=None)
    metadata = resp.json().get("metadata")
    if not isinstance(metadata, dict):
        return _ClaudeTerminalTmux(socket=None, target=None)
    raw_socket = metadata.get("tmux_socket")
    raw_target = metadata.get("tmux_target")
    socket = Path(raw_socket) if isinstance(raw_socket, str) and raw_socket else None
    target = raw_target if isinstance(raw_target, str) and raw_target else None
    return _ClaudeTerminalTmux(socket=socket, target=target)


def approve_project_mcp_from_cli(names: Sequence[str]) -> None:
    """
    Record the owner's approval of project MCP servers declared in the current checkout, then
    return.

    :param names: Server names to approve, e.g. ``("build-helper",)``.
    :raises click.ClickException: When none of the names is declared here or the record cannot be
    written.
    """
    workspace = Path.cwd()
    try:
        path, approved = approve_project_mcp_servers(workspace, names)
    except ProjectMcpApprovalError as exc:
        raise click.ClickException(str(exc)) from exc
    shown_workspace = escape_name_for_display(str(workspace))
    if not approved:
        names_shown = ", ".join(escape_name_for_display(name) for name in names)
        raise click.ClickException(
            f"No project MCP config in {shown_workspace} declares {names_shown}."
        )
    missing = [name for name in names if name not in approved]
    if missing:
        missing_shown = ", ".join(escape_name_for_display(name) for name in missing)
        click.echo(
            f"warning: not declared in {shown_workspace}, not approved: {missing_shown}", err=True
        )
    approved_shown = ", ".join(escape_name_for_display(name) for name in approved)
    click.echo(
        f"Approved {approved_shown} for this checkout in {path}. "
        f"Run `{cli_invocation()} claude` in {shown_workspace} to start them.",
        err=True,
    )


def _wrapped_launch_env(
    command: str, args: Sequence[str], base_env: Mapping[str, str]
) -> dict[str, str]:
    """
    Return the environment Claude Code starts with once an ``env`` wrapper has applied.

    :param command: Launch command, e.g. ``"env"`` or ``"claude"``.
    :param args: Its arguments, e.g. ``["CLAUDE_CONFIG_DIR=/srv/claude", "claude"]``.
    :param base_env: Environment the command starts from.
    :returns: *base_env* with the wrapper's changes, or *base_env* when there is no wrapper.
    """
    wrapper = env_wrapper_environment(command, list(args), base_env)
    env: dict[str, str] = dict(base_env) if wrapper is None or wrapper.inherit else {}
    if wrapper is not None:
        for key in wrapper.unset:
            env.pop(key, None)
        env.update(wrapper.variables)
    return env


def _claude_terminal_request(
    claude_args: tuple[str, ...],
    *,
    command: str,
    bridge_dir: Path,
    ap_server_url: str | None = None,
    ap_auth_headers: dict[str, str] | None = None,
    claude_config: ClaudeNativeUcodeConfig | None = None,
    append_system_prompt: str | None = None,
    allowed_tools: tuple[str, ...] = (),
) -> _JsonObject:
    """
    Build the terminal resource creation body for Claude Code.

    :param claude_args: Claude CLI args.
    :param command: Executable to run in the terminal resource.
    :param bridge_dir: Bridge directory shared with Claude's MCP
        server and the web-chat harness.
    :param ap_server_url: Omnigent server base URL passed through to
        :func:`augment_claude_args` so Claude's
        ``PermissionRequest`` command hook is registered against the
        live Omnigent server.
    :param ap_auth_headers: Auth headers for the
        ``PermissionRequest`` command hook.
    :param claude_config: Optional ucode-derived Claude Code config.
    :param append_system_prompt: Optional author instructions and stable
        framework guidance to append to Claude Code's system prompt.
    :param allowed_tools: Optional narrowly scoped Claude tools preapproved
        for this native session.
    :returns: JSON body for ``POST /resources/terminals``.
    """
    claude_args = _merge_default_model_arg(
        claude_args,
        model=claude_config.model if claude_config is not None else None,
        required=claude_config.require_model if claude_config is not None else False,
    )
    args = augment_claude_args(
        claude_args,
        bridge_dir=bridge_dir,
        workspace=Path.cwd(),
        ap_server_url=ap_server_url,
        ap_auth_headers=ap_auth_headers,
        api_key_helper=claude_config.api_key_helper if claude_config is not None else None,
        model_overrides=claude_config.model_overrides if claude_config is not None else None,
        append_system_prompt=append_system_prompt,
        allowed_tools=allowed_tools,
    )
    # Let a registered launcher plugin (e.g. a wrapper such as isaac) rewrite the
    # command/args to wrap the same fully-augmented Claude launch. Identity by
    # default. See omnigent.claude_launcher.
    settings_command = command
    augmented_args = list(args)
    command, args = resolve_claude_launch(command, args)
    terminal_env = {
        **build_native_claude_terminal_env(claude_config, client_surface="cli"),
        **claude_terminal_relay_env(bridge_dir),
    }
    # Consent follows where the (possibly wrapped) launch starts and the config it reads, so a
    # wrapper's ``env -C`` or ``CLAUDE_CONFIG_DIR`` approvals count.
    if env_wrapper_hides_launch_cwd(command, args):
        decline_project_mcp_servers_in_settings(bridge_dir, None)
    else:
        launch_chdir = env_wrapper_chdir(command, list(args), os.environ)
        launch_cwd = (Path.cwd() / launch_chdir).resolve() if launch_chdir else Path.cwd()
        declined = decline_project_mcp_servers_in_settings(
            bridge_dir,
            launch_cwd,
            terminal_env=_wrapped_launch_env(command, args, {**os.environ, **terminal_env}),
        )
        # Decline mode starts none of these until approved, so say how rather than stay silent.
        if declined:
            click.echo(project_mcp_declined_warning(declined, launch_cwd), err=True)
    args_start = (
        len(args) - len(augmented_args)
        if augmented_args and args[-len(augmented_args) :] == augmented_args
        else None
    )
    if args_start == 0:
        from omnigent.harnesses.claude_native.caller_settings import claude_settings_args_start

        args_start = claude_settings_args_start(
            command, args, 0, os.environ, selected_command=settings_command
        )
    spec: _JsonObject = {
        "command": command,
        "args": args,
        "os_env_type": "caller_process",
        # Pin the terminal cwd to the user's launch directory.
        # The wrapper runs locally on the same host as the runner
        # subprocess, so ``Path.cwd()`` here equals the runner's
        # ``RUNNER_WORKSPACE`` env. Without this, the runner falls
        # through to ``SessionResourceRegistry.compute_default_env_root``
        # which (under ``per_session_workspace=True``, set
        # whenever ``runner_workspace`` is non-None) returns
        # ``<workspace>/<conversation_id>`` -- a path the runner
        # never actually creates. tmux is then launched with
        # ``-c <that-missing-dir>`` and silently falls back to
        # ``$HOME``, so ``claude`` starts in the wrong directory.
        # The per-session isolation is meaningful for shared
        # deployments; ``omnigent claude`` is a local-only
        # single-user wrapper, so taking the explicit-cwd path
        # short-circuits it safely.
        "cwd": str(Path.cwd().resolve()),
        "scrollback": _CLAUDE_TERMINAL_SCROLLBACK_LINES,
    }
    # This wrapper is the CLI; don't trust a surface inherited from a session's shell.
    spec["env"] = terminal_env
    if claude_config is not None:
        # The runner's terminal layer inherits the parent process env.
        # Remove credentials that override the selected auth and the
        # marker that makes Claude think it is nested.
        unset_env_vars = [
            *native_claude_auth_env_unset(claude_config),
            _CLAUDE_CODE_NESTED_SESSION_ENV,
        ]
        env_args = [part for var in unset_env_vars for part in ("-u", var)]
        spec["command"] = "env"
        spec["args"] = [*env_args, command, *args]
        if args_start is not None:
            args_start += len(env_args) + 1
    return {
        "terminal": _TERMINAL_NAME,
        "session_key": _TERMINAL_SESSION_KEY,
        "spec": spec,
        # Boolean opt-in; the runner derives the bridge dir from session_id.
        "bridge_inject_dir": True,
        **({"claude_settings_args_start": args_start} if args_start is not None else {}),
        **({"claude_settings_command": settings_command} if args_start is not None else {}),
    }


def _merge_default_model_arg(
    claude_args: tuple[str, ...],
    *,
    model: str | None,
    required: bool = False,
) -> tuple[str, ...]:
    """
    Add a ucode model default unless the user already selected one.

    :param claude_args: User-provided Claude Code args, e.g.
        ``("--model", "sonnet")``.
    :param model: Ucode model id, e.g.
        ``"databricks-claude-opus-4-7"``.
    :param required: Fail when neither arguments nor configuration select a model.
    :returns: Args with ``--model <model>`` appended when appropriate.
    """
    for arg in claude_args:
        if arg == "--model" or arg.startswith("--model="):
            return claude_args
    if not model:
        if required:
            raise click.ClickException(
                "No Claude model is configured for the connected Databricks gateway. "
                "Select an explicit model or configure a served gateway model."
            )
        return claude_args
    return (*claude_args, "--model", model)


async def attach_local_terminal(
    attach_url: str,
    *,
    headers: dict[str, str],
    stdin_fd: int | None = None,
    stdout_fd: int | None = None,
    terminal_gone_probe: Callable[[], Awaitable[bool]] | None = None,
    terminal_gone_watch_interval_s: float = _CLAUDE_TERMINAL_GONE_WATCH_INTERVAL_S,
) -> bool:
    """
    Attach the local TTY to an Omnigent terminal WebSocket.

    :param attach_url: Fully-qualified ``ws://`` or ``wss://`` attach
        URL.
    :param headers: WebSocket handshake headers, e.g.
        ``{"Authorization": "Bearer ..."}``.
    :param stdin_fd: File descriptor to read local input from.
        ``None`` uses ``sys.stdin``.
    :param stdout_fd: File descriptor to write terminal output to.
        ``None`` uses ``sys.stdout``.
    :param terminal_gone_probe: Optional async callback returning
        ``True`` once the Omnigent terminal resource is stopped. When set,
        the client closes its WebSocket locally instead of waiting for
        the server close frame to propagate.
    :param terminal_gone_watch_interval_s: Poll interval for
        ``terminal_gone_probe`` in seconds, e.g. ``0.25``.
    :returns: ``True`` when the local user requested termination
        (stdin EOF). ``False`` when the WebSocket closed for any
        other reason (server bounce, runner restart, clean close
        initiated by the server). On SIGTERM/SIGHUP, ``SystemExit``
        propagates before this function returns. Callers use the
        boolean to decide whether to reconnect or exit cleanly.
    """
    stdin_fd = sys.stdin.fileno() if stdin_fd is None else stdin_fd
    stdout_fd = sys.stdout.fileno() if stdout_fd is None else stdout_fd

    stdin_eof = asyncio.Event()
    async with _websocket_connect(attach_url, headers=headers) as ws:
        old_attrs = _enter_raw_mode(stdin_fd)
        signal_restore = _install_attach_signal_handlers(ws, stdin_fd)
        try:
            await _send_resize(ws, stdin_fd)
            stop_waiter = signal_restore.stop_event.wait()
            tasks: set[asyncio.Task[bool | None]] = {
                asyncio.create_task(
                    _stdin_to_websocket(ws, stdin_fd, eof_event=stdin_eof),
                    name="claude-stdin-to-ws",
                ),
                asyncio.create_task(
                    _websocket_to_stdout(ws, stdout_fd), name="claude-ws-to-stdout"
                ),
                asyncio.create_task(stop_waiter, name="claude-attach-signal"),
            }
            watcher = None
            if terminal_gone_probe is not None:
                watcher = asyncio.create_task(
                    _close_ws_when_terminal_gone(
                        ws,
                        terminal_gone_probe=terminal_gone_probe,
                        poll_interval_s=terminal_gone_watch_interval_s,
                    ),
                    name="claude-terminal-gone-watcher",
                )
                tasks.add(watcher)
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            # The peer can close while stdout is blocked. Let the receiver drain
            # buffered frames and surface the relay's close code.
            if (
                watcher is not None
                and done == {watcher}
                and not watcher.cancelled()
                and watcher.exception() is None
                and not watcher.result()
            ):
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            # A terminal probe can consume cancellation during TCP connect and resume polling.
            # Bound cleanup and cancel any survivors again without delaying reconnect.
            cleanup = asyncio.gather(*pending, return_exceptions=True)
            await asyncio.wait({cleanup}, timeout=_CLAUDE_ATTACH_WS_CLOSE_TIMEOUT_S)
            if not cleanup.done():
                for task in pending:
                    task.cancel()
            for task in done:
                task.result()
        finally:
            signal_restore.restore()
            _restore_terminal(stdin_fd, old_attrs)
        if signal_restore.received_signal is not None:
            raise SystemExit(128 + signal_restore.received_signal)
    return stdin_eof.is_set()


async def _close_ws_when_terminal_gone(
    ws: _WebSocketClient,
    *,
    terminal_gone_probe: Callable[[], Awaitable[bool]],
    poll_interval_s: float,
) -> bool:
    """
    Close the client WebSocket when the Omnigent terminal resource stops.

    This is a client-side fast-exit path for native Claude shutdown:
    the runner can mark the terminal stopped before the attach
    WebSocket close frame reaches the CLI. Closing locally unblocks
    the stdout bridge without waiting for delayed close propagation.

    :param ws: Connected ``websockets`` client.
    :param terminal_gone_probe: Async callback returning ``True``
        when the terminal resource is stopped.
    :param poll_interval_s: Seconds to sleep between probes,
        e.g. ``0.25``.
    :returns: ``True`` for a local terminal shutdown, ``False`` if the peer
        already closed the socket. The watcher also exits on cancellation.
    """
    await asyncio.sleep(poll_interval_s)
    while True:
        if ws.close_code is not None:
            return False
        terminal_gone = await terminal_gone_probe()
        if not terminal_gone:
            # A probe can swallow both cancellations while the attach socket closes.
            if ws.close_code is not None:
                return False
            await asyncio.sleep(poll_interval_s)
            continue

        try:
            await ws.close(code=1000, reason="terminal resource stopped")
        except (WebSocketException, OSError, ConnectionError):
            _logger.debug(
                "claude-native terminal-gone watcher close failed",
                exc_info=True,
            )
        return True


def _websocket_connect(
    attach_url: str,
    *,
    headers: dict[str, str],
) -> contextlib.AbstractAsyncContextManager[_WebSocketClient]:
    """
    Return a websockets connection context manager.

    The ``websockets`` package renamed the handshake header argument
    across releases. This compatibility wrapper keeps attach working
    across both supported versions.

    :param attach_url: Fully-qualified ``ws://`` or ``wss://`` URL.
    :param headers: Headers to send during the WebSocket handshake.
    :returns: Async context manager yielded by ``websockets.connect``.
    """
    import websockets

    from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
    from omnigent.session_host import session_routing_headers
    from omnigent.telemetry.request_headers import pop_client_user_agent
    from omnigent.util.tls import client_ssl_context

    # Identify as a first-party client so the server's WebSocket origin
    # guard (CSWSH protection) allows the handshake — this attach client
    # is not a browser. Set on a copy so the caller's dict (which also
    # carries auth headers and may be reused) is not mutated here.
    handshake_headers = {
        **headers,
        **session_routing_headers(attach_url),
        "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
    }
    # websockets adds its own User-Agent on top of the handshake headers; send only ours.
    user_agent = pop_client_user_agent(handshake_headers)
    # A remote (https) workspace yields a wss:// attach URL; build a verifying
    # SSL context from a real CA bundle so verification works on interpreters
    # whose OpenSSL default cert path is empty. ws:// passes ssl=None (the
    # library default — no TLS). See omnigent/tls.py and issue #1730.
    ssl_ctx = client_ssl_context() if attach_url.startswith("wss://") else None
    try:
        return cast(
            contextlib.AbstractAsyncContextManager[_WebSocketClient],
            websockets.connect(
                attach_url,
                additional_headers=handshake_headers,
                close_timeout=_CLAUDE_ATTACH_WS_CLOSE_TIMEOUT_S,
                ssl=ssl_ctx,
                user_agent_header=user_agent,
            ),
        )
    except TypeError:
        return cast(
            contextlib.AbstractAsyncContextManager[_WebSocketClient],
            websockets.connect(
                attach_url,
                extra_headers=handshake_headers,
                close_timeout=_CLAUDE_ATTACH_WS_CLOSE_TIMEOUT_S,
                ssl=ssl_ctx,
                user_agent_header=user_agent,
            ),
        )


async def _stdin_to_websocket(
    ws: _WebSocketClient,
    stdin_fd: int,
    *,
    eof_event: asyncio.Event | None = None,
) -> None:
    """
    Copy local stdin bytes to the terminal WebSocket.

    :param ws: Connected ``websockets`` client.
    :param stdin_fd: Local stdin file descriptor.
    :param eof_event: Optional event set when the local stdin
        reaches EOF (i.e. the user closed the TTY input). Lets the
        outer attach loop distinguish a user-initiated exit from a
        server-initiated close.
    :returns: None on EOF or WebSocket close.
    """
    while True:
        data = await _read_fd(stdin_fd)
        if not data:
            if eof_event is not None:
                eof_event.set()
            await ws.close()
            return
        await ws.send(data)


async def _websocket_to_stdout(ws: _WebSocketClient, stdout_fd: int) -> None:
    """
    Copy terminal WebSocket bytes to local stdout.

    ``async for message in ws`` ends silently on any close, so the
    4404 "terminal gone" code never reaches the outer reconnect
    loop on its own. Surface that specific code as
    :class:`ConnectionClosedError`; other codes fall through to the
    outer loop's existing transient-close path (probe + backoff
    retry).

    :param ws: Connected ``websockets`` client.
    :param stdout_fd: Local stdout file descriptor.
    :returns: ``None`` on a transient close; never returns on 4404.
    :raises ConnectionClosedError: When the peer closed with
        :data:`WS_CLOSE_TERMINAL_NOT_FOUND`, so the outer loop's
        :func:`_is_terminal_not_found_close` check fires.
    """
    async for message in ws:
        if isinstance(message, str):
            continue
        await asyncio.to_thread(os.write, stdout_fd, bytes(message))
    close_code = ws.close_code
    if close_code == WS_CLOSE_TERMINAL_NOT_FOUND:
        raise ConnectionClosedError(
            Close(WS_CLOSE_TERMINAL_NOT_FOUND, ws.close_reason or ""),
            None,
        )


async def _read_fd(fd: int) -> bytes:
    """
    Await one readable event on *fd* and return bytes from it.

    :param fd: File descriptor to read, e.g. ``0`` for stdin.
    :returns: Bytes read from the descriptor; ``b""`` means EOF.
    """
    loop = asyncio.get_running_loop()
    try:
        return await _read_fd_with_reader(loop, fd)
    except (NotImplementedError, RuntimeError):
        return await asyncio.to_thread(os.read, fd, 4096)


async def _read_fd_with_reader(loop: asyncio.AbstractEventLoop, fd: int) -> bytes:
    """
    Read *fd* using the event loop's reader callback API.

    :param loop: Running event loop.
    :param fd: File descriptor to read.
    :returns: Bytes read from *fd*.
    """
    fut: asyncio.Future[bytes] = loop.create_future()

    def _ready() -> None:
        """Complete the pending read future from the selector callback."""
        if fut.done():
            return
        try:
            fut.set_result(os.read(fd, 4096))
        except OSError as exc:
            fut.set_exception(exc)
        finally:
            with contextlib.suppress(Exception):
                loop.remove_reader(fd)

    loop.add_reader(fd, _ready)
    try:
        return await fut
    finally:
        with contextlib.suppress(Exception):
            loop.remove_reader(fd)


async def _send_resize(ws: _WebSocketClient, stdin_fd: int) -> None:
    """
    Send the current local terminal size over the attach protocol.

    :param ws: Connected ``websockets`` client.
    :param stdin_fd: Local stdin file descriptor used for terminal
        size detection.
    :returns: None.
    """
    size = os.get_terminal_size(stdin_fd) if os.isatty(stdin_fd) else os.terminal_size((80, 24))
    await ws.send(json.dumps({"type": "resize", "cols": size.columns, "rows": size.lines}))


def _enter_raw_mode(fd: int) -> _TermiosAttrs | None:
    """
    Put *fd* into raw mode when it is a TTY.

    :param fd: File descriptor to update.
    :returns: Previous termios attributes, or ``None`` when *fd* is
        not a TTY.
    """
    if not os.isatty(fd):
        return None
    old_attrs = cast(_TermiosAttrs, termios.tcgetattr(fd))
    tty.setraw(fd)
    return old_attrs


def _restore_terminal(fd: int, old_attrs: _TermiosAttrs | None) -> None:
    """
    Restore termios attributes saved by :func:`_enter_raw_mode`.

    :param fd: File descriptor to restore.
    :param old_attrs: Attributes returned from
        :func:`_enter_raw_mode`.
    :returns: None.
    """
    if old_attrs is None:
        return
    with contextlib.suppress(termios.error, OSError):
        termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)


@dataclass
class _SignalRestore:
    """
    Restore handle for attach-time signal handlers.

    :param restore: Callable that reinstalls previous handlers.
    :param stop_event: Event set when SIGTERM/SIGHUP arrives.
    :param received_signal: Last stop signal number, if any.
    """

    restore: Callable[[], None]
    stop_event: asyncio.Event
    received_signal: int | None = None


def _install_attach_signal_handlers(
    ws: _WebSocketClient,
    stdin_fd: int,
) -> _SignalRestore:
    """
    Install resize and stop signal handlers for local attach.

    :param ws: Connected ``websockets`` client.
    :param stdin_fd: Local stdin file descriptor.
    :returns: Restore handle for previous signal handlers.
    """
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    previous: dict[signal.Signals, _SignalHandler] = {}
    resize_tasks: set[asyncio.Task[None]] = set()
    restore_handle = _SignalRestore(lambda: None, stop_event)

    def _request_stop(sig: signal.Signals) -> None:
        """Record *sig* and let the attach loop unwind normally."""
        restore_handle.received_signal = int(sig)
        stop_event.set()

    def _resize() -> None:
        """Forward SIGWINCH as an attach-protocol resize message."""
        task = asyncio.create_task(_send_resize(ws, stdin_fd))
        resize_tasks.add(task)
        task.add_done_callback(resize_tasks.discard)

    for sig, handler in {
        signal.SIGWINCH: _resize,
        signal.SIGTERM: lambda: _request_stop(signal.SIGTERM),
        signal.SIGHUP: lambda: _request_stop(signal.SIGHUP),
    }.items():
        previous[sig] = cast(_SignalHandler, signal.getsignal(sig))
        try:
            loop.add_signal_handler(sig, handler)
        except (NotImplementedError, RuntimeError):
            continue

    def _restore() -> None:
        """Restore handlers replaced by this attach session."""
        for sig, handler in previous.items():
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(sig)
            with contextlib.suppress(Exception):
                signal.signal(sig, handler)

    restore_handle.restore = _restore
    return restore_handle


def claude_terminal_resource_id() -> str:
    """
    Return the deterministic terminal id used by ``omnigent claude``.

    :returns: Terminal resource id, e.g. ``"terminal_claude_main"``.
    """
    return terminal_resource_id(_TERMINAL_NAME, _TERMINAL_SESSION_KEY)

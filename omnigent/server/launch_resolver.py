"""Shared harness resolution and native terminal launch settings."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from omnigent.harness_plugins import (
    ANTIGRAVITY_NATIVE_CODING_AGENT,
    CLAUDE_NATIVE_CODING_AGENT,
    CODEX_NATIVE_CODING_AGENT,
    CURSOR_NATIVE_CODING_AGENT,
    KIMI_NATIVE_CODING_AGENT,
)
from omnigent.native.native_coding_agents import native_coding_agent_for_agent_name
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS

if TYPE_CHECKING:
    from omnigent.entities import Agent
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.spec import AgentSpec

_logger = logging.getLogger("omnigent.server.routes.sessions")

_CLAUDE_NATIVE_HARNESS = CLAUDE_NATIVE_CODING_AGENT.harness
_CODEX_NATIVE_HARNESS = CODEX_NATIVE_CODING_AGENT.harness
_CURSOR_NATIVE_HARNESS = CURSOR_NATIVE_CODING_AGENT.harness
_KIMI_NATIVE_HARNESS = KIMI_NATIVE_CODING_AGENT.harness
_ANTIGRAVITY_NATIVE_HARNESS = ANTIGRAVITY_NATIVE_CODING_AGENT.harness
_MAX_TERMINAL_LAUNCH_ARGS = 256
_MAX_TERMINAL_LAUNCH_ARG_LEN = 4096


def _create_resolved_harness(
    agent: Agent,
    harness_override: str | None,
    agent_cache: AgentCache | None,
) -> str | None:
    """Resolve the harness a create will run on, before any row exists.

    :param agent: The bound agent row.
    :param harness_override: The request's raw ``harness_override``, if any.
    :param agent_cache: Cache for loading the agent's parsed spec.
    :returns: The canonical harness id, or ``None`` when it cannot be resolved.
    """
    from omnigent.harness_aliases import canonicalize_harness

    native_agent = native_coding_agent_for_agent_name(agent.name)
    if native_agent is not None:
        return native_agent.harness
    if harness_override:
        return canonicalize_harness(harness_override) or harness_override
    if agent_cache is None:
        return None
    try:
        loaded = agent_cache.load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
    except (KeyError, AttributeError, ValueError, ImportError, OSError):
        # An unloadable spec just means "harness unknown"; the create's own
        # validation reports it.
        _logger.debug("create-time routing: agent %r failed to load", agent.name, exc_info=True)
        return None
    return canonicalize_harness(_spec_harness(loaded.spec)) or None


def _validate_terminal_launch_args(value: list[str] | None) -> list[str] | None:
    """
    Validate per-session native-terminal pass-through args.

    Enforces a flat list of strings within bounded count / length.
    The flat-list shape is the security boundary: there is no key for
    a caller to smuggle internal launch wiring (bridge dir, Omnigent URL,
    auth) through — those stay runner-owned (see
    designs/NATIVE_RUNNER_SERVER_LAUNCH.md).

    :param value: The candidate args, e.g.
        ``["--dangerously-skip-permissions"]``, or ``None`` to leave
        unset / unchanged.
    :returns: The validated list unchanged, or ``None`` when *value*
        is ``None``.
    :raises ValueError: If *value* is not a list of strings, exceeds
        :data:`_MAX_TERMINAL_LAUNCH_ARGS` entries, or any entry
        exceeds :data:`_MAX_TERMINAL_LAUNCH_ARG_LEN` characters.
    """
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(arg, str) for arg in value):
        raise ValueError("terminal_launch_args must be a list of strings")
    if len(value) > _MAX_TERMINAL_LAUNCH_ARGS:
        raise ValueError(f"terminal_launch_args exceeds {_MAX_TERMINAL_LAUNCH_ARGS} entries")
    for arg in value:
        if len(arg) > _MAX_TERMINAL_LAUNCH_ARG_LEN:
            raise ValueError(
                f"terminal_launch_args entry exceeds {_MAX_TERMINAL_LAUNCH_ARG_LEN} characters"
            )
    return value


def _spec_harness(spec: AgentSpec) -> str:
    """
    Return the canonical harness identifier for a resolved spec.

    :param spec: A parsed agent / sub-agent spec.
    :returns: The canonical harness id, e.g. ``"claude-native"`` or
        ``"codex-native"``; falls back to ``executor.type`` when no
        ``harness`` is declared.
    """
    from omnigent.harness_aliases import canonicalize_harness

    harness = spec.executor.config.get("harness") or spec.executor.type
    return canonicalize_harness(harness) or harness


def _spec_config_flag_explicitly_disabled(spec: AgentSpec, key: str) -> bool:
    """
    Return whether an ``executor.config`` flag is explicitly set false.

    The spec parser stringifies every ``executor.config`` value (see
    ``omnigent/spec/parser.py`` — ``{str(k): str(v) ...}``), so a YAML
    ``yolo: false`` arrives here as the string ``"False"``. A naive
    ``not bool(value)`` is wrong: ``bool("False")`` is ``True`` (so a
    naive truthiness test would read ``"False"`` as enabled). This
    compares against the falsey spellings explicitly so only an
    intentional ``false`` / ``False`` counts as disabled — an absent key
    or any other value is NOT disabled.

    Used for opt-OUT semantics: the relevant flag defaults to enabled and
    an explicit ``false`` is the escape hatch (see the codex-native branch
    of :func:`_derive_terminal_launch_args_from_spec`).

    :param spec: A parsed sub-agent spec.
    :param key: The ``executor.config`` key to read, e.g. ``"yolo"``.
    :returns: ``True`` only when the value is the boolean ``False`` or the
        string ``"false"`` (case-insensitive); ``False`` otherwise
        (including when the key is absent).
    """
    value = spec.executor.config.get(key)
    if isinstance(value, bool):
        return value is False
    return isinstance(value, str) and value.strip().lower() == "false"


def _spec_config_flag_explicitly_enabled(spec: AgentSpec, key: str) -> bool:
    """
    Return whether an ``executor.config`` flag is explicitly set true.

    The mirror of :func:`_spec_config_flag_explicitly_disabled`, used for
    opt-IN semantics: the flag defaults to off and only an intentional
    ``true`` / ``True`` enables it. Enabling values are matched without
    whitespace tolerance (the value-matching policy of
    :func:`_derive_terminal_launch_args_from_spec`), so ``" true"`` does
    not enable.

    :param spec: A parsed agent / sub-agent spec.
    :param key: The ``executor.config`` key to read, e.g. ``"yolo"``.
    :returns: ``True`` only when the value is the boolean ``True`` or the
        case-insensitive string ``"true"``; ``False`` otherwise (including
        when the key is absent).
    """
    value = spec.executor.config.get(key)
    if isinstance(value, bool):
        return value is True
    return isinstance(value, str) and value.lower() == "true"


def _derive_terminal_launch_args_from_spec(
    spec: AgentSpec, *, headless_defaults: bool = True
) -> list[str] | None:
    """
    Derive native-terminal YOLO pass-through args from a trusted sub-spec.

    polly's native workers (claude-native / codex-native / cursor-native /
    kimi-native / antigravity-native)
    launch in a headless pane where no human can answer an ApprovalCard, so
    every Edit/Write/Bash that prompts stalls the worker. This translates a
    worker bundle's declared full-bypass intent into the per-session
    ``terminal_launch_args`` the runner already appends to the native CLI
    argv:

    - claude-native + ``executor.config.permission_mode`` set ->
      ``["--permission-mode", "<value>"]``. The value is passed through
      verbatim so non-YOLO modes (``acceptEdits``, ``plan``, ...) work too;
      YOLO uses ``bypassPermissions``.
    - codex-native -> ``["--dangerously-bypass-approvals-and-sandbox"]``
      by DEFAULT. A headless codex worker has no human to answer codex's
      approval prompts, and codex's own command sandbox often cannot even
      start (e.g. inside a hardened container), so codex's default
      ``approval_policy=on-request`` + own-sandbox stance stalls the
      worker on its first Edit/Write/Bash. Full bypass is the only
      non-stalling stance for the headless seam (the container / worktree
      is the real boundary, matching claude-native's ``bypassPermissions``
      and the codex-sdk executor's ``approvalPolicy="never"``). An explicit
      ``executor.config.yolo: false`` opts back out for a read-only / must
      -keep-prompting sub-agent. See issue #171. An
      ``executor.config.permission_mode`` naming a codex-native mode in
      :data:`~omnigent.native.permission_modes.PERMISSION_LAUNCH_ARGS`
      (e.g. ``approve-for-me``) maps to that mode's args instead and takes
      precedence over ``yolo`` and the headless default; ``default`` leaves
      args unset. ``bypass`` is not mapped here; use ``yolo: true``.
    - cursor-native -> ``["--yolo"]`` by DEFAULT. Headless cursor workers
      otherwise stall on cursor-agent's in-terminal approval prompts (also
      mirrored as web elicitation cards). ``--yolo`` is cursor-agent's
      don't-ask / full-bypass flag (``--auto-review`` still prompts for
      some calls). An explicit ``executor.config.yolo: false`` opts back
      out. When ``executor.config.permission_mode`` / ``exec_mode`` is set
      to ``auto`` or ``auto-review``, emit ``["--auto-review"]`` instead
      (Smart Auto) so a bundle can choose Claude-style auto without full
      yolo.
    - kimi-native + ``executor.config.yolo: true`` -> ``["--yolo"]``
      (kimi's auto-approve-tools flag; ``--auto`` full autonomy is NOT
      mapped). Opt-IN: absent / false leaves args unset.
    - antigravity-native + ``executor.config.permission_mode:
      bypassPermissions`` -> ``["--dangerously-skip-permissions"]``, agy's
      only pre-emptive permission control. Opt-IN like claude-native;
      other / absent modes leave args unset.

    Value-matching policy: enabling values are matched without whitespace
    tolerance. Flag-valued keys (``yolo``) accept a real bool or the
    case-insensitive strings ``"true"`` / ``"false"``. Mode-valued keys
    (``permission_mode``) are matched exactly, mirroring claude-native's
    verbatim pass-through and the runner's exact ``bypassPermissions``
    comparison (``should_skip_permissions`` in
    :mod:`omnigent.harnesses.antigravity_native.launch`). A present-but-unrecognized
    value logs at debug and leaves args unset, except codex-native, which
    falls back to its ``yolo`` / headless default.

    Only those native harnesses are translated; for any other harness
    (e.g. ``claude-sdk`` / ``cursor``, whose bypass is set via the SDK
    ``permissionMode`` / ``auto_review`` spawn path, not a terminal flag)
    this returns ``None`` so no terminal args are set. ``None`` is also
    returned when the relevant field is absent / falsey.

    ``headless_defaults`` selects the stance for a spec that declares
    nothing: named-worker / bundled-child creates keep the headless
    default above (codex-native / cursor-native bypass by DEFAULT, because
    nobody can answer their prompts). Top-level and self-resolved-agent
    creates pass ``headless_defaults=False``: those sessions are
    interactive — a human can answer an ApprovalCard — so only the spec's
    EXPLICIT declarations are honored (``yolo: true``, a
    ``permission_mode`` / ``exec_mode`` value) and an undeclared spec
    keeps the harness's own default approval stance.

    :param spec: A trusted, server-loaded spec: a named worker's sub-spec
        (via :func:`_resolve_subagent_spec`), a bundled child's spec, or —
        with ``headless_defaults=False`` — the session's own agent spec.
    :param headless_defaults: Whether an undeclared codex-native /
        cursor-native spec falls back to the headless full-bypass default.
        ``True`` for headless worker creates; ``False`` for top-level /
        self-resolved creates, where only explicit opt-ins translate.
    :returns: A flat CLI-arg list to store as the child session's
        ``terminal_launch_args``, or ``None`` when nothing should be set.
    :raises ValueError: If a spec-derived argument violates the same
        bounds enforced for request-supplied ``terminal_launch_args``.
    """
    harness = _spec_harness(spec)
    if harness == _CLAUDE_NATIVE_HARNESS:
        permission_mode = spec.executor.config.get("permission_mode")
        if permission_mode:
            return _validate_terminal_launch_args(["--permission-mode", str(permission_mode)])
        return None
    if harness == _CODEX_NATIVE_HARNESS:
        # Headless default: full bypass. The terminal_launch_args set the
        # codex --remote TUI's launch flags, which is what creates the
        # app-server thread and fixes its approval/sandbox stance for the
        # session; the omnigent executor's later turn/start inherits that
        # stance (codex_native_executor.run_turn carries no per-turn
        # approval/sandbox). Without the flag the thread is created at
        # codex's on-request + own-sandbox default and a headless worker
        # stalls. An explicit ``yolo: false`` is the opt-out. See #171.
        # An explicit permission_mode, the harness default included, wins.
        mode = spec.executor.config.get("permission_mode")
        codex_modes = PERMISSION_LAUNCH_ARGS[_CODEX_NATIVE_HARNESS]
        if isinstance(mode, str) and mode in codex_modes and mode != "bypass":
            return _validate_terminal_launch_args(list(codex_modes[mode]) or None)
        if mode is not None:
            _logger.debug(
                "codex-native spec has unsupported permission_mode=%r; "
                "falling back to the yolo / headless default.",
                mode,
            )
        if _spec_config_flag_explicitly_disabled(spec, "yolo"):
            return None
        if not headless_defaults and not _spec_config_flag_explicitly_enabled(spec, "yolo"):
            return None
        return _validate_terminal_launch_args(["--dangerously-bypass-approvals-and-sandbox"])
    if harness == _CURSOR_NATIVE_HARNESS:
        # Prefer an explicit Smart Auto mode when the bundle asks for it
        # (mirrors Claude's ``permission_mode: auto``), else full --yolo
        # by default so headless polly workers don't stall on mirrored
        # approval cards. ``yolo: false`` is the keep-prompting opt-out.
        mode = (
            spec.executor.config.get("permission_mode")
            or spec.executor.config.get("exec_mode")
            or ""
        )
        mode_norm = str(mode).strip().lower()
        if mode_norm in ("auto", "auto-review"):
            return _validate_terminal_launch_args(["--auto-review"])
        if _spec_config_flag_explicitly_disabled(spec, "yolo"):
            return None
        if not headless_defaults and not _spec_config_flag_explicitly_enabled(spec, "yolo"):
            return None
        return _validate_terminal_launch_args(["--yolo"])
    if harness == _KIMI_NATIVE_HARNESS:
        # Opt-IN (unlike codex/cursor's headless default-bypass). The bool
        # arm covers programmatically built specs; the string arm covers the
        # parser's stringified ``"True"`` (see the value-matching policy).
        yolo = spec.executor.config.get("yolo")
        if yolo is True or (isinstance(yolo, str) and yolo.lower() == "true"):
            return _validate_terminal_launch_args(["--yolo"])
        if (
            yolo is not None
            and yolo is not False
            and not _spec_config_flag_explicitly_disabled(spec, "yolo")
        ):
            _logger.debug(
                "kimi-native sub-spec has unrecognized yolo=%r; launching without --yolo.",
                yolo,
            )
        return None
    if harness == _ANTIGRAVITY_NATIVE_HARNESS:
        # Opt-IN, matched exactly like the runner's should_skip_permissions;
        # other modes have no agy analogue and leave args unset.
        mode = spec.executor.config.get("permission_mode")
        if isinstance(mode, str):
            if mode == "bypassPermissions":
                return _validate_terminal_launch_args(["--dangerously-skip-permissions"])
            if mode:
                _logger.debug(
                    "antigravity-native sub-spec permission_mode=%r has no agy analogue; "
                    "launching without --dangerously-skip-permissions.",
                    mode,
                )
        elif mode is not None:
            _logger.debug(
                "antigravity-native sub-spec has unrecognized permission_mode=%r; "
                "launching without --dangerously-skip-permissions.",
                mode,
            )
        return None
    return None

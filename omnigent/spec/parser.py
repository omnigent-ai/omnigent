"""Parse an agent image directory into an AgentSpec."""

from __future__ import annotations

import ast
import logging
import os
import re
import sys
from collections.abc import Collection, Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Literal, TypedDict, cast
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner.datamodel import (
    DEFAULT_BASIC_USERNAME,
    CredentialProxyEntry,
    CredentialProxySpec,
    CredentialSourceSpec,
    DatabricksProfileBinding,
    DatabricksProxySpec,
    EgressRuleEntry,
    GrpcEgressRuleSpec,
    MtlsCredentialEntry,
    OSEnvSandboxSpec,
    OSEnvSpec,
    TerminalEnvSpec,
    parse_write_paths,
)
from omnigent.inner.git_ssh_policy import parse_git_ssh_bindings as _parse_git_ssh
from omnigent.inner.sandbox import containment_prefix, has_unresolved_symlink
from omnigent.inner.tcp_egress_policy import parse_allowed_cidrs
from omnigent.policy_label_guard import reject_policy_label_writes
from omnigent.spec.types import (
    DEFAULT_ASK_TIMEOUT,
    MEMORY_TOOL_NAMES,
    AgentSpec,
    ApiKeyAuth,
    BuiltinToolConfig,
    CompactionConfig,
    DatabricksAuth,
    ExecutorSpec,
    FunctionPolicySpec,
    FunctionRef,
    GuardrailsSpec,
    InteractionConfig,
    LabelDef,
    LLMConfig,
    LocalToolInfo,
    MCPServerConfig,
    ModalityConfig,
    Phase,
    PhaseSelector,
    PolicySpec,
    ProviderAuth,
    RetryPolicy,
    SandboxConfig,
    SharePolicy,
    SkillSpec,
    ToolGroupsConfig,
    ToolsConfig,
    mcp_oauth_url_problem,
)
from omnigent.spec.validator import _SKILL_NAME_MAX_LEN, _SKILL_NAME_PATTERN
from omnigent.util import yaml_load
from omnigent.util.env_credentials import _ENV_REF_RE, env_names_with_omnigent_prefix

_log = logging.getLogger(__name__)

# Context files scanned in priority order when ``instructions:`` is absent.
# First file found wins (no merge).
_CONTEXT_FILE_PRIORITY: tuple[str, ...] = ("AGENTS.md", "CLAUDE.md", ".cursorrules")

# Pattern for SKILL.md YAML frontmatter delimited by ---
_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n(.*)", re.DOTALL)


class _ConfigYamlLoader(yaml.SafeLoader):
    """
    SafeLoader variant that does NOT treat ``on``/``off``/
    ``yes``/``no`` as booleans.

    Default PyYAML resolves these per the YAML 1.1 spec — a
    trap for our spec because the policy system uses
    ``on:`` as the selector field (see POLICIES.md §3.3
    implementation notes). Without this override, an author
    writing ``on: [request]`` would get a dict keyed by ``True``
    instead of ``"on"``. We scope the override to a dedicated
    loader class so the rest of the YAML 1.1 type inference
    stays intact.

    YAML 1.2 drops these bool aliases entirely; this override
    makes our loader YAML-1.2-aligned for the narrow set of
    aliases that matter here.
    """


# Replace the YAML 1.1 bool resolver pattern with a YAML 1.2
# pattern that accepts only ``true`` / ``false`` (and their
# title/upper-case variants). Strip the old bool resolvers
# first, then add back the narrowed one.
_BOOL_TAG = "tag:yaml.org,2002:bool"
_YAML_1_2_BOOL_RE = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")

# ``executor.config`` keys whose YAML types must survive instead of being string-coerced.
_STRUCTURED_EXECUTOR_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "acp_agent",
        "broker_gateway",
        "context_files",
        "disable_native_tools",
        "system_prompt_mode",
        "web_search",
    }
)

# Copy the resolver dict onto the subclass before mutating — it's inherited
# from SafeLoader by reference, so in-place edits below would strip
# SafeLoader's bool resolver process-wide.
_ConfigYamlLoader.yaml_implicit_resolvers = {
    key: value[:] for key, value in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
for _ch in list(_ConfigYamlLoader.yaml_implicit_resolvers.keys()):
    _ConfigYamlLoader.yaml_implicit_resolvers[_ch] = [
        (tag, regexp)
        for tag, regexp in _ConfigYamlLoader.yaml_implicit_resolvers[_ch]
        if tag != _BOOL_TAG
    ]
# Re-register a narrowed bool resolver keyed on ``t`` / ``T`` /
# ``f`` / ``F`` only (the YAML 1.1 aliases keyed on o/O/y/Y/n/N
# are now gone, so those characters parse as plain strings).
# mypy flags BaseResolver.add_implicit_resolver as untyped
# (PyYAML lacks type stubs on this classmethod); the call
# is the only way to register an implicit resolver, so the
# ignore is narrowly scoped to this YAML-1.2 compatibility
# override.
_ConfigYamlLoader.add_implicit_resolver(  # type: ignore[no-untyped-call]
    _BOOL_TAG,
    _YAML_1_2_BOOL_RE,
    list("tTfF"),
)


def _parse_int_field(raw: object, field_name: str) -> int:
    """
    Coerce an integer config field while rejecting YAML booleans.

    Python treats ``bool`` as a subclass of ``int``. Without this guard,
    values like ``false`` silently become ``0`` for fields such as
    ``executor.max_iterations``.
    """
    if isinstance(raw, bool):
        raise OmnigentError(
            f"{field_name} must be an integer, got boolean {raw!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    try:
        return int(cast(str | bytes | bytearray | int | float, raw))
    except (TypeError, ValueError) as exc:
        raise OmnigentError(
            f"{field_name} must be an integer, got {raw!r}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc


def _parse_float_field(raw: object, field_name: str) -> float:
    """
    Coerce a numeric config field while rejecting YAML booleans.

    ``float(True)`` becomes ``1.0`` in Python, which is not a useful
    interpretation for timing and threshold fields.
    """
    if isinstance(raw, bool):
        raise OmnigentError(
            f"{field_name} must be a number, got boolean {raw!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    try:
        return float(cast(str | bytes | bytearray | int | float, raw))
    except (TypeError, ValueError) as exc:
        raise OmnigentError(
            f"{field_name} must be a number, got {raw!r}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc


class AgentImageConfigMissingError(OmnigentError, FileNotFoundError):
    """An agent image directory that carries no ``config.yaml``.

    Every other structural problem in :func:`parse` raises a coded
    :class:`~omnigent.errors.OmnigentError`; a missing ``config.yaml`` used to
    raise a bare :class:`FileNotFoundError`, which reached the server's
    catch-all and was booked as an unhandled internal error. It is really a
    404: the referenced image has no spec to read, which is what an agent cache
    entry whose directory outlived its contents looks like.

    Subclasses :class:`FileNotFoundError` as well, so callers that already
    catch that — the documented contract of :func:`parse` — keep working.
    """

    def __init__(self, root: Path) -> None:
        """
        :param root: Agent image directory that has no ``config.yaml``.
        """
        super().__init__(f"config.yaml not found in {root}", code=ErrorCode.NOT_FOUND)


def parse(root: Path, *, expand_env: bool = True) -> AgentSpec:
    """
    Parse an agent image directory into an :class:`AgentSpec`.

    :param root: Path to the agent image directory. Must contain
        ``config.yaml``.
    :param expand_env: Whether to expand ``${VAR}`` references in
        connection blocks and MCP headers. ``True`` (default) for
        deploy/runtime — raises on unresolved vars. ``False`` for
        scaffolding/validation where env vars may not yet be set.
    :returns: A fully populated :class:`AgentSpec` (not yet
        validated).
    :raises OmnigentError: If ``config.yaml`` is not valid YAML,
        has structural issues, or (when *expand_env* is ``True``)
        contains unresolved env vars.
    :raises AgentImageConfigMissingError: If ``config.yaml`` is missing. Also
        a :class:`FileNotFoundError`, so existing handlers still catch it.
    """
    config_path = root / "config.yaml"
    if not config_path.exists():
        raise AgentImageConfigMissingError(root)

    raw = yaml_load.load(config_path.read_text(encoding="utf-8"), _ConfigYamlLoader)
    if not isinstance(raw, dict):
        raise OmnigentError(
            f"config.yaml must be a YAML mapping, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )

    spec_version = raw.get("spec_version")
    if spec_version is None:
        raise OmnigentError(
            "config.yaml missing required field: spec_version",
            code=ErrorCode.INVALID_INPUT,
        )

    raw_executor = raw.get("executor")
    raw_llm = raw.get("llm")
    raw_tools = raw.get("tools")
    llm = _parse_llm(raw_llm, expand_env=expand_env)
    interaction = _parse_interaction(raw.get("interaction"))
    tools_config = _parse_tools_config(raw_tools, expand_env=expand_env)
    executor = _parse_executor(raw_executor, expand_env=expand_env)
    # ── Consolidate llm: → executor ────────────────────────────────
    # ``executor.model`` and ``executor.connection`` are the primary
    # source of truth. When the deprecated ``llm:`` block provides
    # values that the ``executor:`` block doesn't, lift them into
    # executor so all downstream code reads from one place.
    # ``spec.llm`` is still populated (for internal consumers that
    # need extra/retry/request_timeout) but model and connection
    # are authoritative on executor.
    if llm is not None:
        if executor.model is None:
            executor.model = llm.model
        if executor.connection is None and llm.connection is not None:
            executor.connection = llm.connection
        if executor.reasoning_effort is None:
            llm_effort = llm.extra.get("reasoning_effort")
            if llm_effort is not None:
                executor.reasoning_effort = str(llm_effort)
        elif "reasoning_effort" in llm.extra:
            llm.extra["reasoning_effort"] = executor.reasoning_effort
    # Ensure spec.llm is populated from executor fields when only the
    # executor: block declares model/connection (the common case for
    # user-authored YAML). Internal consumers (policy builder,
    # web_fetch sub-agent) still read spec.llm for extra, retry,
    # and request_timeout.
    if llm is None and executor.model is not None:
        llm = LLMConfig(model=executor.model, connection=executor.connection)
    elif llm is not None:
        # Keep llm.model and llm.connection in sync with executor
        # (executor is authoritative after the lift above).
        llm = LLMConfig(
            model=executor.model or llm.model,
            extra=llm.extra,
            connection=executor.connection,
            profile=llm.profile,
            request_timeout=llm.request_timeout,
            retry=llm.retry,
        )
    compaction = _parse_compaction(raw.get("compaction"))
    guardrails = _parse_guardrails(raw.get("guardrails"), expand_env=expand_env)
    os_env = _parse_os_env(raw.get("os_env"))
    from omnigent.sandbox.copy_on_write import validate_copy_on_write_harness

    validate_copy_on_write_harness(os_env, executor.harness_kind)
    model_egress = _parse_model_egress(raw.get("model_egress"))
    terminals = _parse_terminals(raw.get("terminals"))
    params = raw.get("params", {})
    # Top-level ``async:`` flag gates the LLM-callable async-dispatch
    # builtins (``sys_call_async``, ``sys_read_inbox``,
    # ``sys_cancel_async``). Defaults to True to match
    # ``omnigent/inner/datamodel.py::AgentDef.async_enabled`` — the
    # same YAML must produce the same tool surface under Omnigent mode and
    # the legacy inner stack. Agents that want to suppress the surface
    # declare ``async: false`` explicitly. ``bool()`` accepts YAML
    # truthy/falsy values (``true`` / ``True`` / ``yes`` /
    # ``false`` / ``no``) consistently.
    async_enabled = bool(raw.get("async", True))
    # Top-level ``timers:`` flag gates the LLM-callable timer
    # builtins (``sys_timer_set``, ``sys_timer_cancel``). On unless
    # the agent sets ``timers: false``, like ``AgentDef.timers``.
    timers = bool(raw.get("timers", True))
    # Top-level ``spawn:`` flag grants spawning OUTSIDE any declared
    # sub-agent list: ``sys_session_create`` (existing agents by id,
    # or custom bundles via config_path) plus send/close to drive the
    # children. Distinct from ``tools.agents``, which permits only
    # the specified sub-agent types. Defaults to False — session
    # reads stay always-on, but every write grant is explicit.
    spawn = bool(raw.get("spawn", False))
    # Top-level ``tool_groups:`` opts out of framework-owned tool groups
    # that otherwise register on every agent; each group defaults to on.
    tool_groups = parse_tool_groups(raw.get("tool_groups"), spawn=spawn)
    # Top-level ``agent_session_sharing:`` flag is the SOLE enabler of
    # the ``sys_session_share`` tool, independent of ``spawn`` /
    # ``tools.agents`` (and unrelated to server-API / CLI sharing).
    # ``none`` (default) leaves it unregistered; ``non-public`` allows
    # granting named users; ``public`` also allows ``__public__``
    # anonymous read.
    agent_session_sharing = _parse_share_policy(raw.get("agent_session_sharing"))

    # Honor ``prompt:`` as the legacy alias for ``instructions:`` (per
    # ``_OMNIGENT_SYSTEM_PROMPT_KEYS``); ``instructions:`` wins if both set.
    raw_instructions = raw.get("instructions")
    if raw_instructions is None:
        raw_instructions = raw.get("prompt")
    instructions = _resolve_instructions(root, raw_instructions)
    skills = _with_legacy_skill_names(_discover_skills(root / "skills"))
    skills_filter = _parse_skills_filter(raw.get("skills"))
    mcp_servers = _discover_mcp_servers(root / "tools" / "mcp", expand_env=expand_env)
    mcp_servers = mcp_servers + _parse_inline_mcp_servers(raw_tools, expand_env=expand_env)
    local_tools = _discover_local_tools(root / "tools")
    sub_agents = _discover_sub_agents(root / "agents", expand_env=expand_env)
    tool_groups = resolve_memory_tool_group(
        tool_groups,
        raw.get("tool_groups"),
        builtins=tools_config.builtins,
        own_tool_names=_own_tool_names(root, local_tools, mcp_servers),
        agent_name=raw.get("name"),
    )
    tool_groups = resolve_file_tool_group(
        tool_groups,
        raw.get("tool_groups"),
        builtins=tools_config.builtins,
    )

    return AgentSpec(
        spec_version=spec_version,
        name=raw.get("name"),
        description=raw.get("description"),
        llm=llm,
        interaction=interaction,
        tools=tools_config,
        executor=executor,
        compaction=compaction,
        guardrails=guardrails,
        params=params,
        instructions=instructions,
        skills=skills,
        skills_filter=skills_filter,
        mcp_servers=mcp_servers,
        local_tools=local_tools,
        sub_agents=sub_agents,
        async_enabled=async_enabled,
        os_env=os_env,
        model_egress=model_egress,
        terminals=terminals,
        timers=timers,
        spawn=spawn,
        tool_groups=tool_groups,
        agent_session_sharing=agent_session_sharing,
    )


def _parse_llm(
    raw: dict[str, object] | None,
    *,
    expand_env: bool = True,
) -> LLMConfig | None:
    """
    Parse the ``llm:`` block from config.yaml into an
    :class:`LLMConfig`.

    :param raw: The raw ``llm:`` mapping from config.yaml, or
        ``None`` if the block was absent. Example:
        ``{"model": "openai/gpt-4o", "temperature": 0.7}``.
    :param expand_env: Whether to expand ``${VAR}`` references in
        the connection block. ``False`` keeps literals as-is.
    :returns: A populated :class:`LLMConfig`, or ``None`` when
        the ``llm:`` block is absent.
    :raises OmnigentError: If the ``llm:`` block is present but
        missing the required ``model`` field.
    """
    if raw is None:
        return None
    model = raw.get("model")
    if model is None:
        raise OmnigentError(
            "llm block present but missing required field: model",
            code=ErrorCode.INVALID_INPUT,
        )
    # ``connection``, ``profile``, ``request_timeout``, and ``retry``
    # are separated into their own typed fields; everything else is
    # passed through to the LLM SDK as extra kwargs.
    connection_raw = raw.get("connection")
    connection: dict[str, str] | None = None
    if isinstance(connection_raw, dict):
        raw_dict = {str(k): str(v) for k, v in connection_raw.items()}
        # Expand ${VAR} references so api_key: ${OPENAI_API_KEY} works.
        # Skipped when expand_env is False (scaffolding/validation).
        connection = expand_env_vars(raw_dict) if expand_env else raw_dict
    profile_raw = raw.get("profile")
    profile = str(profile_raw) if profile_raw is not None else None
    request_timeout = (
        _parse_int_field(raw["request_timeout"], "llm.request_timeout")
        if "request_timeout" in raw
        else 300
    )
    retry = _parse_retry(raw.get("retry"))
    fallback_models_raw = raw.get("fallback_models")
    if fallback_models_raw is None:
        fallback_models = []
    elif isinstance(fallback_models_raw, list):
        fallback_models = [str(m) for m in fallback_models_raw]
    else:
        # A non-list value (e.g. a bare string) is almost certainly a
        # config typo — a bare string would iterate per-character, so
        # reject it loudly rather than silently dropping the fallbacks.
        _log.warning(
            "llm.fallback_models must be a list, got %s; ignoring it",
            type(fallback_models_raw).__name__,
        )
        fallback_models = []
    reserved = {
        "model",
        "connection",
        "profile",
        "request_timeout",
        "retry",
        "fallback_models",
    }
    extra = {k: v for k, v in raw.items() if k not in reserved}
    return LLMConfig(
        model=str(model),
        extra=extra,
        connection=connection,
        profile=profile,
        request_timeout=request_timeout,
        retry=retry,
        fallback_models=fallback_models,
    )


def _parse_interaction(
    raw: dict[str, object] | None,
) -> InteractionConfig:
    """
    Parse the ``interaction:`` block from config.yaml into an
    :class:`InteractionConfig`.

    :param raw: The raw ``interaction:`` mapping from config.yaml,
        or ``None`` if the block was absent. Example:
        ``{"conversational": false, "modalities": {"input":
        ["text", "image"]}}``.
    :returns: A populated :class:`InteractionConfig`. Returns
        defaults when *raw* is ``None``.
    """
    if raw is None:
        return InteractionConfig()
    modalities_raw = raw.get("modalities")
    if not isinstance(modalities_raw, dict):
        modalities = ModalityConfig()
    else:
        modalities = ModalityConfig(
            input=modalities_raw.get("input", ["text"]),
            output=modalities_raw.get("output", ["text"]),
        )
    conversational = raw.get("conversational", True)
    return InteractionConfig(
        conversational=bool(conversational),
        modalities=modalities,
    )


def _parse_tools_config(
    raw: dict[str, object] | None,
    *,
    expand_env: bool = True,
) -> ToolsConfig:
    """
    Parse the ``tools:`` block from config.yaml into a
    :class:`ToolsConfig`.

    :param raw: The raw ``tools:`` mapping from config.yaml, or
        ``None`` if the block was absent. Example:
        ``{"agents": ["summarizer", "code-reviewer"],
        "timeout": 60}``.
    :returns: A populated :class:`ToolsConfig`. Returns defaults
        when *raw* is ``None``.
    """
    if raw is None:
        return ToolsConfig()
    timeout = _parse_int_field(raw["timeout"], "tools.timeout") if "timeout" in raw else 60
    retry = _parse_retry(raw.get("retry"))
    builtins = _parse_builtin_tools(raw.get("builtins", []), expand_env=expand_env)
    sandbox = _parse_sandbox_config(raw.get("sandbox"))
    raw_agents = raw.get("agents", [])
    if not isinstance(raw_agents, list):
        raise OmnigentError(
            f"tools.agents must be a list, got {type(raw_agents).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    return ToolsConfig(
        agents=[str(agent) for agent in raw_agents],
        builtins=builtins,
        timeout=timeout,
        retry=retry,
        sandbox=sandbox,
    )


_TOOL_GROUP_NAMES: frozenset[str] = frozenset(ToolGroupsConfig.__dataclass_fields__)
# Groups a release removed (``gadgets`` was renamed to ``spaces``); leftover keys
# are ignored with a warning so old specs keep loading and never enable anything.
_RETIRED_TOOL_GROUPS = frozenset({"gadgets"})


def parse_tool_groups(raw: object, *, spawn: bool) -> ToolGroupsConfig:
    """
    Parse the top-level ``tool_groups:`` block into a
    :class:`ToolGroupsConfig`.

    Strict on purpose: the block mostly exists to *remove* tools, so a
    typo'd group name or a non-boolean value fails the load rather than
    silently leaving every group registered (or ``files`` off). Shared by
    the native parser and the omnigent-dialect adapter so both loaders
    reject the same input.

    :param raw: The raw ``tool_groups:`` value, or ``None`` if absent.
        Example: ``{"browser": False, "files": True}``.
    :param spawn: The spec's top-level ``spawn:`` flag, needed to reject
        disabling agent discovery while ``sys_session_create`` is granted.
    :returns: A populated :class:`ToolGroupsConfig`; every group but
        ``files`` on when *raw* is ``None``.
    :raises OmnigentError: If *raw* is not a mapping, names an unknown
        group, maps a group to a non-boolean, or disables
        ``agent_discovery`` while a tool that needs it stays enabled.

    A retired group key (see :data:`_RETIRED_TOOL_GROUPS`) is accepted and
    ignored with a warning, without changing the group it was renamed to.
    """
    if raw is None:
        return ToolGroupsConfig()
    if not isinstance(raw, dict):
        raise OmnigentError(
            f"tool_groups must be a YAML mapping, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    unknown = sorted(
        str(key)
        for key in raw
        if str(key) not in _TOOL_GROUP_NAMES and str(key) not in _RETIRED_TOOL_GROUPS
    )
    if unknown:
        raise OmnigentError(
            f"tool_groups: unknown group(s) {unknown}; "
            f"expected one of {sorted(_TOOL_GROUP_NAMES)}",
            code=ErrorCode.INVALID_INPUT,
        )
    enabled: dict[str, bool] = {}
    for name, value in raw.items():
        if str(name) in _RETIRED_TOOL_GROUPS:
            _log.warning("tool_groups.%s has been retired; ignoring it", name)
            continue
        if not isinstance(value, bool):
            raise OmnigentError(
                f"tool_groups.{name} must be a boolean, got {type(value).__name__}",
                code=ErrorCode.INVALID_INPUT,
            )
        enabled[str(name)] = value
    groups = ToolGroupsConfig(**enabled)
    _reject_orphaned_agent_id_tools(groups, spawn=spawn)
    return groups


_LEGACY_HINDSIGHT_TOOLS = frozenset({"hindsight_retain", "hindsight_recall", "hindsight_reflect"})


def resolve_memory_tool_group(
    tool_groups: ToolGroupsConfig,
    raw_tool_groups: object,
    *,
    builtins: Iterable[BuiltinToolConfig],
    own_tool_names: Iterable[str],
    agent_name: str | None,
) -> ToolGroupsConfig:
    """
    Turn the memory group off for an agent that brings its own memory tools.

    Either case keeps one memory surface in front of the model:

    - The deprecated ``hindsight_*`` builtins: the agent keeps them, with a
      deprecation warning.
    - A local tool or MCP server named like a memory tool: the agent's tool keeps
      the name. The runner routes those names to the memory server only for an
      agent with memory on, so the tool works as it would without memory.

    Setting ``tool_groups.memory: true`` in either case is ambiguous and is rejected.

    :param tool_groups: The parsed groups.
    :param raw_tool_groups: The raw ``tool_groups:`` value, to tell an explicit
        ``memory: true`` from the default.
    :param builtins: The spec's ``tools.builtins`` entries.
    :param own_tool_names: Names of the spec's local tools and MCP servers.
    :param agent_name: The spec's name, for the warning.
    :returns: *tool_groups*, with ``memory`` off in either case.
    :raises OmnigentError: If ``memory: true`` is set in either case.
    """
    explicit_on = isinstance(raw_tool_groups, dict) and raw_tool_groups.get("memory") is True
    hindsight = sorted({b.name for b in builtins} & _LEGACY_HINDSIGHT_TOOLS)
    clashes = sorted(set(own_tool_names) & MEMORY_TOOL_NAMES)
    if hindsight and explicit_on:
        raise OmnigentError(
            f"tool_groups.memory: true conflicts with the deprecated {', '.join(hindsight)} "
            "builtins: they would give the model two memory systems. Remove the hindsight_* "
            "builtins and configure the Hindsight backend on the server "
            "(`omnigent server --memory-backend hindsight`), or set tool_groups.memory: false.",
            code=ErrorCode.INVALID_INPUT,
        )
    if clashes and explicit_on:
        raise OmnigentError(
            f"tool_groups.memory: true conflicts with this agent's own {', '.join(clashes)} "
            "tool or MCP server: rename it, or set tool_groups.memory: false.",
            code=ErrorCode.INVALID_INPUT,
        )
    if hindsight and tool_groups.memory:
        _log.warning(
            "Agent %r declares the deprecated hindsight_* builtins; tool_groups.memory is "
            "off for it. Use the memory_* tools with the Hindsight backend instead "
            "(`omnigent server --memory-backend hindsight`).",
            agent_name,
        )
    if hindsight or clashes:
        return replace(tool_groups, memory=False)
    return tool_groups


_REMOVED_FILE_TOOLS = frozenset({"upload_file", "list_files", "download_file"})


def resolve_file_tool_group(
    tool_groups: ToolGroupsConfig,
    raw_tool_groups: object,
    *,
    builtins: Iterable[BuiltinToolConfig],
) -> ToolGroupsConfig:
    """
    Keep the file tools off for an agent that still declares their removed names.

    ``upload_file``, ``list_files`` and ``download_file`` became the opt-in
    ``sys_files_upload``, ``sys_files_list`` and ``sys_files_download``. A policy
    written for an old name does not match the new one, so an agent that still
    lists an old name cannot turn the file tools on until those entries are
    removed.

    :param tool_groups: The parsed groups.
    :param raw_tool_groups: The raw ``tool_groups:`` value, to tell an explicit
        ``files: true`` from the default.
    :param builtins: The spec's ``tools.builtins`` entries.
    :returns: *tool_groups*, with ``files`` off when a removed name is declared.
    :raises OmnigentError: If ``files: true`` is set alongside a removed name.
    """
    removed = sorted({b.name for b in builtins} & _REMOVED_FILE_TOOLS)
    if not removed:
        return tool_groups
    if isinstance(raw_tool_groups, dict) and raw_tool_groups.get("files") is True:
        raise OmnigentError(
            f"tool_groups.files: true conflicts with the removed {', '.join(removed)} "
            "builtins: remove them from tools.builtins, and rename any policy selector "
            "that names them to the sys_ tool.",
            code=ErrorCode.INVALID_INPUT,
        )
    return replace(tool_groups, files=False)


def _reject_orphaned_agent_id_tools(groups: ToolGroupsConfig, *, spawn: bool) -> None:
    """
    Refuse disabling agent discovery while a tool that takes an agent id stays on.

    ``sys_session_create`` (granted by ``spawn: true``) and
    ``sys_scheduled_task_create`` tell the model to take ``agent_id`` from
    ``sys_agent_list`` / ``sys_agent_get``, so without them the model is
    pointed at tools the runner refuses.

    :param groups: The parsed tool groups.
    :param spawn: The spec's top-level ``spawn:`` flag.
    :raises OmnigentError: If ``agent_discovery`` is off while ``spawn`` or
        the ``scheduled_tasks`` group is on.
    """
    if groups.agent_discovery:
        return
    dependents = [
        label
        for label, on in (
            ("spawn: true", spawn),
            ("tool_groups.scheduled_tasks", groups.scheduled_tasks),
        )
        if on
    ]
    if dependents:
        raise OmnigentError(
            f"tool_groups.agent_discovery: false conflicts with {' and '.join(dependents)}: "
            "those tools send the model to sys_agent_list / sys_agent_get for an "
            "agent_id; keep agent_discovery on, or also set scheduled_tasks: false "
            "and drop spawn",
            code=ErrorCode.INVALID_INPUT,
        )


def _parse_sandbox_config(
    raw: object,
) -> SandboxConfig:
    """
    Parse the ``tools.sandbox`` block from config.yaml.

    Accepted settings: ``container_image`` (preferred),
    ``docker_image`` (deprecated alias), and
    ``container_runtime``. Whether sandboxing is enabled is a
    runtime decision, not an agent config decision::

        sandbox:
          container_image: python:3.12-slim
          container_runtime: podman  # optional, defaults to OMNIGENT_CONTAINER_RUNTIME or docker

    :param raw: The raw ``sandbox`` value from the ``tools``
        block. ``None`` means not specified (use defaults).
    :returns: A :class:`SandboxConfig`.
    """
    if raw is None or not isinstance(raw, dict):
        return SandboxConfig()
    raw_image = raw.get("container_image") or raw.get("docker_image")
    image = str(raw_image) if raw_image is not None else None
    raw_runtime = raw.get("container_runtime")
    runtime: Literal["docker", "podman"] | None
    if "container_runtime" not in raw:
        runtime = None
    elif raw_runtime == "docker":
        runtime = "docker"
    elif raw_runtime == "podman":
        runtime = "podman"
    else:
        raise ValueError(
            f"Unsupported container_runtime {raw_runtime!r}; "
            f"expected one of {sorted(SandboxConfig.ALLOWED_RUNTIMES)}."
        )
    raw_uv_project = raw.get("uv_project")
    if raw_uv_project is not None and (
        not isinstance(raw_uv_project, str) or not os.path.isabs(raw_uv_project)
    ):
        raise ValueError("tools.sandbox.uv_project must be an absolute path")
    return SandboxConfig(
        container_image=image, container_runtime=runtime, uv_project=raw_uv_project
    )


def _parse_builtin_tools(
    raw: object,
    *,
    expand_env: bool = True,
) -> list[BuiltinToolConfig]:
    """
    Parse the ``tools.builtins`` list into
    :class:`BuiltinToolConfig` objects.

    Each entry is either a plain string (tool name with no config)
    or a dict with a ``name`` key and tool-specific config fields::

        builtins:
          - web_search
          - name: web_search
            api_key: ${GOOGLE_SEARCH_API_KEY}
            engine_id: ${GOOGLE_SEARCH_ENGINE_ID}

    :param raw: The raw ``builtins`` list from config.yaml.
    :param expand_env: Whether to expand ``${VAR}`` references in
        tool-specific config fields. ``False`` keeps literals as-is.
    :returns: A list of :class:`BuiltinToolConfig` instances.
    :raises OmnigentError: If a dict entry is missing ``name``.
    """
    if not isinstance(raw, list):
        raise OmnigentError(
            f"tools.builtins must be a list, got {type(raw).__name__}.",
            code=ErrorCode.INVALID_INPUT,
        )
    result: list[BuiltinToolConfig] = []
    for entry in raw:
        if isinstance(entry, str):
            result.append(BuiltinToolConfig(name=entry))
        elif isinstance(entry, dict):
            name = entry.get("name")
            if not name:
                raise OmnigentError(
                    "Each dict entry in tools.builtins must have a 'name' field.",
                    code=ErrorCode.INVALID_INPUT,
                )
            # Everything except 'name' is tool-specific config.
            raw_config = {str(k): str(v) for k, v in entry.items() if k != "name"}
            config = expand_env_vars(raw_config) if expand_env else raw_config
            result.append(
                BuiltinToolConfig(
                    name=str(name),
                    config=config,
                )
            )
        else:
            raise OmnigentError(
                f"tools.builtins entries must be strings or dicts, got {type(entry).__name__}.",
                code=ErrorCode.INVALID_INPUT,
            )
    return result


def _parse_retry(
    raw: object,
) -> RetryPolicy:
    """
    Parse a ``retry:`` block into a :class:`RetryPolicy`.

    Returns defaults when *raw* is ``None`` or empty.

    :param raw: The raw ``retry:`` mapping, or ``None`` if absent.
        Example: ``{"max_attempts": 5, "status_codes": [429, 502]}``.
    :returns: A populated :class:`RetryPolicy`.
    """
    if not raw:
        return RetryPolicy()
    if not isinstance(raw, dict):
        raise OmnigentError(
            f"retry must be a mapping, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    defaults = RetryPolicy()
    retryable_status_codes = raw.get(
        "retryable_status_codes",
        defaults.retryable_status_codes,
    )
    if not isinstance(retryable_status_codes, list | tuple):
        raise OmnigentError(
            "retry.retryable_status_codes must be a list or tuple, "
            f"got {type(retryable_status_codes).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    return RetryPolicy(
        max_retries=_parse_int_field(
            raw.get("max_retries", defaults.max_retries),
            "retry.max_retries",
        ),
        backoff_base_s=_parse_float_field(
            raw.get("backoff_base_s", defaults.backoff_base_s),
            "retry.backoff_base_s",
        ),
        backoff_max_s=_parse_float_field(
            raw.get("backoff_max_s", defaults.backoff_max_s),
            "retry.backoff_max_s",
        ),
        jitter=bool(raw.get("jitter", defaults.jitter)),
        timeout_per_request_s=(
            _parse_float_field(raw["timeout_per_request_s"], "retry.timeout_per_request_s")
            if raw.get("timeout_per_request_s") is not None
            else defaults.timeout_per_request_s
        ),
        retryable_status_codes=tuple(
            _parse_int_field(c, "retry.retryable_status_codes") for c in retryable_status_codes
        ),
    )


def _parse_executor(
    raw: dict[str, object] | None,
    *,
    expand_env: bool = True,
) -> ExecutorSpec:
    """
    Parse the ``executor:`` block into an :class:`ExecutorSpec`.

    Returns defaults (``type="omnigent"``) when *raw* is ``None``.

    Lifts a top-level ``executor.profile`` into the concrete
    :attr:`ExecutorSpec.profile` field for ALL executor types. For
    ``type == "omnigent"`` ALSO mirrors that value into
    ``config["profile"]`` (back-compat — the omnigent executor
    reads ``config["profile"]`` today; will be migrated when the
    omnigent-compat sunset lands).

    :param raw: The raw ``executor:`` mapping, or ``None`` if
        absent. Example: ``{"type": "omnigent"}``.
    :returns: A populated :class:`ExecutorSpec`.
    """
    if raw is None:
        return ExecutorSpec()
    etype = str(raw.get("type", "omnigent"))
    # ``config`` is a free-form dict[str, Any] owned by each executor
    # type. Scalar values are coerced to strings so YAML booleans /
    # numbers round-trip as their string form (the omnigent
    # harness/profile fields are both strings in the source YAML).
    raw_config = raw.get("config")
    config: dict[str, object] = {}
    if isinstance(raw_config, dict):
        config = {
            str(k): (v if k in _STRUCTURED_EXECUTOR_CONFIG_KEYS else str(v))
            for k, v in raw_config.items()
        }
    # Top-level ``executor.profile`` populates the concrete
    # ``ExecutorSpec.profile`` field for every executor type. For
    # ``omnigent`` we ALSO mirror it into ``config["profile"]``
    # so the existing omnigent executor (which still reads from
    # ``config["profile"]``) keeps working until it is migrated.
    profile_raw = raw.get("profile")
    profile: str | None = None
    if profile_raw is not None:
        profile = str(profile_raw)
    if etype == "omnigent" and profile is not None and "profile" not in config:
        config["profile"] = profile
    raw_cw = raw.get("context_window")
    context_window: int | None = (
        _parse_int_field(raw_cw, "executor.context_window") if raw_cw is not None else None
    )
    raw_model = raw.get("model")
    model: str | None = str(raw_model) if raw_model is not None else None
    raw_effort = raw.get("reasoning_effort")
    reasoning_effort: str | None = str(raw_effort) if raw_effort is not None else None
    raw_variant = raw.get("variant")
    variant: str | None = str(raw_variant) if raw_variant is not None else None
    # Parse ``executor.connection:`` — same shape as ``llm.connection:``
    # (a flat dict of string key-value pairs with optional ${VAR}
    # expansion). Lifted from the ``executor:`` block so connection
    # config lives alongside the harness and model it belongs to.
    connection_raw = raw.get("connection")
    connection: dict[str, str] | None = None
    if isinstance(connection_raw, dict):
        raw_dict = {str(k): str(v) for k, v in connection_raw.items()}
        connection = expand_env_vars(raw_dict) if expand_env else raw_dict
    auth = _parse_executor_auth(raw, expand_env=expand_env)
    return ExecutorSpec(
        type=etype,
        timeout=_parse_int_field(raw.get("timeout", 3600), "executor.timeout"),
        max_iterations=_parse_int_field(
            raw.get("max_iterations", 1000),
            "executor.max_iterations",
        ),
        profile=profile,
        config=config,
        model=model,
        variant=variant,
        reasoning_effort=reasoning_effort,
        connection=connection,
        context_window=context_window,
        auth=auth,
    )


def _api_key_source_env_names(raw_key: str) -> tuple[str, ...]:
    """Retain credential references before expanding a legacy API key."""
    return tuple(
        sorted(
            {
                name
                for match in _ENV_REF_RE.finditer(raw_key)
                for name in env_names_with_omnigent_prefix(match.group(1) or match.group(2))
            }
        )
    )


def _parse_executor_auth(
    raw: dict[str, object],
    *,
    expand_env: bool = True,
) -> ApiKeyAuth | DatabricksAuth | ProviderAuth | None:
    """
    Parse the ``executor.auth:`` block into a typed auth dataclass.

    Returns ``None`` when the ``auth:`` key is absent from the executor
    block (the harness will fall back to env-var / profile defaults).

    Supported types:

    - ``type: api_key`` — requires ``api_key``.  Env-var references
      (e.g. ``$OPENAI_API_KEY``) are expanded when *expand_env* is
      ``True``.
    - ``type: databricks`` — requires ``profile``.
    - ``type: provider`` — requires ``name`` (a provider declared in
      the ``providers:`` block of ``~/.omnigent/config.yaml``).

    :param raw: The raw ``executor:`` mapping already read from YAML.
        Example: ``{"harness": "openai-agents", "auth": {"type": "api_key",
        "api_key": "$OPENAI_API_KEY"}}``.
    :param expand_env: Whether to expand ``${VAR}`` / ``$VAR`` references
        in the ``api_key`` value. ``True`` for runtime; ``False`` for
        scaffolding / validation where env vars may not be set yet.
    :returns: A populated :class:`ApiKeyAuth`, :class:`DatabricksAuth`,
        or :class:`ProviderAuth`, or ``None`` when ``auth:`` is absent.
    :raises OmnigentError: If the ``auth:`` block is present but
        malformed (unknown type, missing required field).
    """
    raw_auth = raw.get("auth")
    if raw_auth is None:
        return None
    if not isinstance(raw_auth, dict):
        raise OmnigentError(
            "executor.auth must be a mapping, e.g. {type: databricks, profile: oss}",
            code=ErrorCode.INVALID_INPUT,
        )
    auth_type = str(raw_auth.get("type", ""))
    if auth_type == "api_key":
        raw_key = str(raw_auth.get("api_key") or "")
        if not raw_key:
            raise OmnigentError(
                "executor.auth.api_key is required when type is 'api_key'",
                code=ErrorCode.INVALID_INPUT,
            )
        source_env_names = set(_api_key_source_env_names(raw_key))
        serialized_names = raw_auth.get("source_env_names", ())
        if not isinstance(serialized_names, (list, tuple)):
            raise OmnigentError(
                "executor.auth.source_env_names must be a list of environment variable names",
                code=ErrorCode.INVALID_INPUT,
            )
        for name in serialized_names:
            if not isinstance(name, str) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None:
                raise OmnigentError(
                    "executor.auth.source_env_names must contain valid environment variable names",
                    code=ErrorCode.INVALID_INPUT,
                )
            source_env_names.update(env_names_with_omnigent_prefix(name))
        api_key = expand_env_vars({"api_key": raw_key})["api_key"] if expand_env else raw_key
        raw_base_url = raw_auth.get("base_url")
        base_url: str | None = None
        if raw_base_url is not None:
            raw_base_url_str = str(raw_base_url)
            base_url = (
                expand_env_vars({"base_url": raw_base_url_str})["base_url"]
                if expand_env
                else raw_base_url_str
            )
        return ApiKeyAuth(
            api_key=api_key, base_url=base_url, source_env_names=tuple(sorted(source_env_names))
        )
    if auth_type == "databricks":
        profile_val = str(raw_auth.get("profile") or "")
        if not profile_val:
            raise OmnigentError(
                "executor.auth.profile is required when type is 'databricks'",
                code=ErrorCode.INVALID_INPUT,
            )
        return DatabricksAuth(profile=profile_val)
    if auth_type == "provider":
        name_val = str(raw_auth.get("name") or "")
        if not name_val:
            raise OmnigentError(
                "executor.auth.name is required when type is 'provider'",
                code=ErrorCode.INVALID_INPUT,
            )
        return ProviderAuth(name=name_val)
    raise OmnigentError(
        f"executor.auth.type must be 'api_key', 'databricks', or 'provider', got {auth_type!r}",
        code=ErrorCode.INVALID_INPUT,
    )


def _parse_os_env(
    raw: object,
) -> OSEnvSpec | None:
    """
    Parse the top-level ``os_env:`` block into an :class:`OSEnvSpec`.

    Native Omnigent YAML mirrors the omnigent YAML shape so users
    moving from one to the other don't have to relearn the
    config surface — a top-level ``os_env:`` mapping with
    ``type``, ``cwd``, ``sandbox: {...}``, ``fork``, and
    ``start_in_scratch`` keys. See
    :class:`omnigent.inner.datamodel.OSEnvSpec` for the
    semantics of each field.

    :param raw: The raw ``os_env:`` value from config.yaml.
        Either a mapping (parsed) or absent (``None``).
        Example: ``{"type": "caller_process", "cwd": ".",
        "sandbox": {"type": "linux_bwrap",
        "write_paths": ["."], "allow_network": False}}``.
    :returns: A populated :class:`OSEnvSpec` when the block is
        present, ``None`` when absent.
    :raises OmnigentError: If *raw* is not a mapping, or
        ``start_in_scratch`` is set together with ``fork`` (those
        knobs both manage the agent's writable workspace and would
        fight each other), or ``start_in_scratch`` is set on a
        spec whose ``sandbox.type`` is ``"none"`` (no scratch
        tmpdir is created in that case so there is nothing to
        chdir into).
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise OmnigentError(
            f"os_env must be a YAML mapping, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    sandbox = _parse_os_env_sandbox(raw.get("sandbox"))
    cwd_raw = raw.get("cwd")
    fork = bool(raw.get("fork", False))
    start_in_scratch = bool(raw.get("start_in_scratch", False))
    if start_in_scratch and fork:
        raise OmnigentError(
            "os_env.start_in_scratch and os_env.fork are mutually exclusive: "
            "fork already provides a writable workspace by copying cwd",
            code=ErrorCode.INVALID_INPUT,
        )
    if start_in_scratch and sandbox is not None and sandbox.type == "none":
        raise OmnigentError(
            "os_env.start_in_scratch requires an active sandbox; "
            "sandbox.type=none does not create a scratch tmpdir",
            code=ErrorCode.INVALID_INPUT,
        )
    return OSEnvSpec(
        type=str(raw.get("type", "caller_process")),
        cwd=str(cwd_raw) if cwd_raw is not None else None,
        sandbox=sandbox,
        fork=fork,
        start_in_scratch=start_in_scratch,
    )


def _parse_terminals(
    raw: object,
) -> dict[str, TerminalEnvSpec] | None:
    """
    Parse the top-level ``terminals:`` block into a map of
    :class:`TerminalEnvSpec`.

    Native Omnigent YAML mirrors the omnigent-compat ``terminals:`` shape — a
    mapping of ``terminal_name`` → ``{command, args, env, os_env,
    allow_cwd_override, allow_sandbox_override, scrollback, ...}`` — so a
    bundle agent registers the ``sys_terminal_*`` toolkit exactly like a
    compat agent. Closes the native-YAML gap left as additive follow-up in
    ``designs/OMNIGENT_TERMINAL_BRIDGE.md`` §3 (``_parse_terminals`` parallel to
    ``_parse_os_env``).

    :param raw: The raw ``terminals:`` value from config.yaml — a mapping of
        terminal name → config, or absent (``None``). Example:
        ``{"claude_code": {"command": "isaac", "allow_cwd_override": True,
        "os_env": {"type": "caller_process", "sandbox": {"type": "none"}}}}``.
    :returns: Map of terminal name → :class:`TerminalEnvSpec` when present and
        non-empty, else ``None`` (so ``sys_terminal_*`` stays unregistered).
    :raises OmnigentError: If ``terminals`` (or any entry) is not a mapping,
        or an entry's ``args`` / ``env`` are the wrong type.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise OmnigentError(
            f"terminals must be a YAML mapping, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    terminals: dict[str, TerminalEnvSpec] = {}
    for name, entry in raw.items():
        if not isinstance(entry, dict):
            raise OmnigentError(
                f"terminals.{name} must be a YAML mapping, got {type(entry).__name__}",
                code=ErrorCode.INVALID_INPUT,
            )
        args_raw = entry.get("args") or []
        env_raw = entry.get("env") or {}
        if not isinstance(args_raw, list):
            raise OmnigentError(
                f"terminals.{name}.args must be a list", code=ErrorCode.INVALID_INPUT
            )
        if not isinstance(env_raw, dict):
            raise OmnigentError(
                f"terminals.{name}.env must be a mapping", code=ErrorCode.INVALID_INPUT
            )
        # os_env may be a nested mapping (parsed like top-level os_env), the
        # literal string "inherit", or absent.
        raw_os_env = entry.get("os_env")
        os_env = raw_os_env if isinstance(raw_os_env, str) else _parse_os_env(raw_os_env)
        terminals[name] = TerminalEnvSpec(
            command=entry.get("command"),
            args=[str(a) for a in args_raw],
            env={str(k): str(v) for k, v in env_raw.items()},
            os_env=os_env,
            allow_cwd_override=bool(entry.get("allow_cwd_override", False)),
            allow_sandbox_override=bool(entry.get("allow_sandbox_override", False)),
            log_file=entry.get("log_file"),
            scrollback=_parse_int_field(
                entry.get("scrollback", 10000),
                f"terminals.{name}.scrollback",
            ),
            session_prefix=str(entry.get("session_prefix", "omni_")),
            tmux_allow_passthrough=bool(entry.get("tmux_allow_passthrough", False)),
            tmux_start_on_attach=bool(entry.get("tmux_start_on_attach", False)),
        )
    return terminals or None


def _parse_os_env_sandbox(
    raw: object,
) -> OSEnvSandboxSpec | None:
    """
    Parse the ``os_env.sandbox:`` block into an
    :class:`OSEnvSandboxSpec`.

    :param raw: The raw ``sandbox:`` value from the
        ``os_env:`` mapping. Either a mapping (parsed) or
        absent (``None``). Example:
        ``{"type": "linux_bwrap", "read_paths": ["/usr"],
        "write_paths": ["."], "write_files":
        ["/home/me/.claude.json"], "cwd_allow_hidden": [".venv",
        ".git"], "cwd_hidden_scan_max_entries": 100000,
        "cwd_hidden_scan_overflow": "warn",
        "cwd_hidden_scan_recursive": False,
        "mask_paths": ["config/production.key"],
        "env_passthrough": ["AWS_PROFILE", "GITHUB_TOKEN"],
        "allow_network": False}``.
    :returns: A populated :class:`OSEnvSandboxSpec` when the
        block is present, ``None`` when absent.
    :raises OmnigentError: If *raw* is not a mapping, or
        ``cwd_allow_hidden`` is not a list of strings, or any
        ``cwd_allow_hidden`` entry contains a path separator, or
        ``cwd_hidden_scan_max_entries`` is not a positive integer,
        or ``cwd_hidden_scan_overflow`` is not one of ``"error"``,
        ``"warn"``, ``"unlimited"``, or ``cwd_hidden_scan_recursive``
        is not a boolean, or ``mask_paths`` is not a list of non-empty
        strings, or ``env_passthrough`` is not a list of POSIX
        environment variable names.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise OmnigentError(
            f"os_env.sandbox must be a YAML mapping, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    from omnigent.inner.datamodel import parse_docker_build

    try:
        docker_build = parse_docker_build(raw.get("docker_build", False))
    except ValueError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    read_paths_raw = raw.get("read_paths")
    write_paths_raw = raw.get("write_paths")
    write_files_raw = raw.get("write_files")
    cwd_allow_hidden = _parse_cwd_allow_hidden(raw.get("cwd_allow_hidden"))
    max_entries = _parse_cwd_hidden_scan_max_entries(raw.get("cwd_hidden_scan_max_entries"))
    overflow = _parse_cwd_hidden_scan_overflow(raw.get("cwd_hidden_scan_overflow"))
    recursive = _parse_cwd_hidden_scan_recursive(raw.get("cwd_hidden_scan_recursive"))
    mask_paths = _parse_mask_paths(raw.get("mask_paths"))
    env_passthrough = _parse_env_passthrough(raw.get("env_passthrough"))
    egress_rules = _parse_egress_rules(raw.get("egress_rules"))
    git_ssh = _parse_git_ssh(raw.get("git_ssh"))
    from omnigent.inner.tcp_egress_policy import parse_tcp_egress

    tcp_egress = parse_tcp_egress(raw.get("tcp_egress"), egress_rules=egress_rules or ())
    from omnigent.inner.sandbox import _default_sandbox_for_platform, _resolve_sandbox_type

    if "type" not in raw:
        sandbox_type = _default_sandbox_for_platform().type
    else:
        raw_type = raw["type"]
        if raw_type is not None and not isinstance(raw_type, str):
            raise OmnigentError(
                "os_env.sandbox.type must be a string or null, "
                f"got {type(raw_type).__name__}: {raw_type!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        sandbox_type = _resolve_sandbox_type(raw_type)
    try:
        parsed_write_paths = parse_write_paths(write_paths_raw)
    except ValueError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    if sandbox_type != "linux_bwrap" and any(
        not isinstance(p, str) and p.copy_on_write for p in parsed_write_paths or []
    ):
        raise OmnigentError(
            "copy_on_write requires sandbox.type=linux_bwrap", code=ErrorCode.INVALID_INPUT
        )
    if egress_rules and sandbox_type not in ("linux_bwrap", "darwin_seatbelt"):
        raise OmnigentError(
            "os_env.sandbox.egress_rules requires sandbox.type=linux_bwrap "
            "(Linux) or sandbox.type=darwin_seatbelt (macOS) for hard "
            "network enforcement: those backends restrict network access "
            "at spawn time so the MITM proxy is the only egress path. "
            f"Got sandbox.type={sandbox_type!r}. "
            "Fix: set os_env.sandbox.type to linux_bwrap on Linux or "
            "darwin_seatbelt on macOS; do not use sandbox.type=none with "
            "egress_rules.",
            code=ErrorCode.INVALID_INPUT,
        )
    if git_ssh and sandbox_type not in ("linux_bwrap", "darwin_seatbelt"):
        raise OmnigentError(
            "os_env.sandbox.git_ssh requires linux_bwrap or darwin_seatbelt "
            "for hard network enforcement",
            code=ErrorCode.INVALID_INPUT,
        )
    if tcp_egress and sandbox_type not in ("linux_bwrap", "darwin_seatbelt"):
        raise OmnigentError(
            "os_env.sandbox.tcp_egress requires linux_bwrap or darwin_seatbelt "
            "for hard network enforcement",
            code=ErrorCode.INVALID_INPUT,
        )
    credential_proxy = _parse_credential_proxy(raw.get("credential_proxy"))
    if credential_proxy is not None and sandbox_type not in ("linux_bwrap", "darwin_seatbelt"):
        raise OmnigentError(
            "os_env.sandbox.credential_proxy requires sandbox.type=linux_bwrap "
            "(Linux) or sandbox.type=darwin_seatbelt (macOS) so credentials are "
            "bound to a hardened helper boundary. "
            f"Got sandbox.type={sandbox_type!r}.",
            code=ErrorCode.INVALID_INPUT,
        )
    if credential_proxy is not None and not egress_rules:
        raise OmnigentError(
            "os_env.sandbox.credential_proxy requires os_env.sandbox.egress_rules: "
            "the MITM egress proxy is what swaps the synthetic placeholder for the "
            "real credential and rejects placeholder leaks, so it must be active.",
            code=ErrorCode.INVALID_INPUT,
        )
    macos_reason = _credential_proxy_macos_unsupported_reason(credential_proxy, sandbox_type)
    if macos_reason is not None:
        raise OmnigentError(macos_reason, code=ErrorCode.INVALID_INPUT)
    allow_private = raw.get("egress_allow_private_destinations", False)
    if not isinstance(allow_private, bool):
        raise OmnigentError(
            "os_env.sandbox.egress_allow_private_destinations must be a "
            f"boolean, got {type(allow_private).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    return OSEnvSandboxSpec(
        type=sandbox_type,
        docker_build=docker_build,
        read_paths=[str(p) for p in read_paths_raw] if read_paths_raw is not None else None,
        write_paths=parsed_write_paths,
        write_files=[str(p) for p in write_files_raw] if write_files_raw is not None else None,
        allow_network=bool(raw.get("allow_network", True)),
        cwd_allow_hidden=cwd_allow_hidden,
        cwd_hidden_scan_max_entries=max_entries,
        cwd_hidden_scan_overflow=overflow,
        cwd_hidden_scan_recursive=recursive,
        mask_paths=mask_paths,
        env_passthrough=env_passthrough,
        egress_rules=egress_rules,
        egress_allow_private_destinations=allow_private,
        credential_proxy=credential_proxy,
        git_ssh=git_ssh,
        tcp_egress=tcp_egress,
    )


def _parse_cwd_allow_hidden(raw: object) -> list[str] | None:
    """
    Parse and validate the ``cwd_allow_hidden:`` field of
    ``os_env.sandbox``.

    Each entry must be a single path component (no ``/``, ``\\``,
    or ``.`` / ``..`` traversal). The special entry ``"*"`` explicitly
    disables dotpath masking for trusted roots while preserving escaping-
    symlink masking.

    :param raw: Raw value from the YAML, e.g. ``[".venv", ".git"]``,
        or ``None`` when the field is absent.
    :returns: List of validated component names, or ``None`` when
        ``raw`` is ``None`` (the resolver will then apply the
        backend's documented default).
    :raises OmnigentError: If ``raw`` isn't a list, contains a
        non-string entry, or contains an entry with a path separator
        or traversal component.
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise OmnigentError(
            f"os_env.sandbox.cwd_allow_hidden must be a list, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    sanitized: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            raise OmnigentError(
                "os_env.sandbox.cwd_allow_hidden entries must be strings, "
                f"got {type(entry).__name__}: {entry!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        if not entry:
            raise OmnigentError(
                "os_env.sandbox.cwd_allow_hidden entries must not be empty strings",
                code=ErrorCode.INVALID_INPUT,
            )
        if "/" in entry or "\\" in entry or entry in (".", ".."):
            raise OmnigentError(
                "os_env.sandbox.cwd_allow_hidden entries must be single path "
                f"components (no separators or '.'/'..'): {entry!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        sanitized.append(entry)
    return sanitized


_CWD_HIDDEN_SCAN_OVERFLOW_MODES = ("error", "warn", "unlimited")


def _parse_cwd_hidden_scan_max_entries(raw: object) -> int:
    """
    Parse ``os_env.sandbox.cwd_hidden_scan_max_entries``.

    Falls back to the dataclass default (50000) when the field is
    absent. Rejects non-integers and non-positive values at parse
    time so a misconfiguration surfaces immediately rather than at
    spawn time.

    YAML readers occasionally hand us ``True`` / ``False`` for
    fields the author meant as numbers; the explicit ``bool``
    rejection below catches that.

    :param raw: Raw value from the YAML, e.g. ``100000`` or ``None``.
    :returns: Validated positive integer, or the dataclass default
        when ``raw`` is ``None``.
    :raises OmnigentError: If ``raw`` is not an int or is not
        strictly positive.
    """
    if raw is None:
        return cast(
            int,
            OSEnvSandboxSpec.__dataclass_fields__["cwd_hidden_scan_max_entries"].default,
        )
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise OmnigentError(
            "os_env.sandbox.cwd_hidden_scan_max_entries must be an integer, "
            f"got {type(raw).__name__}: {raw!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    if raw <= 0:
        raise OmnigentError(
            f"os_env.sandbox.cwd_hidden_scan_max_entries must be > 0, got {raw}",
            code=ErrorCode.INVALID_INPUT,
        )
    return raw


def _parse_cwd_hidden_scan_overflow(raw: object) -> str:
    """
    Parse ``os_env.sandbox.cwd_hidden_scan_overflow``.

    Falls back to the dataclass default (``"warn"``) when the field
    is absent — a partial best-effort mask plus a ``CRITICAL`` log
    line, which beats blocking every spawn on workspaces (notably
    ones with ``node_modules``) that routinely exceed the cap. Set
    ``"error"`` explicitly for untrusted trees. Rejects any value not
    in :data:`_CWD_HIDDEN_SCAN_OVERFLOW_MODES`.

    :param raw: Raw value from the YAML, e.g. ``"warn"`` or ``None``.
    :returns: One of ``"error"``, ``"warn"``, ``"unlimited"``.
    :raises OmnigentError: If ``raw`` is not one of the supported
        modes.
    """
    if raw is None:
        return cast(
            str,
            OSEnvSandboxSpec.__dataclass_fields__["cwd_hidden_scan_overflow"].default,
        )
    if not isinstance(raw, str) or raw not in _CWD_HIDDEN_SCAN_OVERFLOW_MODES:
        raise OmnigentError(
            "os_env.sandbox.cwd_hidden_scan_overflow must be one of "
            f"{list(_CWD_HIDDEN_SCAN_OVERFLOW_MODES)}, got {raw!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    return raw


def _parse_cwd_hidden_scan_recursive(raw: object) -> bool:
    """
    Parse ``os_env.sandbox.cwd_hidden_scan_recursive``.

    Falls back to the dataclass default (``False`` — top-level-only
    scan) when the field is absent. Rejects non-boolean values.

    :param raw: Raw value from the YAML, e.g. ``True`` or ``None``.
    :returns: ``True`` to recurse the full tree, ``False`` to scan
        only the top level of each root.
    :raises OmnigentError: If ``raw`` is not a boolean.
    """
    if raw is None:
        return cast(
            bool,
            OSEnvSandboxSpec.__dataclass_fields__["cwd_hidden_scan_recursive"].default,
        )
    if not isinstance(raw, bool):
        raise OmnigentError(
            "os_env.sandbox.cwd_hidden_scan_recursive must be a boolean, "
            f"got {type(raw).__name__}: {raw!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    return raw


def _parse_mask_paths(raw: object) -> list[str] | None:
    """
    Parse and validate the ``mask_paths:`` field of ``os_env.sandbox``.

    Each entry is a path string the backend resolves like
    ``read_paths`` (``~`` expanded, relative-to-cwd, ``$VAR`` left
    intact). We only validate shape here; path resolution happens in
    the backend's ``resolve()``.

    :param raw: Raw value from the YAML — ``None``, or a list of
        non-empty path strings.
    :returns: The list of path strings, or ``None`` when absent.
    :raises OmnigentError: If ``raw`` is not a list, or any entry is
        not a non-empty string.
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise OmnigentError(
            f"os_env.sandbox.mask_paths must be a list, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    sanitized: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            raise OmnigentError(
                "os_env.sandbox.mask_paths entries must be strings, "
                f"got {type(entry).__name__}: {entry!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        if not entry:
            raise OmnigentError(
                "os_env.sandbox.mask_paths entries must not be empty strings",
                code=ErrorCode.INVALID_INPUT,
            )
        sanitized.append(entry)
    return sanitized


# POSIX-portable environment variable name: starts with a letter or
# underscore, followed by letters, digits, or underscores. We don't
# accept anything weirder because (a) anything outside this is almost
# certainly a typo or attack surface, and (b) the env var name will
# be passed straight to ``os.execve``, which interprets ``=`` as the
# name/value separator.
_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _parse_env_passthrough(raw: object) -> list[str] | None:
    """
    Parse and validate the ``env_passthrough:`` field of
    ``os_env.sandbox``.

    Each entry must be a syntactically valid POSIX environment
    variable name (``[A-Za-z_][A-Za-z0-9_]*``) so we can pass it
    straight to ``os.execve`` and so that an entry containing ``=``
    or other shell-meaningful characters can't smuggle a *value*
    through the *name* slot.

    Validation happens here at parse time so a misconfigured spec
    fails immediately rather than silently passing through a bogus
    name (which would be a no-op at spawn time and silently
    weaken whatever the user thought they were granting).

    :param raw: Raw value from the YAML, e.g.
        ``["AWS_PROFILE", "GITHUB_TOKEN"]``, or ``None`` when the
        field is absent.
    :returns: List of validated env-var names, or ``None`` when
        ``raw`` is ``None`` (the helper will then inherit only the
        always-passed defaults).
    :raises OmnigentError: If ``raw`` isn't a list, contains a
        non-string entry, or contains an entry that isn't a valid
        POSIX env var name.
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise OmnigentError(
            f"os_env.sandbox.env_passthrough must be a list, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    sanitized: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            raise OmnigentError(
                "os_env.sandbox.env_passthrough entries must be strings, "
                f"got {type(entry).__name__}: {entry!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        if not _ENV_VAR_NAME_RE.match(entry):
            raise OmnigentError(
                "os_env.sandbox.env_passthrough entries must be POSIX "
                "environment variable names "
                f"(letters/digits/underscore, not starting with a digit): {entry!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        sanitized.append(entry)
    return sanitized


def _parse_egress_rules(raw: object) -> list[EgressRuleEntry] | None:
    """
    Parse and validate the ``egress_rules:`` field of
    ``os_env.sandbox``.

    Accepts HTTP rule strings (``"METHODS host[:port]/path/glob"``) and
    target-grouped gRPC rule mappings (``{"grpc": "host[:port]",
    "methods": ["Service/Method", ...]}``). Each entry is validated at
    parse time via :mod:`~omnigent.inner.egress.rules` so syntax errors
    surface immediately rather than at proxy start time.

    :param raw: The raw value from the YAML mapping. ``None``
        means "no egress filtering".
    :returns: A list of validated rule entries, or ``None``.
    :raises OmnigentError: If the value isn't a list or any
        rule fails to parse.
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise OmnigentError(
            f"os_env.sandbox.egress_rules must be a list, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    if not raw:
        return None
    from omnigent.inner.egress.rules import parse_grpc_rule, parse_rule

    validated: list[EgressRuleEntry] = []
    for i, entry in enumerate(raw):
        if isinstance(entry, str):
            try:
                parse_rule(entry)
            except ValueError as exc:
                raise OmnigentError(
                    f"os_env.sandbox.egress_rules[{i}] is invalid: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
            validated.append(entry)
        elif isinstance(entry, (Mapping, GrpcEgressRuleSpec)):
            try:
                grpc_spec, _ = parse_grpc_rule(entry)
            except ValueError as exc:
                raise OmnigentError(
                    f"os_env.sandbox.egress_rules[{i}] is invalid: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
            validated.append(grpc_spec)
        else:
            raise OmnigentError(
                "os_env.sandbox.egress_rules entries must be strings or gRPC rule mappings, "
                f"got {type(entry).__name__} at index {i}: {entry!r}",
                code=ErrorCode.INVALID_INPUT,
            )
    return validated


def _parse_model_egress(raw: object) -> list[str] | None:
    """Parse the explicit model-signing grant independently of generic egress."""
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        raise OmnigentError(
            "model_egress must be a non-empty list of HTTP egress rules",
            code=ErrorCode.INVALID_INPUT,
        )
    from omnigent.inner.egress.rules import parse_rule

    validated: list[str] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, str):
            raise OmnigentError(
                f"model_egress[{index}] must be a string",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            parse_rule(entry)
        except ValueError as exc:
            raise OmnigentError(
                f"model_egress[{index}] is invalid: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        validated.append(entry)
    return validated


# YAML ``credential_proxy[*].type`` values are validated by the
# ``Literal`` on :class:`_CredentialProxyItemModel`. ``https_*`` are
# low-level primitives that work for any SaaS; ``git_https`` /
# ``gh_basic`` are presets that auto-wire git / the GitHub CLI.
# ``gh_basic`` hosts when ``targets`` is omitted: the git host plus the
# REST/GraphQL API host.
_GH_BASIC_DEFAULT_TARGETS = ("github.com", "api.github.com")
# Env vars the GitHub CLI reads for its API token; both are set to the
# synthetic placeholder so ``gh api`` authenticates through the proxy.
_GH_TOKEN_ENV_VARS = ("GH_TOKEN", "GITHUB_TOKEN")
_MTLS_IDENTITY_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_MTLS_ONLY_FIELDS = ("cert_file", "key_file", "ca_file", "allowed_cidrs", "identity")


class _CredentialSourceModel(BaseModel):  # type: ignore[explicit-any]
    """Pydantic boundary model for a ``credential_proxy[*].source`` mapping.

    The secret origin is a structured single-key mapping —
    ``{env: VAR}``, ``{file: path}``, ``{command: cmd}``, or
    ``{unix_socket: path}`` — rather than
    a prefix-encoded string. Exactly one key must be set. Pydantic
    validates the shape here; :meth:`to_spec` converts it to the internal
    :class:`CredentialSourceSpec` dataclass the runtime consumes.

    :param env: Parent environment variable name carrying the secret,
        e.g. ``"OA_TEST_GITHUB_PAT"``.
    :param file: File path (``~`` expanded at resolution time) holding the
        secret, e.g. ``"~/.config/tokens/github_pat.txt"``.
    :param command: Shell command whose stdout is the secret, e.g.
        ``"gh auth token"``.
    :param unix_socket: Private HTTP broker socket serving a token at ``/token``.
    :param refresh_interval_seconds: Optional positive cache lifetime for
        file or Unix socket sources, in seconds.
    """

    model_config = ConfigDict(extra="forbid")

    env: str | None = None
    file: str | None = None
    command: str | None = None
    unix_socket: str | None = None
    refresh_interval_seconds: float | None = Field(
        default=None, gt=0, allow_inf_nan=False, strict=True
    )

    @model_validator(mode="after")
    def _exactly_one_source(self) -> _CredentialSourceModel:
        """
        Require exactly one source key and validate its value.

        :returns: ``self`` once validated.
        :raises ValueError: If zero or multiple keys are set, ``env`` is
            not a POSIX environment variable name, or ``file`` / ``command``
            is blank.
        """
        set_keys = [
            name
            for name, value in (
                ("env", self.env),
                ("file", self.file),
                ("command", self.command),
                ("unix_socket", self.unix_socket),
            )
            if value is not None
        ]
        if len(set_keys) != 1:
            raise ValueError(
                "source must set exactly one of 'env', 'file', 'command', or 'unix_socket'"
            )
        if self.env is not None and not _ENV_VAR_NAME_RE.match(self.env):
            raise ValueError("source 'env' must be a POSIX environment variable name")
        if self.file is not None and not self.file.strip():
            raise ValueError("source 'file' must be a non-empty path")
        if self.command is not None and not self.command.strip():
            raise ValueError("source 'command' must be a non-empty command")
        if self.unix_socket is not None and not self.unix_socket.strip():
            raise ValueError("source 'unix_socket' must be a non-empty path")
        if self.refresh_interval_seconds is not None and (
            self.env is not None or self.command is not None
        ):
            raise ValueError(
                "refresh_interval_seconds requires a file or unix_socket source; "
                "shell commands cannot refresh"
            )
        return self

    def to_spec(self) -> CredentialSourceSpec:
        """
        Convert this validated model into a :class:`CredentialSourceSpec`.

        :returns: The internal dataclass the runtime resolves the secret
            from. Exactly one of ``env`` / ``file`` / ``command`` / ``unix_socket`` is set
            (guaranteed by :meth:`_exactly_one_source`).
        """
        if self.env is not None:
            return CredentialSourceSpec(kind="env", env=self.env)
        if self.unix_socket is not None:
            return CredentialSourceSpec(
                kind="unix_socket",
                path=self.unix_socket.strip(),
                refresh_interval_seconds=self.refresh_interval_seconds,
            )
        if self.file is not None:
            return CredentialSourceSpec(
                kind="file",
                path=self.file.strip(),
                refresh_interval_seconds=self.refresh_interval_seconds,
            )
        assert self.command is not None
        return CredentialSourceSpec(
            kind="command",
            command=self.command.strip(),
            refresh_interval_seconds=self.refresh_interval_seconds,
        )


class _CredentialProxyItemModel(BaseModel):  # type: ignore[explicit-any]
    """Pydantic boundary model for one raw ``credential_proxy`` entry.

    Validates the entry's *shape* — ``type``, ``source``, ``target`` /
    ``targets`` cardinality, the optional ``env`` injection shim, and the
    optional Basic ``username`` — replacing the hand-rolled per-field
    ``isinstance`` checks. The parser then normalizes each validated model
    into one or more :class:`CredentialProxyEntry` host bindings (the
    domain transformation pydantic can't express: host/path splitting,
    ``gh_basic`` git-vs-API split, default targets). Unknown keys are
    rejected (``extra="forbid"``) so typos fail loud.

    :param type: Credential preset / primitive, one of ``"https_bearer"``,
        ``"https_basic"``, ``"git_https"``, ``"gh_basic"``.
    :param source: Where the parent resolves the real secret from.
    :param target: A single ``host`` or ``host/path`` binding, e.g.
        ``"github.com/org/repo.git"``. Mutually exclusive with ``targets``.
    :param targets: A non-empty list of ``host`` / ``host/path`` bindings.
        Mutually exclusive with ``target``.
    :param env: Optional sandbox env var that receives the synthetic
        placeholder (opt-in injection shim for credential-gating clients);
        a POSIX environment variable name. Only accepted for the
        ``https_*`` primitives — ``git_https`` / ``gh_basic`` manage
        injection themselves.
    :param username: Optional Basic-auth username for ``https_basic`` /
        ``git_https`` (defaults to ``x-access-token``).
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["https_bearer", "https_basic", "git_https", "gh_basic", "databricks_cli", "mtls"]
    source: _CredentialSourceModel | None = None
    target: str | None = None
    targets: list[str] | None = None
    env: str | None = None
    username: str | None = None
    profiles: list[str] | None = None
    default: str | None = None
    cert_file: str | None = None
    key_file: str | None = None
    ca_file: str | None = None
    allowed_cidrs: list[str] | None = None
    identity: str | None = None

    @field_validator("env")
    @classmethod
    def _env_is_posix(cls, value: str | None) -> str | None:
        """
        Reject an ``env`` that is not a POSIX environment variable name.

        :param value: The raw ``env`` value, or ``None`` when absent.
        :returns: ``value`` unchanged when valid.
        :raises ValueError: If ``env`` is present but malformed.
        """
        if value is not None and not _ENV_VAR_NAME_RE.match(value):
            raise ValueError("env must be a POSIX environment variable name")
        return value

    @field_validator("username")
    @classmethod
    def _username_nonempty(cls, value: str | None) -> str | None:
        """
        Reject an empty ``username``.

        :param value: The raw ``username`` value, or ``None`` when absent.
        :returns: ``value`` unchanged when valid.
        :raises ValueError: If ``username`` is present but empty.
        """
        if value is not None and not value:
            raise ValueError("username must be a non-empty string")
        return value

    @model_validator(mode="after")
    def _check_target_cardinality(self) -> _CredentialProxyItemModel:
        """
        Enforce ``target`` / ``targets`` cardinality and per-type options.

        ``https_*`` and ``git_https`` require exactly one of ``target`` or
        ``targets``; ``gh_basic`` allows neither (it defaults to the
        GitHub git + API hosts) but not both. The ``env`` shim is only
        meaningful for the ``https_*`` primitives, and ``username`` only
        applies to the Basic schemes. ``databricks_cli`` is profile-keyed:
        it takes ``profiles`` (+ optional ``default``) and none of the
        host-keyed fields (``source`` is implicit — the profile). ``mtls``
        binds a parent-held client certificate (or named host identity) to
        one or more ``host[:port]`` targets.

        :returns: ``self`` once validated.
        :raises ValueError: On a cardinality violation or a per-type
            option that does not apply.
        """
        if self.type == "databricks_cli":
            return self._check_databricks_cli()
        if self.type == "mtls":
            return self._check_mtls()
        for name in _MTLS_ONLY_FIELDS:
            if getattr(self, name) is not None:
                raise ValueError(f"{self.type} does not accept {name!r}")
        # The host-keyed types resolve their secret from an explicit source.
        if self.source is None:
            raise ValueError("source is required")
        if self.profiles is not None:
            raise ValueError(f"{self.type} does not accept 'profiles'")
        if self.default is not None:
            raise ValueError(f"{self.type} does not accept 'default'")
        has_target = self.target is not None
        has_targets = self.targets is not None
        if has_targets and not self.targets:
            raise ValueError("targets must be a non-empty list")
        if self.type == "gh_basic":
            if has_target and has_targets:
                raise ValueError("gh_basic accepts at most one of 'target' or 'targets'")
        elif has_target == has_targets:
            raise ValueError("must declare exactly one of 'target' or 'targets'")
        if self.env is not None and self.type in ("git_https", "gh_basic"):
            raise ValueError(f"{self.type} does not accept an 'env' injection shim")
        if self.username is not None and self.type == "https_bearer":
            raise ValueError("https_bearer does not accept a 'username'")
        return self

    def _check_mtls(self) -> _CredentialProxyItemModel:
        """Validate a parent-held ``mtls`` client-certificate entry."""
        for name, value in (
            ("source", self.source),
            ("env", self.env),
            ("username", self.username),
            ("profiles", self.profiles),
            ("default", self.default),
        ):
            if value is not None:
                raise ValueError(f"mtls does not accept {name!r}")
        has_target = self.target is not None
        has_targets = self.targets is not None
        if has_targets and not self.targets:
            raise ValueError("targets must be a non-empty list")
        if has_target == has_targets:
            raise ValueError("must declare exactly one of 'target' or 'targets'")
        has_cert = self.cert_file is not None
        has_identity = self.identity is not None
        if has_cert == has_identity:
            raise ValueError("mtls must declare exactly one of 'cert_file' or 'identity'")
        if has_identity:
            assert self.identity is not None
            if self.key_file is not None or self.ca_file is not None:
                raise ValueError("mtls 'identity' cannot be combined with 'key_file' or 'ca_file'")
            if not _MTLS_IDENTITY_NAME_RE.fullmatch(self.identity):
                raise ValueError(
                    "mtls 'identity' must be an ASCII identifier (letters, digits, '_', '.', '-')"
                )
        else:
            for field_name, path_value in (
                ("cert_file", self.cert_file),
                ("key_file", self.key_file),
                ("ca_file", self.ca_file),
            ):
                if path_value is None:
                    continue
                stripped = path_value.strip()
                if not stripped or "\x00" in stripped:
                    raise ValueError(f"mtls {field_name!r} must be a non-empty path")
                if not Path(stripped).expanduser().is_absolute():
                    raise ValueError(f"mtls {field_name!r} must be an absolute path")
        return self

    def _check_databricks_cli(self) -> _CredentialProxyItemModel:
        """
        Validate a ``databricks_cli`` entry.

        The Databricks CLI is profile-keyed: it takes a non-empty
        ``profiles`` list and an optional ``default`` (which must be one of
        the listed profiles). The host-keyed fields (``source`` — resolved
        from the profile — ``target``/``targets``, ``env``, ``username``)
        do not apply and are rejected so typos fail loud.

        :returns: ``self`` once validated.
        :raises ValueError: On a missing/empty/duplicate profile, a
            ``default`` outside ``profiles``, or a host-keyed field set.
        """
        for name in ("source", "target", "targets", "env", "username", *_MTLS_ONLY_FIELDS):
            if getattr(self, name) is not None:
                raise ValueError(f"databricks_cli does not accept {name!r}")
        if not self.profiles:
            raise ValueError("databricks_cli requires a non-empty 'profiles' list")
        seen: set[str] = set()
        for profile in self.profiles:
            if not profile or not profile.strip():
                raise ValueError("databricks_cli 'profiles' entries must be non-empty strings")
            if profile in seen:
                raise ValueError(f"databricks_cli lists profile {profile!r} more than once")
            seen.add(profile)
        if self.default is not None and self.default not in self.profiles:
            raise ValueError(
                f"databricks_cli 'default' {self.default!r} must be one of 'profiles'"
            )
        return self


def _format_validation_error(exc: ValidationError) -> str:
    """
    Render a pydantic ``ValidationError`` as one compact line.

    The credential-proxy parser wraps pydantic failures in
    :class:`OmnigentError` so the CLI / loader surface a single error
    type. This flattens pydantic's structured errors into ``field:
    message`` clauses joined by ``; ``, keyed by the dotted field
    location.

    :param exc: The raised pydantic validation error.
    :returns: A semicolon-joined summary, e.g. ``"source: source must
        set exactly one of 'env', 'file', or 'command'"``. When the
        failure is on the entry root (e.g. a cardinality model
        validator), the location renders as ``"(entry)"``.
    """
    clauses: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "(entry)"
        clauses.append(f"{loc}: {err['msg']}")
    return "; ".join(clauses)


def _parse_credential_proxy(raw: object) -> CredentialProxySpec | None:
    """
    Parse and validate the ``credential_proxy:`` field of ``os_env.sandbox``.

    Each list entry declares one of four ``type`` values and is normalized
    into one or more :class:`CredentialProxyEntry` bindings. All four
    default to **swap-on-access** — nothing credential-shaped enters the
    sandbox; the egress proxy attaches the real credential to bound-host
    requests:

    - ``https_bearer``: ``target``/``targets`` + ``source`` + optional
      ``env``. Emits ``Authorization: Bearer <real>`` upstream.
    - ``https_basic``: ``target``/``targets`` + ``source`` + optional
      ``env`` + optional ``username``. Emits ``Authorization: Basic <real>``.
    - ``git_https``: ``target``/``targets`` + ``source`` + optional
      ``username``. Git over HTTPS via swap-on-access (Basic).
    - ``gh_basic``: ``source`` + optional ``targets``. Swap-on-access for
      the git host; injects ``GH_TOKEN`` / ``GITHUB_TOKEN`` for the API
      host because ``gh`` won't call without a local token.

    The optional ``env`` field is the opt-in injection shim for clients
    that refuse to issue a request without a local credential.

    Each entry's shape is validated by :class:`_CredentialProxyItemModel`
    (pydantic) before normalization; a :class:`pydantic.ValidationError`
    is re-raised as an :class:`OmnigentError` so callers see one error
    type.

    :param raw: Raw value from the YAML, e.g. ``[{"type": "git_https",
        "target": "github.com/org/repo.git", "source": {"env": "GH_PAT"}}]``,
        or ``None`` when the field is absent.
    :returns: A populated :class:`CredentialProxySpec`, or ``None`` when
        ``raw`` is absent or an empty list.
    :raises OmnigentError: If the value isn't a list, an entry fails
        validation (unknown ``type``, bad ``source``, target cardinality,
        etc.), or two entries bind the same host.
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise OmnigentError(
            f"os_env.sandbox.credential_proxy must be a list, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    if not raw:
        return None
    entries: list[CredentialProxyEntry] = []
    mtls_entries: list[MtlsCredentialEntry] = []
    databricks_profiles: list[DatabricksProfileBinding] = []
    databricks_default: str | None = None
    databricks_seen: set[str] = set()
    for i, item in enumerate(raw):
        try:
            model = _CredentialProxyItemModel.model_validate(item)
        except ValidationError as exc:
            raise OmnigentError(
                f"os_env.sandbox.credential_proxy[{i}] is invalid: "
                f"{_format_validation_error(exc)}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if model.type == "databricks_cli":
            databricks_default = _merge_databricks_cli(
                model,
                profiles=databricks_profiles,
                seen=databricks_seen,
                current_default=databricks_default,
                index=i,
            )
            continue
        if model.type == "mtls":
            mtls_entries.extend(_normalize_mtls(model, index=i))
            continue
        assert model.source is not None  # guaranteed by the model validator
        source = model.source.to_spec()
        if model.type == "gh_basic":
            entries.extend(_normalize_gh_basic(model, source=source, index=i))
        elif model.type == "https_bearer":
            entries.extend(_normalize_https_bearer(model, source=source, index=i))
        elif model.type == "https_basic":
            entries.extend(_normalize_https_basic(model, source=source, index=i))
        else:  # git_https
            entries.extend(_normalize_git_https(model, source=source, index=i))
    # Fail loud on conflicting host bindings. The egress proxy keys its
    # rewrite table by host, so two entries binding the same host would
    # silently last-win (one credential dropped). Reject it at parse time
    # rather than picking a binding nondeterministically. (Databricks
    # hosts are resolved at runtime, so their collision guard lives there.)
    seen_hosts: dict[str, str] = {}
    for entry in entries:
        host_key = entry.host.lower()
        if host_key in seen_hosts:
            raise OmnigentError(
                "os_env.sandbox.credential_proxy binds host "
                f"{entry.host!r} more than once (also via "
                f"{seen_hosts[host_key]!r}); each host may be bound by at "
                "most one credential. Remove the duplicate entry.",
                code=ErrorCode.INVALID_INPUT,
            )
        seen_hosts[host_key] = entry.host
    seen_mtls: set[tuple[str, int]] = set()
    for mtls_entry in mtls_entries:
        mtls_key = (mtls_entry.host.lower(), mtls_entry.port)
        if mtls_key in seen_mtls:
            raise OmnigentError(
                "os_env.sandbox.credential_proxy binds mTLS target "
                f"{mtls_entry.host}:{mtls_entry.port} more than once; each "
                "(host, port) may be bound by at most one mTLS client certificate.",
                code=ErrorCode.INVALID_INPUT,
            )
        seen_mtls.add(mtls_key)
    databricks = (
        DatabricksProxySpec(profiles=databricks_profiles, default=databricks_default)
        if databricks_profiles
        else None
    )
    if not entries and databricks is None and not mtls_entries:
        return None
    return CredentialProxySpec(entries=entries, databricks=databricks, mtls=mtls_entries)


def _merge_databricks_cli(
    model: _CredentialProxyItemModel,
    *,
    profiles: list[DatabricksProfileBinding],
    seen: set[str],
    current_default: str | None,
    index: int,
) -> str | None:
    """
    Merge one validated ``databricks_cli`` entry into the shared profile list.

    Multiple ``databricks_cli`` entries are allowed and coalesced into a
    single :class:`DatabricksProxySpec`. Profile names must be unique
    across every entry (each profile maps to one materialized cfg section
    and one workspace-host binding), and at most one ``default`` may be
    declared in total.

    :param model: The validated entry; ``profiles`` is non-empty and
        ``default`` (if set) is one of them.
    :param profiles: Accumulator of bindings, mutated in place.
    :param seen: Accumulator of profile names already claimed.
    :param current_default: The default declared by a prior entry, or
        ``None``.
    :param index: Entry index for error messages.
    :returns: The (possibly updated) default profile name.
    :raises OmnigentError: On a duplicate profile across entries or a
        second conflicting ``default``.
    """
    assert model.profiles is not None  # guaranteed by the model validator
    for profile in model.profiles:
        if profile in seen:
            raise OmnigentError(
                f"os_env.sandbox.credential_proxy[{index}] lists Databricks "
                f"profile {profile!r} which is already proxied by another "
                "databricks_cli entry; each profile may appear once.",
                code=ErrorCode.INVALID_INPUT,
            )
        seen.add(profile)
        profiles.append(DatabricksProfileBinding(profile=profile))
    if model.default is not None:
        if current_default is not None and current_default != model.default:
            raise OmnigentError(
                "os_env.sandbox.credential_proxy declares conflicting "
                f"databricks_cli defaults ({current_default!r} and "
                f"{model.default!r}); declare at most one default profile.",
                code=ErrorCode.INVALID_INPUT,
            )
        return model.default
    return current_default


def _credential_proxy_macos_unsupported_reason(
    credential_proxy: CredentialProxySpec | None,
    sandbox_type: str,
) -> str | None:
    """
    Explain why a ``credential_proxy`` cannot work under ``darwin_seatbelt``.

    The ``gh_basic`` preset emits a ``token``-scheme binding for the GitHub
    API host (``api.*``) and injects ``GH_TOKEN`` / ``GITHUB_TOKEN`` so the
    GitHub CLI authenticates through the egress MITM proxy. ``gh`` is a Go
    binary, and Go on macOS verifies TLS against the system keychain via
    Security.framework -- it ignores ``SSL_CERT_FILE`` / ``SSL_CERT_DIR``,
    which is exactly how the egress proxy publishes its MITM CA to sandboxed
    tools. ``gh`` therefore rejects the proxy's forged certificate and every
    ``gh`` call fails with ``"certificate is not trusted"``. Since
    ``darwin_seatbelt`` is macOS-only, the combination can never succeed, so we
    reject it at parse time instead of surfacing an opaque runtime TLS error.

    The ``token`` scheme is emitted only by ``gh_basic`` (see
    :func:`_normalize_gh_basic`); keying on the scheme rather than re-deriving
    the original ``type`` keeps this check independent of how the presets
    normalize into bindings.

    ``databricks_cli`` fails on macOS for the same reason — the ``databricks``
    CLI is also a Go binary — so it is rejected here too.

    :param credential_proxy: Parsed credential-proxy spec, or ``None`` when the
        ``credential_proxy:`` field is absent.
    :param sandbox_type: Resolved sandbox backend, e.g. ``"darwin_seatbelt"``
        (macOS) or ``"linux_bwrap"`` (Linux).
    :returns: A human-readable rejection message when a ``gh_basic`` (i.e. a
        ``token``-scheme) binding or a ``databricks_cli`` policy is configured
        on ``darwin_seatbelt``, else ``None``.
    """
    if credential_proxy is None or sandbox_type != "darwin_seatbelt":
        return None
    if credential_proxy.databricks is not None:
        return (
            "os_env.sandbox.credential_proxy type 'databricks_cli' does not work "
            "on macOS (sandbox.type=darwin_seatbelt). The 'databricks' CLI is a Go "
            "binary, and Go on macOS verifies TLS against the system keychain "
            "(Security.framework) and ignores SSL_CERT_FILE -- the environment "
            "variable the egress MITM proxy uses to publish its CA to sandboxed "
            "tools. Every 'databricks' call would fail with 'certificate is not "
            "trusted'. Use sandbox.type=linux_bwrap (Go honors SSL_CERT_FILE on "
            "Linux)."
        )
    if not any(entry.scheme == "token" for entry in credential_proxy.entries):
        return None
    return (
        "os_env.sandbox.credential_proxy type 'gh_basic' does not work on macOS "
        "(sandbox.type=darwin_seatbelt). 'gh_basic' wires the GitHub CLI 'gh', "
        "which is a Go binary, and Go on macOS verifies TLS against the system "
        "keychain (Security.framework) and ignores SSL_CERT_FILE -- the "
        "environment variable the egress MITM proxy uses to publish its CA to "
        "sandboxed tools. 'gh' therefore rejects the proxy's certificate and "
        "every 'gh' call fails with 'certificate is not trusted'. Use "
        "sandbox.type=linux_bwrap (Go honors SSL_CERT_FILE on Linux), or use "
        "the 'https_bearer' / 'https_basic' primitives with a non-Go client "
        "(curl / python / node) that trusts the proxy CA on macOS."
    )


def _normalize_https_bearer(
    model: _CredentialProxyItemModel,
    *,
    source: CredentialSourceSpec,
    index: int,
) -> list[CredentialProxyEntry]:
    """
    Normalize an ``https_bearer`` entry into per-host Bearer bindings.

    The default is swap-on-access: a tool makes its request with no
    ``Authorization`` header and the proxy injects ``Bearer <real>`` for
    the bound host. The optional ``env`` field is an opt-in shim for
    clients that won't issue a request without a local credential — when
    present, the synthetic placeholder is injected into that env var.

    :param model: The validated ``https_bearer`` entry; carries
        ``target``/``targets`` and an optional ``env`` (the sandbox env
        var that receives the synthetic placeholder).
    :param source: Parsed credential source shared by every host binding.
    :param index: Entry index for error messages.
    :returns: One :class:`CredentialProxyEntry` per declared host, each
        wiring ``Authorization: Bearer <real>`` upstream.
    :raises OmnigentError: If a host fails DNS-safety validation.
    """
    inject_env = [model.env] if model.env is not None else []
    return [
        CredentialProxyEntry(
            host=host,
            scheme="bearer",
            source=source,
            inject_env=inject_env,
        )
        for host in _resolve_credential_hosts(model, index=index)
    ]


def _normalize_https_basic(
    model: _CredentialProxyItemModel,
    *,
    source: CredentialSourceSpec,
    index: int,
) -> list[CredentialProxyEntry]:
    """
    Normalize an ``https_basic`` entry into per-host Basic bindings.

    Like ``https_bearer`` this defaults to swap-on-access; ``env`` is an
    optional opt-in injection shim.

    :param model: The validated ``https_basic`` entry; carries
        ``target``/``targets`` with optional ``env`` and optional
        ``username`` (defaults to ``x-access-token``).
    :param source: Parsed credential source shared by every host binding.
    :param index: Entry index for error messages.
    :returns: One :class:`CredentialProxyEntry` per declared host, each
        wiring ``Authorization: Basic b64(username:<real>)`` upstream.
    :raises OmnigentError: If a host fails DNS-safety validation.
    """
    inject_env = [model.env] if model.env is not None else []
    username = model.username or DEFAULT_BASIC_USERNAME
    return [
        CredentialProxyEntry(
            host=host,
            scheme="basic",
            source=source,
            username=username,
            inject_env=inject_env,
        )
        for host in _resolve_credential_hosts(model, index=index)
    ]


def _normalize_git_https(
    model: _CredentialProxyItemModel,
    *,
    source: CredentialSourceSpec,
    index: int,
) -> list[CredentialProxyEntry]:
    """
    Normalize a ``git_https`` entry into per-host Basic bindings.

    Git over HTTPS works purely via swap-on-access: git fires its
    unauthenticated request and the proxy injects ``Basic
    b64(username:<real>)`` for the bound host before it leaves. No env
    var, no in-sandbox git credential helper, nothing credential-shaped
    in the sandbox. (It is the ``https_basic`` primitive with a git-
    friendly default username and no ``env`` shim.)

    :param model: The validated ``git_https`` entry; carries
        ``target``/``targets`` with optional ``username`` (defaults to
        ``x-access-token``).
    :param source: Parsed credential source shared by every host binding.
    :param index: Entry index for error messages.
    :returns: One :class:`CredentialProxyEntry` per declared host (Basic
        upstream, swap-on-access).
    :raises OmnigentError: If a host fails DNS-safety validation.
    """
    username = model.username or DEFAULT_BASIC_USERNAME
    return [
        CredentialProxyEntry(
            host=host,
            scheme="basic",
            source=source,
            username=username,
        )
        for host in _resolve_credential_hosts(model, index=index)
    ]


def _normalize_gh_basic(
    model: _CredentialProxyItemModel,
    *,
    source: CredentialSourceSpec,
    index: int,
) -> list[CredentialProxyEntry]:
    """
    Normalize a ``gh_basic`` entry into git + API credential bindings.

    The git host (anything not prefixed ``api.``) authenticates via
    swap-on-access (Basic), exactly like ``git_https``. The API host
    (prefixed ``api.``, e.g. ``api.github.com``) keeps ``GH_TOKEN`` /
    ``GITHUB_TOKEN`` injection (the ``token`` scheme): ``gh`` refuses to
    issue an API request unless it sees a token locally, so the synthetic
    placeholder is injected to make it emit a request the proxy can swap.

    :param model: The validated ``gh_basic`` entry; ``target``/``targets``
        are optional and default to ``github.com`` + ``api.github.com``.
    :param source: Parsed credential source shared by both bindings.
    :param index: Entry index for error messages.
    :returns: One or two :class:`CredentialProxyEntry` bindings.
    :raises OmnigentError: If an explicit host fails DNS-safety validation.
    """
    if model.target is not None or model.targets is not None:
        hosts = _resolve_credential_hosts(model, index=index)
    else:
        hosts = list(_GH_BASIC_DEFAULT_TARGETS)
    entries: list[CredentialProxyEntry] = []
    for host in hosts:
        if host.startswith("api."):
            entries.append(
                CredentialProxyEntry(
                    host=host,
                    scheme="token",
                    source=source,
                    inject_env=list(_GH_TOKEN_ENV_VARS),
                )
            )
        else:
            entries.append(
                CredentialProxyEntry(
                    host=host,
                    scheme="basic",
                    source=source,
                    username=DEFAULT_BASIC_USERNAME,
                )
            )
    return entries


def _resolve_credential_hosts(model: _CredentialProxyItemModel, *, index: int) -> list[str]:
    """
    Resolve a validated entry's ``target`` / ``targets`` into bound hosts.

    Cardinality (exactly one of ``target`` / ``targets`` for the
    ``https_*`` / ``git_https`` types; at most one for ``gh_basic``) is
    already enforced by :class:`_CredentialProxyItemModel`; this only
    splits each ``host`` / ``host/path`` value and validates the host
    against the DNS grammar. Only the host component binds the credential
    — path scoping is enforced by ``egress_rules``.

    :param model: The validated entry model. Exactly one of ``target`` /
        ``targets`` is set when this is called.
    :param index: Entry index for error messages.
    :returns: De-duplicated, order-preserving list of lower-cased hosts.
    :raises OmnigentError: If a host fails DNS-safety validation.
    """
    if model.target is not None:
        raw_targets = [model.target]
        field_paths = [f"os_env.sandbox.credential_proxy[{index}].target"]
    else:
        # The model validator guarantees ``targets`` is a non-empty list
        # whenever ``target`` is absent for the types that reach here.
        assert model.targets is not None
        raw_targets = model.targets
        field_paths = [
            f"os_env.sandbox.credential_proxy[{index}].targets[{j}]"
            for j in range(len(model.targets))
        ]
    hosts: list[str] = []
    for raw_target, field_path in zip(raw_targets, field_paths, strict=True):
        host = _parse_credential_proxy_host(raw_target, field_path=field_path)
        if host not in hosts:
            hosts.append(host)
    return hosts


def _parse_credential_proxy_host(raw: str, *, field_path: str) -> str:
    """
    Parse one ``host`` or ``host/path`` target into a validated host.

    :param raw: Raw target value, e.g. ``"github.com/org/repo.git"`` or
        ``"api.github.com"``.
    :param field_path: Human-readable path for parse errors.
    :returns: The lower-cased host component.
    :raises OmnigentError: If the value is empty or the host contains
        characters outside the DNS grammar ``[A-Za-z0-9.-]`` (wildcards
        included — credentials bind to an exact host).
    """
    from omnigent.inner.egress.rules import is_dns_safe_host

    if not raw.strip():
        raise OmnigentError(
            f"{field_path} must be a non-empty string (host or host/path), got {raw!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    host = raw.strip().split("/", 1)[0].lower()
    if not is_dns_safe_host(host):
        raise OmnigentError(
            f"{field_path} host {host!r} must be an exact DNS hostname "
            "(letters/digits/dot/hyphen, no wildcards)",
            code=ErrorCode.INVALID_INPUT,
        )
    return host


def _parse_credential_proxy_host_port(
    raw: str, *, field_path: str, default_port: int = 443
) -> tuple[str, int]:
    """Parse one ``host[:port][/path]`` target into a validated ``(host, port)``."""
    from omnigent.inner.egress.rules import is_dns_safe_host

    stripped = raw.strip()
    if not stripped:
        raise OmnigentError(
            f"{field_path} must be a non-empty string (host[:port]), got {raw!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    authority = stripped.split("/", 1)[0]
    port = default_port
    if ":" in authority:
        host_part, port_str = authority.split(":", 1)
        if not port_str or not port_str.isascii() or not port_str.isdigit():
            raise OmnigentError(
                f"{field_path} has invalid port {port_str!r} in {raw!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        port = int(port_str)
        if not 1 <= port <= 65535:
            raise OmnigentError(
                f"{field_path} port {port} must be between 1 and 65535",
                code=ErrorCode.INVALID_INPUT,
            )
    else:
        host_part = authority
    host = host_part.lower()
    if not is_dns_safe_host(host):
        raise OmnigentError(
            f"{field_path} host {host!r} must be an exact DNS hostname "
            "(letters/digits/dot/hyphen, no wildcards)",
            code=ErrorCode.INVALID_INPUT,
        )
    return host, port


def _normalize_mtls(model: _CredentialProxyItemModel, *, index: int) -> list[MtlsCredentialEntry]:
    """Normalize a validated ``mtls`` entry into per-``(host, port)`` bindings."""
    label = f"os_env.sandbox.credential_proxy[{index}]"
    allowed_cidrs = parse_allowed_cidrs(model.allowed_cidrs, label=label)
    if model.target is not None:
        raw_targets = [(model.target, f"{label}.target")]
    else:
        assert model.targets is not None
        raw_targets = [
            (target, f"{label}.targets[{target_index}]")
            for target_index, target in enumerate(model.targets)
        ]

    seen: set[tuple[str, int]] = set()
    entries: list[MtlsCredentialEntry] = []
    for raw_target, field_path in raw_targets:
        host, port = _parse_credential_proxy_host_port(raw_target, field_path=field_path)
        if (host, port) in seen:
            continue
        seen.add((host, port))
        entries.append(
            MtlsCredentialEntry(
                host=host,
                port=port,
                cert_file=model.cert_file.strip() if model.cert_file is not None else None,
                key_file=model.key_file.strip() if model.key_file is not None else None,
                ca_file=model.ca_file.strip() if model.ca_file is not None else None,
                allowed_cidrs=allowed_cidrs,
                identity=model.identity,
            )
        )
    return entries


def _parse_compaction(
    raw: dict[str, object] | None,
) -> CompactionConfig | None:
    """
    Parse the ``compaction:`` block from config.yaml into a
    :class:`CompactionConfig`.

    :param raw: The raw ``compaction:`` mapping from config.yaml, or
        ``None`` if the block was absent. Example:
        ``{"trigger_threshold": 0.8, "recent_window": 5}``.
    :returns: A populated :class:`CompactionConfig`, or ``None`` when
        the ``compaction:`` block is absent.
    """
    if raw is None:
        return None
    return CompactionConfig(
        trigger_threshold=_parse_float_field(
            raw.get("trigger_threshold", 0.8),
            "compaction.trigger_threshold",
        ),
        recent_window=_parse_int_field(
            raw.get("recent_window", 5),
            "compaction.recent_window",
        ),
    )


def _read_contained_file(root: Path, value: str) -> str | None:
    """
    Read a bundle-relative file named by *value*, only if it stays in *root*.

    The instruction-file reference comes from a spec field (``instructions:``
    or ``prompt:``) or automatic context-file discovery in a bundle that may
    be attacker-controlled. Resolving symlinks and ``..`` and confirming the
    target is contained in *root* prevents a crafted spec
    (e.g. ``instructions: ../../etc/passwd``) from reading files
    outside the bundle on the runner. A non-contained or non-existent path
    returns ``None`` so an explicit reference falls back to literal instruction
    text, while automatic discovery skips it and tries the next context file.

    :param root: The bundle root directory the value is anchored to,
        e.g. ``Path("/tmp/agent-bundle")``.
    :param value: The single-line ``instructions:`` value, e.g.
        ``"prompts/system.md"``.
    :returns: The file contents if *value* names a file contained within
        *root*, else ``None``.
    :raises UnicodeDecodeError: If a contained instruction file cannot be decoded.
    """
    try:
        root_prefix = containment_prefix(os.path.realpath(root))
        resolved = os.path.realpath(root / value)
    except (OSError, ValueError):
        return None
    try:
        if resolved.startswith(root_prefix) and not has_unresolved_symlink(resolved):
            candidate = Path(resolved)
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8")
    except OSError:
        pass
    return None


def _resolve_instructions(root: Path, raw_value: object) -> str | None:
    """
    Resolve the instructions for an agent image.

    - If ``instructions`` is set in config.yaml and the value is
      a path to an existing file contained in *root*, read that file.
    - If ``instructions`` is set but is not a file path, treat
      the value as inline text.
    - If ``instructions`` is not set, scan ``_CONTEXT_FILE_PRIORITY``
      and return the first file contained in *root* (first-wins, no merge).

    :param root: Path to the agent image directory.
    :param raw_value: The raw ``instructions`` value from
        config.yaml, or ``None`` if the key was absent. May be
        a relative file path (e.g. ``"prompts/system.md"``) or
        inline text.
    :returns: The resolved instruction text, or ``None`` if no
        instructions are available.
    """
    if raw_value is not None:
        text = str(raw_value)
        # Only attempt file lookup for short single-line values
        # that look like filenames (multiline text can't be a path).
        if "\n" not in text:
            contained = _read_contained_file(root, text)
            if contained is not None:
                return contained
        return text
    # Default: first-wins scan across known context files.
    for filename in _CONTEXT_FILE_PRIORITY:
        contained = _read_contained_file(root, filename)
        if contained is not None:
            return contained
    return None


def _parse_share_policy(raw: object) -> SharePolicy:
    """
    Parse the top-level YAML ``agent_session_sharing:`` field into a
    :class:`SharePolicy`.

    This flag is the sole enabler of the ``sys_session_share`` tool
    (independent of ``spawn`` / ``tools.agents``). Sharing mutates
    access control, so it is off by default and an unrecognized value
    fails loud rather than silently disabling the feature.

    Supported YAML shapes:

    - field omitted / ``null`` → :attr:`SharePolicy.NONE` (default;
      tool not registered).
    - ``"none"`` / ``"non-public"`` / ``"public"`` → the matching
      :class:`SharePolicy` member.

    :param raw: The raw YAML value (already parsed). ``None`` or one
        of the three policy strings, e.g. ``"non-public"``.
    :returns: The resolved :class:`SharePolicy`.
    :raises OmnigentError: When the value is neither ``None`` nor one
        of the recognized policy strings (e.g. a boolean, a typo like
        ``"private"``, or a non-string).
    """
    if raw is None:
        return SharePolicy.NONE
    try:
        return SharePolicy(raw)
    except ValueError:
        valid = ", ".join(repr(p.value) for p in SharePolicy)
        raise OmnigentError(
            f"top-level agent_session_sharing: must be one of {valid}; got {raw!r}",
            code=ErrorCode.INVALID_INPUT,
        ) from None


def _parse_skills_filter(raw: object) -> str | list[str]:
    """
    Parse the top-level YAML ``skills:`` field into a host-skill
    filter string or list of names.

    Distinct from the bundle-side ``skills/<dir>/SKILL.md`` files
    discovered by :func:`_discover_skills` — that's the agent's own
    bundled skills, always loaded. This filter only controls
    HOST-scope skills that the harness picks up from the user's
    machine (``~/.claude/skills/`` and ancestor ``.claude/skills/``
    dirs of the cwd, when running with the Claude SDK harness).

    Supported YAML shapes:

    - field omitted / ``null`` / ``"all"`` → returns ``"all"``;
      every host skill is loaded. Default.
    - ``"none"`` or ``[]`` → returns ``"none"``; no host skills,
      hermetic against the user's local skill library.
    - ``[<name>, ...]`` → returns the list as-is; only the named
      skills are exposed.

    :param raw: The raw YAML value (already parsed). One of
        ``None``, a string, or a list.
    :returns: ``"all"``, ``"none"``, or a non-empty ``list[str]``.
    :raises OmnigentError: When the value isn't one of the
        supported shapes (e.g. boolean, dict, integer), or list
        items are non-strings, or a string isn't ``"all"`` or
        ``"none"``.
    """
    if raw is None:
        return "all"
    if isinstance(raw, str):
        if raw not in ("all", "none"):
            raise OmnigentError(
                f'top-level skills: must be "all", "none", or a list of '
                f"skill names; got string {raw!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        return raw
    if isinstance(raw, list):
        if len(raw) == 0:
            # Explicit empty list reads as "no host skills" — same as "none".
            return "none"
        names: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                raise OmnigentError(
                    f"top-level skills: list items must be strings; "
                    f"got {type(item).__name__} {item!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            names.append(item)
        return names
    raise OmnigentError(
        f'top-level skills: must be "all", "none", or a list of skill '
        f"names; got {type(raw).__name__}",
        code=ErrorCode.INVALID_INPUT,
    )


def discover_host_skills(
    agent_root: Path,
    skills_filter: str | list[str],
) -> list[SkillSpec]:
    """
    Discover host-scope skills from ``.claude/skills/`` and
    ``.agents/skills/`` directories walking up from *agent_root*,
    plus the user's global ``~/.claude/skills/``.

    Not called by :func:`parse` — host-scope skills are a REPL
    concern, not a spec concern. Callers (e.g. ``chat.py``) merge
    the result into ``spec.skills`` before passing to
    ``run_repl``.

    :param agent_root: The agent bundle's root directory.
    :param skills_filter: The parsed ``skills:`` filter from the
        agent spec. ``"none"`` suppresses all host skills;
        ``"all"`` loads everything; a list of names loads only
        those.
    :returns: Deduplicated list of :class:`SkillSpec` objects.
        Later directories (closer to /) lose on name collision
        with earlier ones (closer to agent_root).
    """
    if skills_filter == "none":
        return []

    seen_names: set[str] = set()
    skills: list[SkillSpec] = []
    skipped: list[str] = []
    filter_names: set[str] | None = None
    if isinstance(skills_filter, list):
        filter_names = set(skills_filter)

    def _scan_dir(d: Path) -> None:
        for spec in _discover_skills(d, skipped=skipped):
            if spec.name in seen_names:
                continue
            if filter_names is not None and not skill_matches_names(spec, filter_names):
                continue
            seen_names.add(spec.name)
            skills.append(spec)

    # Walk from agent_root up to filesystem root, scanning
    # .claude/skills/ and .agents/skills/ at each level.
    current = agent_root.resolve()
    while True:
        for dotdir in (".claude", ".agents"):
            candidate = current / dotdir / "skills"
            if candidate.is_dir():
                _scan_dir(candidate)
        parent = current.parent
        if parent == current:
            break
        current = parent

    # Also scan user-global skill directories.
    for dotdir in (".claude", ".agents"):
        home_skills = Path.home() / dotdir / "skills"
        if home_skills.is_dir():
            _scan_dir(home_skills)

    if skipped:
        dest = getattr(sys.stderr, "_original_stderr", sys.stderr)
        n = len(skipped)
        print(
            f"Warning: skipped {n} skill(s) with frontmatter errors:",
            file=dest,
        )
        for detail in skipped:
            print(f"  - {detail}", file=dest)
        print(
            "Fix the YAML frontmatter in the above SKILL.md file(s) to load them.",
            file=dest,
        )

    return skills


# How many grouping levels ``_discover_skills`` descends below ``skills/``:
# ``skills/<namespace>/<skill>/SKILL.md`` is found, deeper nesting is not.
_SKILL_NAMESPACE_MAX_DEPTH = 1


def _discover_skills(
    skills_dir: Path,
    *,
    skipped: list[str] | None = None,
    _depth: int = 0,
) -> list[SkillSpec]:
    """
    Discover and parse all skills under the ``skills/`` directory.

    Each subdirectory containing a ``SKILL.md`` file is parsed via
    :func:`_parse_skill`. A subdirectory without one is a namespace
    folder and is scanned one level deeper, so
    ``skills/<namespace>/<skill>/SKILL.md`` is discovered too.

    :param skills_dir: Path to the ``skills/`` directory, e.g.
        ``root / "skills"``.
    :param skipped: When not ``None``, enables lenient mode: YAML
        parse errors and missing-frontmatter errors are caught
        per-file, a human-readable message is appended to this
        list, and the skill is skipped instead of aborting.
        Pass ``None`` (the default) to fail loud on the first
        error — used for bundled skills that the agent author
        controls.
    Namespace folders only group skills; they do not alter the skill name
    declared in ``SKILL.md``.

    :returns: Parsed :class:`SkillSpec` objects in deterministic path order.
        Returns an empty list if *skills_dir* does not exist.
    """
    if not skills_dir.is_dir():
        return []
    try:
        entries = sorted(skills_dir.iterdir())
    except OSError as exc:
        # Lenient mode (a skipped list was passed, e.g. host/plugin menu
        # discovery): an unreadable skills dir must not 500 the caller —
        # log and yield nothing. Strict mode (bundle parse) re-raises.
        if skipped is None:
            raise
        _log.warning("Skipping unreadable skills dir %s: %s", skills_dir, exc)
        skipped.append(f"{skills_dir}: {exc}")
        return []
    skills: list[SkillSpec] = []
    for skill_dir in entries:
        if not skill_dir.is_dir() or skill_dir.name.startswith("."):
            continue
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.exists():
            # Namespace folder: group skills one level deeper.
            if _depth < _SKILL_NAMESPACE_MAX_DEPTH:
                skills.extend(_discover_skills(skill_dir, skipped=skipped, _depth=_depth + 1))
            continue
        try:
            skill = _parse_skill(skill_md)
        except (OmnigentError, yaml.YAMLError) as exc:
            if skipped is None:
                raise
            msg = f"{skill_md}: {exc}"
            _log.warning("Skipping skill with bad frontmatter: %s", msg)
            skipped.append(msg)
            continue
        skills.append(skill)
    return skills


# Quoted string spellings treated as boolean false. PyYAML already parses the
# *bare* YAML 1.1 false words (``false``/``False``/``no``/``off``) to a real
# ``bool``, caught by the ``raw is False`` branch below; this set only catches
# the *quoted* forms (e.g. ``user-invocable: "no"``) that arrive as ``str``.
_FALSEY_STRINGS = frozenset({"false", "no", "off", "0"})


def _falsey_flag(raw: object) -> bool:
    """
    Return whether a YAML frontmatter flag reads as boolean ``false``.

    Accepts a genuine YAML bool (``raw is False`` — which already covers
    the bare words ``false``/``no``/``off`` that PyYAML parses to a
    ``bool``) and the quoted string spellings in :data:`_FALSEY_STRINGS`
    (case-insensitive, surrounding whitespace ignored) — YAML keeps a
    quoted value as a ``str``, so the string branch is the one that
    silently regresses without a test. Every other value (absent ⇒
    caller's default, ``true``, other strings, ``0`` as int) is not
    falsey.

    :param raw: The raw frontmatter value, e.g. ``False``, ``"no"``,
        or ``True``.
    :returns: ``True`` only when *raw* means boolean false.
    """
    if raw is False:
        return True
    return isinstance(raw, str) and raw.strip().lower() in _FALSEY_STRINGS


# The only line recovery rewrites: a top-level ``description:`` whose value
# starts on the same line. Every other key keeps strict YAML semantics, so a
# setting like ``user-invocable: false: internal only`` still fails loudly
# instead of being read as a truthy string.
_FRONTMATTER_DESCRIPTION_RE = re.compile(r"\Adescription:[ \t]+(?P<value>\S.*)\Z")

# An indented ``key: value`` line is a mis-indented setting, not prose. Folding
# it into the description would drop the setting it declares.
_KEY_SHAPED_LINE_RE = re.compile(r"\A[ \t]+[A-Za-z0-9_.-]+:([ \t].*)?\Z")

# Value openers that mean YAML structure (flow collection, block scalar, anchor,
# alias, tag) or an already-quoted scalar. Quoting these would change what the
# frontmatter says, so they are left for the strict parse to accept or reject.
_YAML_VALUE_INDICATORS = ("'", '"', "[", "{", "|", ">", "&", "*", "!", "?", "%", "@", "`")


def _quote_description_with_colon(frontmatter_str: str) -> str:
    """
    Quote a plain ``description:`` scalar whose value carries a ``": "``.

    Skill authors write prose in ``description:`` and prose contains colons,
    which YAML reads as a nested mapping and rejects. Claude Code accepts those
    files, so rejecting them drops a skill the user has installed. Rewriting
    only that one line and re-parsing keeps every other malformed frontmatter
    loud: no other key is touched, a value opening a flow collection, block
    scalar, or quote is left alone, and so is one carrying a `` #`` comment,
    since quoting any of those would change what the frontmatter says rather
    than recover it.

    :param frontmatter_str: Raw frontmatter block, e.g.
        ``"name: x\ndescription: does y: and z\n"``.
    :returns: The block with a colon-bearing description double-quoted.
    """
    lines = frontmatter_str.split("\n")
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        match = _FRONTMATTER_DESCRIPTION_RE.match(line)
        value = match.group("value").rstrip() if match else ""
        if (
            match is None
            or value.startswith(_YAML_VALUE_INDICATORS)
            or " #" in value
            or (": " not in value and not value.endswith(":"))
        ):
            out.append(line)
            continue
        # A plain scalar folds its indented continuation lines into one value
        # with single spaces, so absorb a wrapped description. A key-shaped
        # line ends the run: it is left in place for the re-parse to reject.
        while (
            index < len(lines)
            and lines[index][:1] in (" ", "\t")
            and lines[index].strip()
            and not _KEY_SHAPED_LINE_RE.match(lines[index])
        ):
            value = f"{value} {lines[index].strip()}"
            index += 1
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        out.append(f'description: "{escaped}"')
    return "\n".join(out)


def skill_matches_names(spec: SkillSpec, names: Collection[str]) -> bool:
    """
    Whether a configured ``skills:`` name list selects *spec*.

    Lists written before skills were invoked by directory may name a skill
    by its frontmatter ``name``, so that label is accepted as an alias.

    :param spec: Parsed skill, e.g. directory ``review`` labelled ``code-review``.
    :param names: Configured names, e.g. ``["code-review"]``.
    :returns: ``True`` when the list names the skill's command or its label.
    """
    return spec.name in names or (spec.display_name is not None and spec.display_name in names)


def _is_valid_bundled_skill_name(name: str) -> bool:
    """Whether *name* passes the bundled-skill name validation."""
    return bool(_SKILL_NAME_PATTERN.match(name)) and len(name) <= _SKILL_NAME_MAX_LEN


def _with_legacy_skill_names(skills: list[SkillSpec]) -> list[SkillSpec]:
    """
    Keep the frontmatter name of bundled skills whose directory is not a valid name.

    Bundles were validated on the frontmatter ``name`` before skills were
    invoked by directory, so ``skills/Code_Review/`` named ``code-review``
    still loads, as ``code-review``.

    :param skills: Bundled skills as parsed from ``<bundle>/skills/``.
    :returns: The same skills, with the frontmatter name as the command
        where only it is valid.
    """
    return [
        replace(skill, name=skill.display_name, display_name=None)
        if skill.display_name is not None
        and not _is_valid_bundled_skill_name(skill.name)
        and _is_valid_bundled_skill_name(skill.display_name)
        else skill
        for skill in skills
    ]


def _parse_skill(skill_md: Path) -> SkillSpec:
    """
    Parse a single ``SKILL.md`` file into a :class:`SkillSpec`.

    The file must begin with YAML frontmatter delimited by ``---``
    lines, containing at least ``name`` and ``description`` keys.
    The skill's directory name becomes :attr:`SkillSpec.name` (the
    invocation identifier); a frontmatter ``name`` that differs from it
    becomes :attr:`SkillSpec.display_name`.

    :param skill_md: Path to the ``SKILL.md`` file, e.g.
        ``skills/code-review/SKILL.md``.
    :returns: A populated :class:`SkillSpec`.
    :raises OmnigentError: If the file cannot be read, or the
        frontmatter is missing, malformed, or lacks required fields.
        All failure modes funnel through a single exception type so
        the tolerant scanner in :func:`_discover_skills` (when
        ``strict=False``) can catch them uniformly.
    """
    try:
        text = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        # UnicodeDecodeError (a non-UTF-8 SKILL.md) is a ValueError, not an
        # OSError — funnel it through OmnigentError too so the lenient
        # scanner in _discover_skills and the per-skill guards in the menu
        # providers catch it and skip the file instead of 500-ing the menu.
        raise OmnigentError(
            f"SKILL.md could not be read: {skill_md} "
            f"({type(exc).__name__}, errno={getattr(exc, 'errno', None)})",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    match = _FRONTMATTER_RE.match(text)
    if not match:
        raise OmnigentError(
            f"SKILL.md missing YAML frontmatter: {skill_md}",
            code=ErrorCode.INVALID_INPUT,
        )
    frontmatter_str, content = match.groups()
    try:
        frontmatter = yaml_load.load(frontmatter_str)
    except yaml.YAMLError as exc:
        # Retry prose containing colons; diagnostics must not include file contents.
        try:
            frontmatter = yaml_load.load(_quote_description_with_colon(frontmatter_str))
        except yaml.YAMLError:
            raise OmnigentError(
                f"SKILL.md has invalid YAML frontmatter: {skill_md} ({type(exc).__name__})",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
    if not isinstance(frontmatter, dict):
        raise OmnigentError(
            f"SKILL.md frontmatter must be a YAML mapping: {skill_md}",
            code=ErrorCode.INVALID_INPUT,
        )
    name = frontmatter.get("name")
    if name is None:
        raise OmnigentError(
            f"SKILL.md frontmatter missing required field 'name': {skill_md}",
            code=ErrorCode.INVALID_INPUT,
        )
    description = frontmatter.get("description")
    if description is None:
        raise OmnigentError(
            f"SKILL.md frontmatter missing required field 'description': {skill_md}",
            code=ErrorCode.INVALID_INPUT,
        )
    # ``user-invocable: false`` marks an internal orchestration skill that
    # the user should not invoke directly; absent/true ⇒ invocable.
    user_invocable = not _falsey_flag(frontmatter.get("user-invocable", True))
    label = str(name)
    return SkillSpec(
        name=skill_md.parent.name,
        description=str(description),
        content=content.strip(),
        skill_dir=skill_md.parent,
        user_invocable=user_invocable,
        display_name=label if label != skill_md.parent.name else None,
    )


def expand_env_vars(
    mapping: dict[str, str],
) -> dict[str, str]:
    """
    Expand ``${VAR}`` and ``$VAR`` references in dict values
    against the current process environment.

    Raises :class:`OmnigentError` if any value still contains an
    unresolved ``$VAR`` or ``${VAR}`` reference after expansion.
    This catches typos and missing environment variables at parse
    time rather than silently passing literal ``${MISSING}`` to
    MCP servers or LLM clients.

    :param mapping: A string-to-string dict, e.g.
        ``{"TOKEN": "${GITHUB_TOKEN}"}``.
    :returns: A new dict with expanded values.
    :raises OmnigentError: If a value contains an unresolved
        environment variable reference after expansion.
    """
    result: dict[str, str] = {}
    for key, value in mapping.items():
        expanded = os.path.expandvars(value)
        check_unresolved_env_vars(key, expanded)
        result[key] = expanded
    return result


# Matches $VAR or ${VAR} patterns that survived expansion.
# Excludes $$ (escaped dollar sign).
_UNRESOLVED_VAR_RE = re.compile(r"\$\{[^}]+\}|\$[A-Za-z_][A-Za-z0-9_]*")


def check_unresolved_env_vars(key: str, value: str) -> None:
    """
    Raise if *value* contains unresolved environment variable
    references.

    Called after :func:`os.path.expandvars` to catch variables
    that were not set in the environment. Without this check,
    ``os.path.expandvars`` silently passes through the literal
    ``${VAR}`` string, which causes hard-to-debug failures
    downstream (e.g. an MCP server receiving ``$GITHUB_TOKEN``
    as a literal auth token).

    :param key: The dict key (for error messages), e.g.
        ``"GITHUB_TOKEN"``.
    :param value: The expanded value to check, e.g.
        ``"Bearer ${MISSING}"``.
    :raises OmnigentError: If *value* contains an unresolved
        ``$VAR`` or ``${VAR}`` reference.
    """
    match = _UNRESOLVED_VAR_RE.search(value)
    if match is not None:
        raise OmnigentError(
            f"Unresolved environment variable {match.group()!r} "
            f"in config key {key!r}. Set the variable in the "
            f"environment or remove the reference.",
            code=ErrorCode.INVALID_INPUT,
        )


_TOOLS_CONFIG_KEYS = frozenset({"agents", "builtins", "timeout", "retry", "sandbox"})


def _url_authority_references_env(url: str) -> bool:
    """
    Whether an unexpanded MCP URL takes any of its origin from a ``${VAR}``.

    The origin is the scheme and the ``host[:port]`` after any userinfo. A URL
    with no ``://`` (``${MCP_URL}``) is all origin.

    :param url: URL as written, e.g. ``"https://${MCP_HOST}/sse"``.
    :returns: ``True`` when the origin contains ``$``.
    """
    if "://" not in url:
        return "$" in url
    scheme, _, rest = url.partition("://")
    host_port = re.split(r"[/?#]", rest, maxsplit=1)[0].rpartition("@")[2]
    return "$" in scheme or "$" in host_port


def _url_origin_parts(url: str) -> tuple[str, str | None, int | None]:
    """
    The scheme, hostname and port a URL resolves to.

    :param url: URL, e.g. ``"https://mcp.example.com:8443/sse"``.
    :returns: E.g. ``("https", "mcp.example.com", 8443)``.
    :raises ValueError: If the URL or its port cannot be parsed.
    """
    parts = urlsplit(url)
    return parts.scheme.lower(), parts.hostname, parts.port


def _expand_mcp_url(url: str, *, expand_env: bool) -> tuple[str, bool]:
    """
    Expand an MCP URL and say whether its origin may come from the server environment.

    A ``${VAR}`` outside the origin can still move it once expanded, e.g.
    ``https://${TOKEN}@mcp.example.com/sse`` with a token holding ``/`` makes the
    host part of the token. So the origin also counts as from env when expansion
    changes its scheme, host or port, or when either form fails to parse.

    :param url: URL as written, e.g. ``"https://${MCP_HOST}/sse"``.
    :param expand_env: Whether to expand ``${VAR}`` against the server environment.
    :returns: The (expanded) URL and whether summaries must hide its origin.
    """
    if not expand_env:
        return url, False
    expanded = expand_env_vars({"url": url})["url"]
    if _url_authority_references_env(url):
        return expanded, True
    try:
        return expanded, _url_origin_parts(url) != _url_origin_parts(expanded)
    except ValueError:
        return expanded, True


def _parse_inline_mcp_servers(
    raw_tools: object,
    *,
    expand_env: bool = True,
) -> list[MCPServerConfig]:
    """
    Extract inline ``type: mcp`` entries from the top-level
    ``tools:`` block of config.yaml.

    The inline MCP format uses the YAML mapping key as the server
    name and derives the transport from the fields present:

    .. code-block:: yaml

        tools:
          github:
            type: mcp
            command: npx
            args: ["-y", "@modelcontextprotocol/server-github"]
          search:
            type: mcp
            url: https://mcp.example.com/sse
            headers:
              Authorization: "Bearer ${MCP_TOKEN}"

    ``type: mcp`` entries are those whose value is a dict containing
    ``type: mcp``. Standard :class:`ToolsConfig` keys (``agents``,
    ``builtins``, ``timeout``, ``retry``, ``sandbox``) are skipped
    even when they appear as dict values.

    Transport is inferred: ``command`` present → ``"stdio"``,
    ``url`` present → ``"http"``. Entries where neither is present
    (e.g. ``databricks_server``-only Databricks MCPs) are skipped —
    they don't have a local spawn or SSE endpoint to display.

    :param raw_tools: The raw value of the top-level ``tools:`` key
        in config.yaml. ``None`` or a non-dict value returns an empty
        list without raising.
    :param expand_env: Whether to expand ``${VAR}`` references in
        ``url``, ``headers`` and ``env`` values. ``True`` (default)
        for deploy/runtime; ``False`` for scaffolding/validation.
    :returns: A list of :class:`MCPServerConfig` objects, one per
        inline MCP entry, in YAML key order.
    """
    if not isinstance(raw_tools, dict):
        return []
    servers: list[MCPServerConfig] = []
    for key, val in raw_tools.items():
        if key in _TOOLS_CONFIG_KEYS:
            continue
        if not isinstance(val, dict):
            continue
        if str(val.get("type", "")) != "mcp":
            continue
        name = str(key)
        if val.get("transport") == "registry":
            servers.append(_parse_registry_mcp_server(name, val, "inline MCP server"))
            continue
        command = val.get("command")
        url = val.get("url")
        if command is not None:
            transport: Literal["http", "stdio"] = "stdio"
        elif url is not None:
            transport = "http"
        else:
            # Managed server or unknown shape — no local
            # endpoint to display; skip.
            continue
        raw_args = val.get("args", [])
        args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
        raw_headers = val.get("headers", {})
        if raw_headers and not isinstance(raw_headers, dict):
            raise OmnigentError(
                f"Inline MCP server {name!r} 'headers' must be a mapping",
                code=ErrorCode.INVALID_INPUT,
            )
        headers = expand_env_vars(raw_headers) if expand_env and raw_headers else raw_headers
        url_host_from_env = False
        if url is not None:
            url, url_host_from_env = _expand_mcp_url(str(url), expand_env=expand_env)
        raw_env = val.get("env", {})
        if raw_env and not isinstance(raw_env, dict):
            raise OmnigentError(
                f"Inline MCP server {name!r} 'env' must be a mapping",
                code=ErrorCode.INVALID_INPUT,
            )
        env = expand_env_vars(raw_env) if expand_env and raw_env else raw_env
        # Optional Databricks auth (resolves a bearer token at connection
        # time from ~/.databrickscfg) or generic MCP OAuth (browser
        # sign-in + auto-refresh via the MCP SDK's OAuthClientProvider).
        raw_auth = val.get("auth")
        databricks_profile: str | None = None
        oauth = False
        auth_type = _mcp_auth_type(f"Inline MCP server {name!r}", raw_auth)
        if isinstance(raw_auth, dict):
            if auth_type == "databricks":
                raw_profile = raw_auth.get("profile")
                if raw_profile is None:
                    raise OmnigentError(
                        f"Inline MCP server {name!r} auth type 'databricks' "
                        f"requires a 'profile' field",
                        code=ErrorCode.INVALID_INPUT,
                    )
                databricks_profile = str(raw_profile)
            elif auth_type == "oauth":
                oauth = True
                _validate_mcp_oauth_config(
                    f"Inline MCP server {name!r}",
                    url=url if transport == "http" else None,
                    headers=headers or {},
                    expand_env=expand_env,
                )
        servers.append(
            MCPServerConfig(
                name=name,
                transport=transport,
                # str() guards against non-string YAML scalars (int, bool, etc.)
                description=str(raw_desc)
                if (raw_desc := val.get("description")) is not None
                else None,
                url=url if url is not None else None,
                url_host_from_env=url_host_from_env,
                command=str(command) if command is not None else None,
                args=args,
                headers=headers,
                env=env,
                databricks_profile=databricks_profile,
                oauth=oauth,
                tools=_parse_mcp_tool_allowlist(name, val, "inline MCP server"),
                cwd=str(raw_cwd) if transport == "stdio" and (raw_cwd := val.get("cwd")) else None,
            )
        )
    return servers


def _parse_mcp_tool_allowlist(
    name: object,
    raw: dict[str, object],
    source: object,
) -> list[str] | None:
    """
    Parse the optional per-server ``tools:`` allow-list.

    Only these tool names are exposed to the model; ``None`` exposes
    all. Mirrors ``MCPTool.tools`` and is filtered downstream in
    ``server/mcp_pool.py`` + ``runner/mcp_manager.py``. Shared by the
    inline (``config.yaml``) and sidecar (``tools/mcp/*.yaml``) MCP
    parsers so both forms honour the same allow-list — a restriction
    silently accepted in one form and dropped in the other would fail
    open, granting more tools than the spec asked for.

    :param name: The MCP server's ``name`` field, used in the error
        message.
    :param raw: Parsed YAML mapping for the MCP server.
    :param source: Path (sidecar) or label (inline) identifying the
        YAML source, used in the error message.
    :returns: List of allowed tool names, or ``None`` to expose all.
    :raises OmnigentError: If ``tools`` is present and not a list.
    """
    raw_allow = raw.get("tools")
    if raw_allow is not None and not isinstance(raw_allow, list):
        raise OmnigentError(
            f"MCP server {name!r} 'tools' must be a list of tool names: {source}",
            code=ErrorCode.INVALID_INPUT,
        )
    return [str(t) for t in raw_allow] if raw_allow else None


def _discover_mcp_servers(
    mcp_dir: Path,
    *,
    expand_env: bool = True,
) -> list[MCPServerConfig]:
    """
    Discover and parse all MCP server configs under
    ``tools/mcp/``.

    Each ``.yaml`` file in the directory is parsed into an
    :class:`MCPServerConfig`.

    :param mcp_dir: Path to the ``tools/mcp/`` directory, e.g.
        ``root / "tools" / "mcp"``.
    :param expand_env: Whether to expand ``${VAR}`` references in
        headers. ``False`` keeps literals as-is.
    :returns: A sorted list of parsed :class:`MCPServerConfig`
        objects. Returns an empty list if *mcp_dir* does not
        exist.
    :raises OmnigentError: If any YAML file is malformed or
        missing required fields (``name``, ``transport``).
    """
    if not mcp_dir.is_dir():
        return []
    servers: list[MCPServerConfig] = []
    for yaml_file in sorted(mcp_dir.glob("*.yaml")):
        raw = yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise OmnigentError(
                f"MCP config must be a YAML mapping: {yaml_file}",
                code=ErrorCode.INVALID_INPUT,
            )
        name = raw.get("name")
        if name is None:
            raise OmnigentError(
                f"MCP config missing required field 'name': {yaml_file}",
                code=ErrorCode.INVALID_INPUT,
            )
        transport = raw.get("transport")
        if transport is None:
            raise OmnigentError(
                f"MCP config missing required field 'transport': {yaml_file}",
                code=ErrorCode.INVALID_INPUT,
            )
        transport_str = str(transport)
        if transport_str == "registry":
            raise OmnigentError(
                "Managed MCP references must be inline in config.yaml tools, "
                "where older servers can ignore them; registry sidecars are unsupported",
                code=ErrorCode.INVALID_INPUT,
            )
        if transport_str == "http":
            servers.append(_parse_http_mcp_server(name, raw, yaml_file, expand_env=expand_env))
        elif transport_str == "stdio":
            servers.append(_parse_stdio_mcp_server(name, raw, yaml_file, expand_env=expand_env))
        else:
            raise OmnigentError(
                f"MCP server {name!r} uses unsupported transport "
                f"{transport!r} — must be 'http' or 'stdio': {yaml_file}",
                code=ErrorCode.INVALID_INPUT,
            )
    return servers


def _parse_registry_mcp_server(name: str, raw: dict, source: str) -> MCPServerConfig:
    """Keep only a catalog reference in agent bundles and runner configuration."""
    if any(
        key in raw
        for key in (
            "url",
            "headers",
            "command",
            "args",
            "env",
            "auth",
            "profile",
            "databricks_server",
        )
    ):
        raise OmnigentError(
            f"Registry MCP {name!r} cannot override its server configuration: {source}",
            code=ErrorCode.INVALID_INPUT,
        )
    if "cwd" in raw:
        # Only a stdio server has a working directory; older bundles may carry the key.
        _log.warning("Registry MCP %r: ignoring 'cwd': %s", name, source)
    return MCPServerConfig(
        name=name,
        transport="registry",
        description=raw.get("description"),
        tools=[] if raw.get("tools") == [] else _parse_mcp_tool_allowlist(name, raw, source),
    )


def _parse_http_mcp_server(
    name: object,
    raw: dict[str, object],
    yaml_file: Path,
    *,
    expand_env: bool,
) -> MCPServerConfig:
    """
    Parse an HTTP (SSE) MCP server YAML into an :class:`MCPServerConfig`.

    HTTP transport requires ``url``; ``headers`` is optional and
    expanded via :func:`expand_env_vars` when *expand_env* is True.
    Stdio-only fields (``command``, ``args``, ``env``, ``sandbox``)
    are rejected loud — mixing transports silently would hide bugs
    in the YAML.

    :param name: The ``name`` field from the YAML (already validated
        non-None by the caller), e.g. ``"github"``.
    :param raw: Parsed YAML mapping for the MCP file, e.g.
        ``{"name": "github", "transport": "http", "url": "..."}``.
    :param yaml_file: Path to the source file — used in error messages.
    :param expand_env: Whether to expand ``${VAR}`` references in
        ``url`` and ``headers``.
    :returns: A fully populated :class:`MCPServerConfig` with
        ``transport == "http"``.
    :raises OmnigentError: If ``url`` is missing or a stdio-only
        field was supplied.
    """
    _reject_wrong_transport_keys(
        name,
        raw,
        yaml_file,
        disallowed=("command", "args", "env", "sandbox"),
        transport_name="http",
    )
    if "cwd" in raw:
        # Only a stdio server has a working directory.
        _log.warning("MCP server %r (transport='http'): ignoring 'cwd': %s", name, yaml_file)
    url = raw.get("url")
    if url is None:
        raise OmnigentError(
            f"MCP server {name!r} missing required field 'url': {yaml_file}",
            code=ErrorCode.INVALID_INPUT,
        )
    url_str, url_host_from_env = _expand_mcp_url(str(url), expand_env=expand_env)
    raw_headers = raw.get("headers", {})
    if not isinstance(raw_headers, dict):
        raise OmnigentError(
            f"MCP server {name!r} (transport='http') 'headers' must be a mapping: {yaml_file}",
            code=ErrorCode.INVALID_INPUT,
        )
    headers = {str(key): str(value) for key, value in raw_headers.items()}
    raw_description = raw.get("description")
    databricks_profile, oauth = _parse_mcp_auth_block(name, raw, yaml_file)
    if oauth:
        _validate_mcp_oauth_config(
            f"MCP server {name!r}",
            url=url_str,
            headers=headers,
            expand_env=expand_env,
            source=yaml_file,
        )
    return MCPServerConfig(
        name=str(name),
        transport="http",
        url=url_str,
        url_host_from_env=url_host_from_env,
        headers=expand_env_vars(headers) if expand_env else headers,
        description=str(raw_description) if raw_description is not None else None,
        databricks_profile=databricks_profile,
        oauth=oauth,
        tools=_parse_mcp_tool_allowlist(name, raw, yaml_file),
        timeout=(
            _parse_int_field(raw["timeout"], f"MCP server {name!r}.timeout")
            if "timeout" in raw
            else None
        ),
        retry=_parse_retry(raw["retry"]) if "retry" in raw else None,
    )


def _validate_mcp_oauth_config(
    label: str,
    *,
    url: str | None,
    headers: dict[str, str],
    expand_env: bool,
    source: Path | None = None,
) -> None:
    """
    Reject an ``auth: {type: oauth}`` MCP entry that can't be used safely.

    :param label: How the server is named in errors, e.g.
        ``"Inline MCP server 'docs'"``.
    :param url: The server URL, or ``None`` for a non-HTTP (stdio) entry.
    :param headers: The entry's configured headers.
    :param expand_env: Whether ``${VAR}`` references were expanded. An
        unexpanded URL is checked again when the connection opens.
    :param source: The YAML file the entry came from, for error messages.
    :raises OmnigentError: If the entry has no HTTP URL, also sets an
        ``Authorization`` header, or its URL isn't https (or loopback http).
    """
    where = f": {source}" if source is not None else ""
    if url is None:
        raise OmnigentError(
            f"{label} auth type 'oauth' requires an http(s) 'url'{where}",
            code=ErrorCode.INVALID_INPUT,
        )
    if any(str(key).lower() == "authorization" for key in headers):
        raise OmnigentError(
            f"{label} sets both auth type 'oauth' and an 'Authorization' header; "
            f"remove one, because the OAuth token replaces that header{where}",
            code=ErrorCode.INVALID_INPUT,
        )
    if not expand_env and "${" in url:
        return
    problem = mcp_oauth_url_problem(url)
    if problem is not None:
        raise OmnigentError(
            f"{label} auth type 'oauth': the url {problem}{where}",
            code=ErrorCode.INVALID_INPUT,
        )


_MCP_AUTH_TYPES = ("databricks", "oauth")


def _mcp_auth_type(label: str, raw_auth: object, *, source: Path | None = None) -> str | None:
    """
    Validate an MCP entry's ``auth:`` block and return its ``type``.

    An unrecognised type would otherwise connect with no credentials, so it
    is an error. Matching is case-sensitive, like every other ``type:`` field
    in the spec; a near miss such as ``OAuth`` gets a "did you mean" hint.

    :param label: How the server is named in errors, e.g.
        ``"Inline MCP server 'docs'"``.
    :param raw_auth: The raw ``auth`` value, e.g. ``{"type": "oauth"}``.
    :param source: The YAML file the entry came from, for error messages.
    :returns: The auth type, or ``None`` when there is no ``auth:`` block.
    :raises OmnigentError: If ``auth`` is not a mapping, or its ``type`` is
        missing or not one of :data:`_MCP_AUTH_TYPES`.
    """
    if raw_auth is None:
        return None
    where = f": {source}" if source is not None else ""
    allowed = " or ".join(repr(t) for t in _MCP_AUTH_TYPES)
    if not isinstance(raw_auth, dict):
        raise OmnigentError(
            f"{label} 'auth' must be a mapping such as {{type: oauth}}, got {raw_auth!r}{where}",
            code=ErrorCode.INVALID_INPUT,
        )
    auth_type = raw_auth.get("type")
    if auth_type in _MCP_AUTH_TYPES:
        return str(auth_type)
    hint = ""
    if isinstance(auth_type, str) and auth_type.strip().lower() in _MCP_AUTH_TYPES:
        hint = f" (did you mean {auth_type.strip().lower()!r}?)"
    raise OmnigentError(
        f"{label} auth type must be {allowed}, got {auth_type!r}{hint}{where}",
        code=ErrorCode.INVALID_INPUT,
    )


def _parse_mcp_auth_block(
    name: object,
    raw: dict[str, object],
    yaml_file: Path,
) -> tuple[str | None, bool]:
    """
    Parse the optional ``auth:`` block on a directory MCP config.

    Mirrors the inline ``tools:`` block's ``auth:`` handling
    (:func:`_parse_inline_mcp_servers`) so directory configs
    (``tools/mcp/<name>.yaml``) get the same Databricks and OAuth
    auth options as inline entries.

    :param name: The ``name`` field from the YAML.
    :param raw: Parsed YAML mapping for the MCP file.
    :param yaml_file: Path to the source file — used in error messages.
    :returns: ``(databricks_profile, oauth)`` — at most one is set.
    :raises OmnigentError: If ``auth.type`` is not a supported value, or
        ``auth.type == "databricks"`` but ``profile`` is missing.
    """
    raw_auth = raw.get("auth")
    auth_type = _mcp_auth_type(f"MCP server {name!r}", raw_auth, source=yaml_file)
    if not isinstance(raw_auth, dict):
        return None, False
    if auth_type == "databricks":
        raw_profile = raw_auth.get("profile")
        if raw_profile is None:
            raise OmnigentError(
                f"MCP server {name!r} auth type 'databricks' requires a 'profile' field: "
                f"{yaml_file}",
                code=ErrorCode.INVALID_INPUT,
            )
        return str(raw_profile), False
    if auth_type == "oauth":
        return None, True
    return None, False


def _parse_stdio_mcp_server(
    name: object,
    raw: dict[str, object],
    yaml_file: Path,
    *,
    expand_env: bool,
) -> MCPServerConfig:
    """
    Parse a stdio MCP server YAML into an :class:`MCPServerConfig`.

    Stdio transport requires ``command``; ``args`` and ``env`` are
    optional (default empty). ``sandbox`` defaults to ``True`` — the
    subprocess is srt-wrapped when possible. HTTP-only fields
    (``url``, ``headers``) are rejected loud.

    Environment values are expanded when *expand_env* is True so
    YAML like ``env: {GITHUB_TOKEN: \"${GITHUB_TOKEN}\"}`` resolves
    at parse time. ``args`` are NOT expanded — they're treated as
    a literal argv (consistent with how :class:`LocalToolInfo`
    treats command args).

    :param name: The ``name`` field from the YAML (already validated
        non-None by the caller).
    :param raw: Parsed YAML mapping, e.g.
        ``{"name": "github", "transport": "stdio", "command": "npx",
        "args": ["-y", "..."], "env": {"GITHUB_TOKEN": "${GH_TOKEN}"}}``.
    :param yaml_file: Path to the source file — used in error messages.
    :param expand_env: Whether to expand ``${VAR}`` references in
        ``env``.
    :returns: A fully populated :class:`MCPServerConfig` with
        ``transport == "stdio"``.
    :raises OmnigentError: If ``command`` is missing, ``args`` is
        not a list, ``env`` is not a mapping, or an HTTP-only field
        was supplied.
    """
    _reject_wrong_transport_keys(
        name,
        raw,
        yaml_file,
        disallowed=("url", "headers"),
        transport_name="stdio",
    )
    command = raw.get("command")
    if command is None:
        raise OmnigentError(
            f"MCP server {name!r} (transport='stdio') missing required field "
            f"'command': {yaml_file}",
            code=ErrorCode.INVALID_INPUT,
        )
    raw_args = raw.get("args", [])
    if not isinstance(raw_args, list):
        raise OmnigentError(
            f"MCP server {name!r} (transport='stdio') 'args' must be a list: {yaml_file}",
            code=ErrorCode.INVALID_INPUT,
        )
    raw_env = raw.get("env", {})
    if not isinstance(raw_env, dict):
        raise OmnigentError(
            f"MCP server {name!r} (transport='stdio') 'env' must be a mapping: {yaml_file}",
            code=ErrorCode.INVALID_INPUT,
        )
    string_env = {str(key): str(value) for key, value in raw_env.items()}
    env = expand_env_vars(string_env) if expand_env else string_env
    if "sandbox" in raw:
        # Step 7: ``sandbox: <bool>`` was an AP-only no-op that
        # wrapped the stdio spawn with ``srt``. srt's default
        # policy blocks outbound network, which broke every
        # useful MCP server, so the field is gone. Reject loud
        # so authors who copy old YAMLs see the change instead
        # of a silently-ignored key. Future per-MCP sandboxing
        # will use a different schema (per-host outbound
        # allowlists) routed through the environments primitive.
        raise OmnigentError(
            f"MCP server {name!r} (transport='stdio') 'sandbox' field "
            f"was removed in step 7 of the harness contract migration: "
            f"{yaml_file}. The previous default (srt-wrap) blocked "
            f"outbound network and broke every useful MCP. Drop the "
            f"key from the YAML; future sandboxing will use a "
            f"per-MCP outbound-host allowlist with a different schema.",
            code=ErrorCode.INVALID_INPUT,
        )
    raw_cwd = raw.get("cwd")
    if raw_cwd is not None and not isinstance(raw_cwd, str):
        # A relative or ``~`` path is resolved when the server starts; RunnerMcpManager decides
        # whether a declared cwd is allowed.
        _log.warning(
            "MCP server %r (transport='stdio'): ignoring non-string 'cwd': %s", name, yaml_file
        )
        raw_cwd = None
    raw_description = raw.get("description")
    return MCPServerConfig(
        name=str(name),
        transport="stdio",
        command=str(command),
        args=[str(a) for a in raw_args],
        env=env,
        cwd=raw_cwd,
        description=str(raw_description) if raw_description is not None else None,
        tools=_parse_mcp_tool_allowlist(name, raw, yaml_file),
        timeout=(
            _parse_int_field(raw["timeout"], f"MCP server {name!r}.timeout")
            if "timeout" in raw
            else None
        ),
        retry=_parse_retry(raw["retry"]) if "retry" in raw else None,
    )


def _reject_wrong_transport_keys(
    name: object,
    raw: dict[str, object],
    yaml_file: Path,
    *,
    disallowed: tuple[str, ...],
    transport_name: str,
) -> None:
    """
    Fail loud if an MCP YAML mixes fields from the wrong transport.

    E.g. ``transport: http`` with a ``command:`` key, or
    ``transport: stdio`` with a ``url:`` key — both silently-ignored
    shapes would hide authoring bugs. Name every offending key in
    the error so the author can clean the YAML in one pass.

    :param name: The MCP server's ``name`` field, used in the error
        message.
    :param raw: Parsed YAML mapping.
    :param yaml_file: Path to the source file — used in error messages.
    :param disallowed: Tuple of keys that MUST NOT appear for this
        transport, e.g. ``("url", "headers")`` for stdio.
    :param transport_name: Human-readable transport label for the
        error message, e.g. ``"stdio"``.
    :raises OmnigentError: When any *disallowed* key is present
        in *raw*.
    """
    offenders = [k for k in disallowed if k in raw]
    if offenders:
        raise OmnigentError(
            f"MCP server {name!r} (transport={transport_name!r}) has "
            f"wrong-transport field(s) {offenders!r}: {yaml_file}",
            code=ErrorCode.INVALID_INPUT,
        )


def _discover_local_tools(
    tools_dir: Path,
) -> list[LocalToolInfo]:
    """
    Discover local tool files under ``tools/python/`` and
    ``tools/typescript/``.

    Tool names are derived from the file stem directly (e.g.
    ``arxiv_search.py`` becomes ``"arxiv_search"``). Underscores
    are preserved — the tool name regex requires
    ``[a-zA-Z0-9_-]``.

    :param tools_dir: Path to the ``tools/`` directory, e.g.
        ``root / "tools"``.
    :returns: A sorted list of :class:`LocalToolInfo` objects
        covering both Python and TypeScript tools.
    """
    tools: list[LocalToolInfo] = []
    for language, subdir, ext in [
        ("python", "python", ".py"),
        ("typescript", "typescript", ".ts"),
    ]:
        lang_dir = tools_dir / subdir
        if not lang_dir.is_dir():
            continue
        for tool_file in sorted(lang_dir.glob(f"*{ext}")):
            tool_name = tool_file.stem
            rel_path = str(tool_file.relative_to(tools_dir.parent))
            tools.append(LocalToolInfo(name=tool_name, path=rel_path, language=language))
    return tools


def _own_tool_names(
    root: Path, local_tools: list[LocalToolInfo], mcp_servers: list[MCPServerConfig]
) -> list[str]:
    """
    Every name an agent's own tools may register under.

    A Python tool file registers each ``@tool`` function under the function's own
    name, which can differ from the file name, so the names a file defines count
    too.

    :param root: The agent directory, e.g. ``Path("/agents/researcher")``.
    :param local_tools: The discovered local tools.
    :param mcp_servers: The configured MCP servers.
    :returns: Tool and MCP server names, plus the names each Python tool file
        defines.
    """
    names = [tool.name for tool in local_tools] + [server.name for server in mcp_servers]
    for tool in local_tools:
        if tool.language == "python" and tool.path is not None:
            names.extend(_names_defined_in(root / tool.path))
    return names


def _names_defined_in(source: Path) -> list[str]:
    """
    The module-scope names a Python file binds, read without importing it.

    ``@tool`` only accepts module-scope functions and registers each under its own
    name, which may be defined inside a module-level ``if``, ``try`` or ``with``
    block. So every statement at module scope is searched, but not function or
    class bodies. Importing the file instead would run the agent's code while
    parsing its spec.

    :param source: The file, e.g. ``Path("/agents/a/tools/python/helpers.py")``.
    :returns: Function, class and assigned names; ``[]`` for a file that can't be
        read or parsed (loading the tool reports that).
    """
    try:
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
        return []
    names: list[str] = []
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)  # its body is another scope
            continue
        if isinstance(node, ast.Lambda):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.append(node.id)
        pending.extend(ast.iter_child_nodes(node))
    return names


def _discover_sub_agents(
    agents_dir: Path,
    *,
    expand_env: bool = True,
) -> list[AgentSpec]:
    """
    Recursively discover and parse sub-agents under ``agents/``.

    Each subdirectory containing a ``config.yaml`` is parsed via
    :func:`parse`, producing a nested :class:`AgentSpec`.

    :param agents_dir: Path to the ``agents/`` directory, e.g.
        ``root / "agents"``.
    :param expand_env: Whether to expand ``${VAR}`` references.
        Propagated to :func:`parse` for each sub-agent.
    :returns: A sorted list of recursively parsed
        :class:`AgentSpec` objects. Returns an empty list if
        *agents_dir* does not exist.
    """
    if not agents_dir.is_dir():
        return []
    sub_agents: list[AgentSpec] = []
    for agent_dir in sorted(agents_dir.iterdir()):
        if not agent_dir.is_dir():
            continue
        config_yaml = agent_dir / "config.yaml"
        if not config_yaml.exists():
            continue
        sub_spec = parse(agent_dir, expand_env=expand_env)
        # Provenance for bundle-dir resolution: the directory name, never
        # the YAML ``name``. A child's skills and local tools live under
        # ``<parent bundle>/agents/<dir>``, and the two can differ.
        sub_spec.source_rel_dir = agent_dir.name
        sub_agents.append(sub_spec)
    return sub_agents


# ── Guardrails / policy parsers (POLICIES.md §3.3) ───────────
#
# Per POLICIES.md §13, most policy-spec errors fail LOUD at
# spec load — these helpers raise ``OmnigentError`` on
# malformed input rather than silently coercing to defaults.
# The exception is ``_parse_condition``, which permissively
# coerces scalar / list values to strings (matching omnigent
# parity for label values — see §14 of the audit).


class _PolicyBaseFields(TypedDict):
    name: str
    on: list[PhaseSelector] | None
    condition: dict[str, str | list[str]] | None
    ask_timeout: int | None


def _parse_guardrails(
    raw: dict[str, object] | None,
    *,
    expand_env: bool = True,
) -> GuardrailsSpec | None:
    """
    Parse the ``guardrails:`` block into a :class:`GuardrailsSpec`.

    Returns ``None`` when the block is absent entirely — the
    runtime builds a no-op policy engine in that case
    (POLICIES.md §10 zero-policy case).

    :param raw: The ``guardrails:`` mapping from config.yaml,
        or ``None`` when the block was absent. Example:
        ``{"labels": {"integrity": {"initial": "1",
        "values": ["0", "1"]}},
        "policies": {"block_canada_input": {"type": "prompt",
        ...}}, "ask_timeout": 30}``.
    :param expand_env: Whether to expand ``${VAR}`` references
        in any nested ``llm.connection`` blocks (PromptPolicy
        LLM overrides). Propagated to :func:`_parse_llm`.
    :returns: A populated :class:`GuardrailsSpec`, or ``None``
        when *raw* is ``None``.
    :raises OmnigentError: On any spec-load validation
        failure (unknown phases, empty ``on:`` lists, invalid
        label defs, bad policy types, etc.).
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise OmnigentError(
            f"guardrails: must be a mapping, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    return GuardrailsSpec(
        labels=_parse_label_defs(raw.get("labels")),
        policies=_parse_policies(raw.get("policies"), expand_env=expand_env),
        ask_timeout=_parse_guardrails_ask_timeout(
            raw.get("ask_timeout", DEFAULT_ASK_TIMEOUT),
        ),
    )


def _parse_guardrails_ask_timeout(raw: object) -> int:
    """
    Validate and coerce the spec-wide ``ask_timeout`` value.

    Accepts an integer (or string that parses as one);
    rejects ``<= 0`` at spec load per POLICIES.md §13. The
    ambiguity between "instant DENY" and "wait forever"
    drove the strict > 0 rule — both intents have explicit
    paths (use a large finite number for long waits).

    :param raw: Raw ``guardrails.ask_timeout:`` value.
    :returns: Validated timeout in seconds.
    :raises OmnigentError: On non-integer or non-positive
        values.
    """
    value = _parse_int_field(raw, "guardrails.ask_timeout")
    if value <= 0:
        raise OmnigentError(
            "guardrails.ask_timeout must be > 0 "
            "(omit ASK from policy action list for instant-DENY; "
            "use large finite values for long waits)",
            code=ErrorCode.INVALID_INPUT,
        )
    return value


def _parse_label_defs(
    raw: object,
) -> dict[str, LabelDef] | None:
    """
    Parse the ``guardrails.labels:`` block into a dict of
    :class:`LabelDef` by key.

    Accepts three YAML shapes per POLICIES.md §3.1:

    - Bare string: ``integrity: "1"`` → schemaless with
      ``initial="1"``.
    - Dict (schema'd with initial):
      ``{initial: "1", values: [...]}``.
    - Dict (schema'd without initial):
      ``{values: [...]}``.

    :param raw: The ``labels:`` mapping, or ``None``.
    :returns: Dict mapping each label key to its
        :class:`LabelDef`. ``None`` when *raw* is ``None``.
    :raises OmnigentError: On malformed entries — empty
        dict, ``initial`` not in ``values``, etc.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise OmnigentError(
            f"guardrails.labels: must be a mapping, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    reject_policy_label_writes(str(key) for key in raw)
    defs: dict[str, LabelDef] = {}
    for key, entry in raw.items():
        defs[str(key)] = _parse_single_label_def(str(key), entry)
    return defs


def _parse_single_label_def(key: str, entry: object) -> LabelDef:
    """
    Parse one label definition entry.

    :param key: The label key, used in error messages, e.g.
        ``"integrity"``.
    :param entry: Either a string (shorthand: value becomes
        ``initial``) or a dict with one or more of
        ``initial``, ``values``.
    :returns: A populated :class:`LabelDef`.
    :raises OmnigentError: On any malformed value.
    """
    # Bare-string shorthand: `integrity: "1"` → initial only.
    if isinstance(entry, str):
        return LabelDef(initial=entry)
    if isinstance(entry, bool) or entry is None or isinstance(entry, int | float):
        # Coerce scalar to string for shorthand form. YAML
        # authors often write `: 1` expecting "1"; coercing
        # matches the condition-value coercion policy elsewhere.
        return LabelDef(initial=str(entry) if entry is not None else None)
    if not isinstance(entry, dict):
        raise OmnigentError(
            f"label {key!r} must be a string or mapping, got {type(entry).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    if not entry:
        # Empty-dict typo guard — matches POLICIES.md §13.
        raise OmnigentError(
            f"label {key!r} declares an empty dict — must contain at "
            f"least one of `initial` or `values`",
            code=ErrorCode.INVALID_INPUT,
        )
    initial = _coerce_label_initial(entry.get("initial"))
    values = _coerce_label_values(key, entry.get("values"))
    _validate_label_def_cross_fields(key, initial, values)
    return LabelDef(initial=initial, values=values)


def _coerce_label_initial(raw: object) -> str | None:
    """Coerce an ``initial:`` value to ``str | None``."""
    return None if raw is None else str(raw)


def _coerce_label_values(key: str, raw: object) -> list[str] | None:
    """
    Coerce a ``values:`` list to ``list[str]`` or ``None``.

    :param key: Label key, for error messages.
    :param raw: Raw ``values:`` value from YAML.
    :returns: Every element str-coerced; ``None`` when
        *raw* is ``None``.
    :raises OmnigentError: When *raw* is a non-list
        non-None value.
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise OmnigentError(
            f"label {key!r}: `values` must be a list, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    return [str(v) for v in raw]


def _validate_label_def_cross_fields(
    key: str,
    initial: str | None,
    values: list[str] | None,
) -> None:
    """
    Enforce cross-field constraints on a :class:`LabelDef`.

    Per POLICIES.md §13:

    - When both ``initial`` and ``values`` are declared,
      ``initial`` must be in ``values``.

    :param key: Label key, for error messages.
    :param initial: Pre-coerced initial value.
    :param values: Pre-coerced values list.
    :raises OmnigentError: On any cross-field violation.
    """
    if initial is not None and values is not None and initial not in values:
        raise OmnigentError(
            f"label {key!r}: `initial` value {initial!r} is not in declared `values` {values!r}",
            code=ErrorCode.INVALID_INPUT,
        )


def _parse_policies(
    raw: object,
    *,
    expand_env: bool = True,
) -> list[PolicySpec] | None:
    """
    Parse the ``guardrails.policies:`` block.

    YAML uses a mapping keyed by policy name (preserving
    YAML declaration order, which the engine relies on per
    POLICIES.md §4). Returns a list of
    :class:`PolicySpec` instances in that order.

    :param raw: The ``policies:`` mapping, or ``None``.
    :param expand_env: Propagated to
        :func:`_parse_llm` for any PromptPolicy ``llm:``
        overrides.
    :returns: List of policy specs, or ``None`` when *raw*
        is ``None``.
    :raises OmnigentError: On any malformed policy entry.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise OmnigentError(
            f"guardrails.policies: must be a mapping, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    policies: list[PolicySpec] = []
    for name, entry in raw.items():
        policies.append(
            _parse_policy_spec(str(name), entry, expand_env=expand_env),
        )
    return policies


def _parse_policy_spec(
    name: str,
    data: object,
    *,
    expand_env: bool = True,
) -> PolicySpec:
    """
    Parse one policy's YAML block into the appropriate
    :class:`PolicySpec` subclass.

    Dispatches on the ``type:`` discriminator
    (``"function"``, ``"prompt"``, or ``"label"``).

    :param name: YAML key for this policy, used in error
        messages and recorded on the spec.
    :param data: Raw mapping from YAML (the value beneath
        ``policies.<name>:``).
    :param expand_env: Propagated for any nested ``llm:``
        connection overrides.
    :returns: A concrete ``PolicySpec`` subclass instance.
    :raises OmnigentError: On malformed data or unknown
        policy type.
    """
    del expand_env  # Was used by _parse_prompt_policy (removed).
    if not isinstance(data, dict):
        raise OmnigentError(
            f"policy {name!r}: must be a mapping, got {type(data).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    policy_type = data.get("type")
    if policy_type is None:
        raise OmnigentError(
            f"policy {name!r}: missing required field `type` (must be 'function')",
            code=ErrorCode.INVALID_INPUT,
        )
    if policy_type == "prompt":
        raise OmnigentError(
            f"policy {name!r}: type 'prompt' is no longer supported. "
            f"Use type 'function' with handler "
            f"'omnigent.policies.builtins.prompt.prompt_policy' instead.",
            code=ErrorCode.INVALID_INPUT,
        )
    base_kwargs = _parse_policy_base_fields(name, data, is_function=policy_type == "function")
    if policy_type == "function":
        return _parse_function_policy(name, data, base_kwargs)
    raise OmnigentError(
        f"policy {name!r}: unknown type {policy_type!r} (must be 'function')",
        code=ErrorCode.INVALID_INPUT,
    )


def _parse_policy_base_fields(
    name: str,
    data: dict[str, object],
    *,
    is_function: bool = False,
) -> _PolicyBaseFields:
    """
    Parse the fields every policy type shares.

    Factored out of ``_parse_policy_spec`` so the dispatch
    function stays small. Fields: ``name``, ``on`` (with
    the ``[request, response]`` default per POLICIES.md §3.1),
    ``condition``, and per-policy ``ask_timeout`` override.

    For ``type: function`` policies (``is_function=True``) the
    ``on`` field is ignored — the callable self-selects which
    events to handle by returning ALLOW for events it doesn't act on.

    :param name: Enclosing policy name.
    :param data: Raw YAML mapping for this policy.
    :param is_function: ``True`` when parsing a ``type: function``
        policy. Ignores the ``on:`` field and sets ``on=None``.
    :returns: Kwargs dict ready to splat into any
        :class:`PolicySpec` subclass constructor.
    """
    if is_function:
        # ``on:`` is ignored for function policies — the callable self-selects
        # which events to handle by returning ALLOW for events it doesn't act on.
        # Silently discarding an authored output-phase binding misleads the
        # bundle author into believing an output gate is bound when nothing
        # ever restricts the callable to (or guarantees it sees) that phase —
        # say so. Scoped to the output phases (``response`` /
        # ``llm_response``): an unenforced output gate is a policy hole,
        # while the common ``on: [tool_call]`` annotation is harmless
        # documentation on a callable that self-filters anyway.
        raw_on = data.get("on")
        if isinstance(raw_on, str):
            entries: list[object] = [raw_on]
        elif isinstance(raw_on, list):
            entries = raw_on
        else:
            entries = []
        if any(entry in ("response", "llm_response") for entry in entries):
            _log.warning(
                "policy %r: `on: %r` is ignored for type: function policies — "
                "the callable self-selects which event types it handles at "
                "runtime. If this policy is meant to gate the assistant's "
                "output, filter inside the callable instead (e.g. "
                "make_fixed_action_callable's on_phases=['response']).",
                name,
                raw_on,
            )
        on_value = None
    else:
        on_value = _parse_on(data.get("on", ["request", "response"]), policy_name=name)
    return {
        "name": name,
        "on": on_value,
        "condition": _parse_condition(data.get("condition"), policy_name=name),
        "ask_timeout": _parse_policy_ask_timeout(
            data.get("ask_timeout"),
            policy_name=name,
        ),
    }


def _parse_function_policy(
    name: str,
    data: dict[str, object],
    base_kwargs: _PolicyBaseFields,
) -> FunctionPolicySpec:
    """
    Parse a ``type: function`` policy block.

    The callable path comes from ``function:`` or its ``handler:``
    alias. Factory arguments may be given inline as
    ``function: {path, arguments}`` or via a sibling
    ``factory_params:`` mapping (the ``handler`` + ``factory_params``
    shape shared with the runtime Policy entity and the
    ``/v1/policies`` API). The two argument sources are mutually
    exclusive.

    :param name: Enclosing policy name (error messages +
        recorded on the spec).
    :param data: Raw YAML mapping for this policy.
    :param base_kwargs: Pre-parsed fields shared across
        policy types (``name``, ``on``, ``condition``,
        ``ask_timeout``).
    :returns: A populated :class:`FunctionPolicySpec`.
    :raises OmnigentError: On missing ``function:`` field,
        malformed ``set_labels`` / ``config`` values, a
        non-mapping ``factory_params``, or arguments supplied via
        both ``function.arguments`` and ``factory_params``.
    """
    # Accept both ``function:`` and ``handler:`` for the callable path.
    # ``handler`` is the proto/service-policies convention; ``function``
    # is the original omnigent YAML convention.
    function_raw = data.get("function") or data.get("handler")
    if function_raw is None:
        raise OmnigentError(
            f"policy {name!r}: `function` policies require a `function:` or `handler:` field",
            code=ErrorCode.INVALID_INPUT,
        )
    set_labels = (
        _parse_writable_labels(data["set_labels"], policy_name=name)
        if "set_labels" in data
        else None
    )
    config = data.get("config")
    if config is not None and not isinstance(config, dict):
        raise OmnigentError(
            f"policy {name!r}: 'config' must be a dict, got {type(config).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    function = _parse_function_ref(function_raw, policy_name=name)
    # ``factory_params:`` is a sibling-key alias for ``function.arguments`` —
    # the ``handler:`` + ``factory_params:`` shape used by the runtime Policy
    # entity, the ``/v1/policies`` API, and the docs. Fold it into the
    # FunctionRef so the same block works in a spec bundle and the server
    # ``--config``, not just the single-file omnigent loader.
    factory_params = data.get("factory_params")
    if factory_params is not None:
        if not isinstance(factory_params, dict):
            raise OmnigentError(
                f"policy {name!r}: `factory_params` must be a mapping (or omitted), "
                f"got {type(factory_params).__name__}",
                code=ErrorCode.INVALID_INPUT,
            )
        if function.arguments is not None:
            raise OmnigentError(
                f"policy {name!r}: set factory arguments via `function.arguments` or a "
                f"sibling `factory_params:`, not both.",
                code=ErrorCode.INVALID_INPUT,
            )
        function = FunctionRef(path=function.path, arguments=factory_params)
    return FunctionPolicySpec(
        **base_kwargs,
        function=function,
        set_labels=set_labels,
        config=config,
    )


def _parse_on(
    raw: object,
    *,
    policy_name: str,
) -> list[PhaseSelector]:
    """
    Parse a policy's ``on:`` list into :class:`PhaseSelector`
    entries.

    YAML shapes:
    - ``"request"`` → wildcard selector for the REQUEST phase.
    - ``"tool_call:web_search"`` → TOOL_CALL narrowed to
      one tool name.

    Tool-name narrowing is rejected on REQUEST / RESPONSE phases
    (only meaningful for tool_call / tool_result).

    :param raw: The ``on:`` value from YAML. Must be a
        non-empty list of strings.
    :param policy_name: Enclosing policy name for error
        messages.
    :returns: List of :class:`PhaseSelector` entries, one
        per YAML list element.
    :raises OmnigentError: On empty list, unknown phase,
        or tool-narrowing on a non-tool phase.
    """
    if not isinstance(raw, list):
        raise OmnigentError(
            f"policy {policy_name!r}: `on:` must be a list, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    if not raw:
        # POLICIES.md §13: empty `on:` creates a policy that
        # never fires — reject at spec load.
        raise OmnigentError(
            f"policy {policy_name!r}: `on:` must contain at least one "
            f"phase selector (empty list would create a policy that "
            f"never fires)",
            code=ErrorCode.INVALID_INPUT,
        )
    return [_parse_on_entry(entry, policy_name=policy_name) for entry in raw]


def _parse_on_entry(
    entry: object,
    *,
    policy_name: str,
) -> PhaseSelector:
    """
    Parse one entry of a policy's ``on:`` list.

    Handles both forms: bare ``"<phase>"`` (wildcard) and
    ``"<phase>:<tool_name>"`` (tool-narrowed). Tool narrowing
    is rejected on phases other than TOOL_CALL / TOOL_RESULT.

    :param entry: One YAML list element — must be a string.
    :param policy_name: Enclosing policy name, used in error
        messages.
    :returns: A populated :class:`PhaseSelector`.
    :raises OmnigentError: On non-string entry, empty
        tool-name suffix, unknown phase, or tool narrowing
        on a non-tool phase.
    """
    if not isinstance(entry, str):
        raise OmnigentError(
            f"policy {policy_name!r}: `on:` entries must be strings, got {type(entry).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    if ":" not in entry:
        return PhaseSelector(phase=_resolve_phase(entry, entry, policy_name=policy_name))
    phase_str, tool_name = entry.split(":", 1)
    if not tool_name:
        raise OmnigentError(
            f"policy {policy_name!r}: empty tool name in on-selector {entry!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    phase = _resolve_phase(phase_str, entry, policy_name=policy_name)
    if phase not in (Phase.TOOL_CALL, Phase.TOOL_RESULT):
        raise OmnigentError(
            f"policy {policy_name!r}: phase {phase.value!r} "
            f"cannot be narrowed by tool name; tool filters "
            f"only apply to tool_call / tool_result",
            code=ErrorCode.INVALID_INPUT,
        )
    return PhaseSelector(phase=phase, tool_name=tool_name)


def _resolve_phase(
    phase_str: str,
    context: str,
    *,
    policy_name: str,
) -> Phase:
    """
    Resolve a phase-string into a :class:`Phase` enum.

    :param phase_str: The phase part of the selector
        (before any ``:``), e.g. ``"tool_call"``.
    :param context: Full on-selector value, used verbatim in
        the error message so the author can see which
        element failed, e.g. ``"tool_call:web_search"``.
    :param policy_name: Enclosing policy name, for error
        messages.
    :returns: The resolved :class:`Phase`.
    :raises OmnigentError: When *phase_str* is not a
        valid phase.
    """
    try:
        return Phase(phase_str)
    except ValueError as exc:
        raise OmnigentError(
            f"policy {policy_name!r}: unknown phase {phase_str!r} in {context!r}"
            if context != phase_str
            else f"policy {policy_name!r}: unknown phase {phase_str!r}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc


def _parse_condition(
    raw: object,
    *,
    policy_name: str,
) -> dict[str, str | list[str]] | None:
    """
    Parse a policy's ``condition:`` label-gate.

    Values are coerced to strings — label storage is always
    string-valued, and a YAML author writing
    ``condition: {integrity: 0}`` (unquoted int) would
    otherwise produce a silent runtime mismatch against the
    stored ``"0"``. The coercion matches omnigent parity
    for label values.

    :param raw: The ``condition:`` value from YAML, or
        ``None`` / absent.
    :param policy_name: Enclosing policy name for error
        messages.
    :returns: Dict mapping key → string value or list of
        string values. ``None`` when *raw* is absent OR when
        *raw* is an empty dict — both mean "always match."
    :raises OmnigentError: On a non-dict value.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise OmnigentError(
            f"policy {policy_name!r}: `condition:` must be a mapping, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    if not raw:
        # Empty condition matches everything — equivalent to
        # omitting the field. Treated identically by returning
        # ``None`` here so downstream label-gate evaluation
        # takes the always-match short-circuit. (Earlier
        # revisions rejected ``{}`` as a typo guard; the guard
        # produced false positives on policies whose author
        # intended "match any labels, filter only by ``on:``".)
        return None
    coerced: dict[str, str | list[str]] = {}
    for key, value in raw.items():
        if isinstance(value, list):
            coerced[str(key)] = [str(v) for v in value]
        else:
            coerced[str(key)] = str(value)
    return coerced


def _parse_writable_labels(
    raw: object,
    *,
    policy_name: str,
) -> list[str] | None:
    """
    Parse a policy's ``set_labels:`` whitelist (list form —
    used on PromptPolicy and FunctionPolicy).

    :param raw: The ``set_labels:`` list of allowed label
        keys (or ``None`` / absent).
    :param policy_name: Enclosing policy name for error
        messages.
    :returns: List of allowed label keys, or ``None`` when
        *raw* is absent.
    :raises OmnigentError: When *raw* is not a list.
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise OmnigentError(
            f"policy {policy_name!r}: `set_labels:` must be a list "
            f"of label keys, got {type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    return [str(k) for k in raw]


def _parse_function_ref(
    raw: object,
    *,
    policy_name: str,
) -> FunctionRef:
    """
    Parse a ``function:`` YAML value into a :class:`FunctionRef`.

    Two accepted shapes:

    - Bare string: dotted import path of the evaluator
      callable.
    - Dict: ``{path: ..., arguments: {...}}`` — path resolves
      to a factory called with ``arguments`` kwargs at
      workflow start.

    :param raw: The raw ``function:`` value from YAML.
    :param policy_name: Enclosing policy name for error
        messages.
    :returns: A populated :class:`FunctionRef`.
    :raises OmnigentError: On malformed shape — non-string
        path, missing path in dict form, non-dict
        ``arguments``.
    """
    if isinstance(raw, str):
        if not raw:
            raise OmnigentError(
                f"policy {policy_name!r}: `function:` path must be non-empty",
                code=ErrorCode.INVALID_INPUT,
            )
        return FunctionRef(path=raw, arguments=None)
    if not isinstance(raw, dict):
        raise OmnigentError(
            f"policy {policy_name!r}: `function:` must be a dotted-path "
            f"string or a dict with {{path, arguments}}, got "
            f"{type(raw).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    path = raw.get("path")
    if not isinstance(path, str) or not path:
        raise OmnigentError(
            f"policy {policy_name!r}: `function.path` must be a non-empty dotted-path string",
            code=ErrorCode.INVALID_INPUT,
        )
    args = raw.get("arguments")
    if args is not None and not isinstance(args, dict):
        raise OmnigentError(
            f"policy {policy_name!r}: `function.arguments` must be a "
            f"mapping (or omitted), got {type(args).__name__}",
            code=ErrorCode.INVALID_INPUT,
        )
    return FunctionRef(path=path, arguments=args)


def _parse_policy_ask_timeout(
    raw: object,
    *,
    policy_name: str,
) -> int | None:
    """
    Parse a per-policy ``ask_timeout:`` override.

    ``None`` / absent = fall back to the guardrails-level
    default. Values ``<= 0`` are rejected (POLICIES.md §13).

    :param raw: The ``ask_timeout:`` value from YAML.
    :param policy_name: Enclosing policy name for error
        messages.
    :returns: Integer override in seconds, or ``None`` when
        *raw* is absent.
    :raises OmnigentError: On non-integer or non-positive
        value.
    """
    if raw is None:
        return None
    value = _parse_int_field(raw, f"policy {policy_name!r}: `ask_timeout`")
    if value <= 0:
        raise OmnigentError(
            f"policy {policy_name!r}: `ask_timeout` must be > 0 "
            "(use large finite values for long waits)",
            code=ErrorCode.INVALID_INPUT,
        )
    return value


def parse_default_policies(
    raw: dict[str, object] | None,
    *,
    expand_env: bool = True,
) -> list[PolicySpec]:
    """
    Parse the ``policies:`` mapping from the server ``--config``
    YAML into a list of :class:`PolicySpec` instances.

    The YAML shape is a mapping keyed by policy name — the same grammar
    as ``guardrails.policies:`` in an agent spec:

    .. code-block:: yaml

        policies:
          admin__audit_tool_calls:
            type: function
            function: myorg.policies.audit
          admin__deny_pii_output:
            type: prompt
            on: [response]
            action: [allow, deny]
            prompt: "Deny if the response contains PII..."

    For ``type: function`` policies the ``on:`` field is ignored —
    the callable self-selects which phases to act on.

    Returns an empty list when *raw* is ``None`` or an empty mapping —
    the server starts up with no default policies in that case.

    :param raw: The ``policies:`` value from the server config
        YAML, e.g. ``{"admin__audit": {"type": "function",
        "function": "myorg.policies.audit"}}``. ``None`` when the key
        is absent.
    :param expand_env: Whether to expand ``${VAR}`` references in any
        nested ``llm.connection`` blocks (PromptPolicy LLM overrides).
        ``True`` for production; ``False`` for validation contexts
        where env vars may not be set.
    :returns: Ordered list of :class:`PolicySpec` instances ready for
        the policy engine. Empty list when *raw* is ``None`` or ``{}``.
    :raises OmnigentError: On any malformed policy entry — unknown
        type, missing required field, invalid phase selector, etc.
    """
    if not raw:
        return []
    return _parse_policies(raw, expand_env=expand_env) or []


def parse_server_llm(
    raw: dict[str, object] | None,
    *,
    expand_env: bool = True,
) -> LLMConfig | None:
    """
    Parse the ``llm:`` block from the server ``--config`` YAML.

    Delegates to :func:`_parse_llm` — same grammar as the agent-level
    ``llm:`` block. Exposed as a public entry point so the CLI can
    call it without reaching into parser internals.

    :param raw: The ``llm:`` value from the server config YAML,
        e.g. ``{"model": "openai/gpt-4o-mini", "connection": {"api_key": "..."}}``.
        ``None`` when the key is absent.
    :param expand_env: Whether to expand ``${VAR}`` references in
        the connection block. ``True`` for production; ``False``
        for validation contexts where env vars may not be set.
    :returns: A :class:`LLMConfig` or ``None``.
    """
    return _parse_llm(raw, expand_env=expand_env)

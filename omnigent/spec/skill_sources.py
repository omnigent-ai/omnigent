"""
Harness-aware host/plugin skill discovery for the web composer's
slash-command menu.

The host previews skills before launch; the runner unions the same
discovery results with a session's bundled skills.
"What a harness exposes" differs per vendor (Claude Code plugins, Codex
``~/.codex/skills``, Cursor ``~/.cursor``), so resolution dispatches to a
per-family provider. Unknown harnesses fall back to the generic host walk
(``discover_host_skills``) for backwards compatibility.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

import yaml

from omnigent.errors import OmnigentError
from omnigent.spec.parser import (
    _FRONTMATTER_RE,
    _discover_skills,
    _falsey_flag,
    _parse_skill,
    _quote_description_with_colon,
    discover_host_skills,
    skill_matches_names,
)
from omnigent.spec.repo_scope import repo_scope_dirs
from omnigent.spec.types import AgentSpec, SkillSpec

if TYPE_CHECKING:
    from omnigent.inner.datamodel import OSEnvSpec
    from omnigent.inner.sandbox import SandboxPolicy

_log = logging.getLogger(__name__)

_SKILL_FAMILIES = frozenset({"claude", "codex", "cursor", "pi", "antigravity", "devin"})

# The bare ``antigravity`` harness is the in-process Gemini SDK executor, NOT the
# agy CLI. It never launches agy, so ~/.gemini plugin/builtin skills are not its
# skills — it keeps the generic walk, whose skills omnigent resolves+injects.
_ANTIGRAVITY_SDK_HARNESS = "antigravity"


def _harness_family(harness: str | None) -> str | None:
    """
    Map any harness spelling to its vendor family, or ``None``.

    Collapses variant suffixes/prefixes — ``claude-sdk``,
    ``claude-native`` and ``native-claude`` all map to ``"claude"`` —
    so the provider registry can be keyed by family rather than by every
    canonical variant.

    :param harness: A harness id (canonical or alias), e.g.
        ``"codex-native"``; ``None`` or ``""`` returns ``None``.
    :returns: One of ``"claude"``, ``"codex"``, ``"cursor"``, ``"pi"``,
        or ``None`` for unknown/other harnesses.
    """
    if not harness:
        return None
    # Normalize the underscore executor-type spelling (``claude_sdk``,
    # ``agents_sdk``) to the hyphen form before splitting — the in-process
    # SDK harness flows in as ``claude_sdk`` (canonicalize_harness leaves it
    # unchanged), and without this it would miss the ``claude`` family and
    # silently lose plugin slash-commands.
    normalized = harness.replace("_", "-")
    parts = normalized.split("-")
    base = parts[1] if parts[0] == "native" and len(parts) > 1 else parts[0]
    if base not in _SKILL_FAMILIES:
        return None
    # Unlike claude (where SDK and native share ~/.claude), antigravity's two
    # harnesses are different runtimes: only the agy CLI reads ~/.gemini.
    if base == _ANTIGRAVITY_SDK_HARNESS and normalized == _ANTIGRAVITY_SDK_HARNESS:
        return None
    return base


@dataclass(frozen=True)
class SkillSourceContext:
    """
    Inputs a per-harness skill provider needs.

    :param roots: Discovery roots in priority order — the selected host
        directory, or the session workspace followed by the agent bundle workdir.
    :param home: The user home directory (``Path.home()``); injected so
        tests can pin it.
    :param skills_filter: The spec's ``skills:`` filter
        (``"all"`` / ``"none"`` / list of names).
    :param bundle_dir: The materialized bundle root, or ``None``.
    :param claude_config_dir: Claude Code's user config dir when configured
        (``$CLAUDE_CONFIG_DIR``), else ``None`` for the ``home/.claude``
        default; injected so tests can pin it.
    :param codex_home: Codex's resolved host home when configured
        (``$CODEX_HOME``), else ``None`` for the ``home/.codex`` default;
        injected so tests can pin it. Used only for native codex, mirroring
        the terminal, which honors ``$CODEX_HOME`` for its skills.
    :param pi_agent_dir: Pi's resolved agent directory when configured
        (``$PI_CODING_AGENT_DIR``), else ``None`` for the ``home/.pi/agent``
        default; injected so tests can pin it. Relative values resolve against
        the primary workspace root, matching Pi's runtime behavior.
    :param is_native: Whether the session's harness is a native CLI harness.
        Set by :func:`resolve_harness_skills` from the harness id. Gates the
        terminal-matching resolution (including config-home tiers)
        so it applies only to native harnesses, never the in-process SDK ones.
    :param warnings: When not ``None``, providers append a user-facing note
        for each source they could not read (for example a failed
        ``codex plugin list``), so callers can show an incomplete catalog as
        incomplete rather than empty.
    """

    roots: tuple[Path, ...]
    home: Path
    skills_filter: str | list[str]
    bundle_dir: Path | None
    claude_config_dir: Path | None = None
    codex_home: Path | None = None
    is_native: bool = False
    warnings: list[str] | None = None
    pi_agent_dir: Path | None = None
    os_env: OSEnvSpec | None = None


SkillSource = Callable[[SkillSourceContext], list[SkillSpec]]


def skill_source_context_from_env(
    *,
    roots: tuple[Path, ...],
    harness: str | None,
    skills_filter: str | list[str] = "all",
    bundle_dir: Path | None = None,
    warnings: list[str] | None = None,
    os_env: OSEnvSpec | None = None,
) -> SkillSourceContext:
    """Use the same ambient harness configuration for host and runner discovery."""
    configured_claude_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    family = _harness_family(harness)
    codex_home: Path | None = None
    if family == "codex":
        from omnigent.inner.codex_executor import _codex_home_config_source_from_env

        # Nested runners can inherit a private Codex home; use its original source.
        codex_home = _codex_home_config_source_from_env()
    pi_agent_dir: Path | None = None
    if family == "pi":
        from omnigent.harnesses.pi_native.credentials import global_pi_agent_dir

        pi_agent_dir = global_pi_agent_dir(workspace=roots[0] if roots else None)
    return SkillSourceContext(
        roots=roots,
        home=Path.home(),
        skills_filter=skills_filter,
        bundle_dir=bundle_dir,
        claude_config_dir=(
            Path(configured_claude_dir).expanduser() if configured_claude_dir else None
        ),
        codex_home=codex_home,
        pi_agent_dir=pi_agent_dir,
        warnings=warnings,
        os_env=os_env,
    )


def _dedup(specs: list[SkillSpec]) -> list[SkillSpec]:
    """Return *specs* with later same-name entries dropped (first wins)."""
    seen: set[str] = set()
    out: list[SkillSpec] = []
    for s in specs:
        if s.name in seen:
            continue
        seen.add(s.name)
        out.append(s)
    return out


def _generic_host_skills(ctx: SkillSourceContext) -> list[SkillSpec]:
    """Today's behavior: ``discover_host_skills`` over each root."""
    out: list[SkillSpec] = []
    for root in ctx.roots:
        out.extend(discover_host_skills(root, ctx.skills_filter))
    return _dedup(out)


def _claude_user_dir(ctx: SkillSourceContext) -> Path:
    """
    Claude Code's user-scope config dir (its skills/plugins/settings root).

    For a native session this mirrors Claude's own resolution
    (``CLAUDE_CONFIG_DIR`` when set, otherwise ``~/.claude``) the way
    :mod:`omnigent.session_import.local` and ``claude_native_status_file``
    already do. The in-process SDK path keeps its pre-scoping ``~/.claude``
    root, so the ``$CLAUDE_CONFIG_DIR`` tier is honored only for native
    harnesses.
    """
    if ctx.is_native and ctx.claude_config_dir is not None:
        return ctx.claude_config_dir
    return ctx.home / ".claude"


def _claude_code_skills(
    ctx: SkillSourceContext, dotdir: Literal[".claude", ".agents"] = ".claude"
) -> list[SkillSpec]:
    """
    Discover standalone skills for Claude, workspace-first then user-global.

    Claude reads ``.claude/skills`` itself; Omnigent exposes ``.agents/skills``
    through a session-local additional directory at launch. Both use this
    scanner so launch selection and the menu agree.

    :param ctx: Discovery roots, user home and skill filter.
    :param dotdir: Native Claude skills or portable skills to bridge.
    :returns: Skills with the nearest occurrence of each name winning.
    """
    if ctx.skills_filter == "none":
        return []
    filter_names: set[str] | None = (
        set(ctx.skills_filter) if isinstance(ctx.skills_filter, list) else None
    )
    dirs: list[Path] = []
    seen_dirs: set[Path] = set()

    def _add(candidate: Path) -> None:
        if candidate in seen_dirs or not candidate.is_dir():
            return
        seen_dirs.add(candidate)
        dirs.append(candidate)

    # Only workspace ancestors are skill sources; materialized bundles are local-only.
    roots = ctx.roots[:1] if dotdir == ".claude" else ctx.roots
    bundle_root = ctx.bundle_dir.resolve() if dotdir == ".agents" and ctx.bundle_dir else None
    for index, root in enumerate(roots):
        current = root.resolve()
        while True:
            _add(current / dotdir / "skills")
            parent = current.parent
            if index > 0 or parent == current or current == bundle_root:
                break
            current = parent
    # User tier last, so a workspace skill wins a name collision.
    user_dir = _claude_user_dir(ctx) if dotdir == ".claude" else ctx.home / dotdir
    _add(user_dir / "skills")

    out: list[SkillSpec] = []
    for skills_dir in dirs:
        skipped: list[str] = []
        for spec in _discover_skills(skills_dir, skipped=skipped):
            # Portable command names become directory names in the launch overlay.
            if dotdir == ".agents" and not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", spec.name):
                _log.warning(
                    "Skipping portable skill with invalid command name: %s", spec.skill_dir
                )
                continue
            if filter_names is not None and not skill_matches_names(spec, filter_names):
                continue
            out.append(spec)
        # Surface dropped skills so a missing command is diagnosable.
        for detail in skipped:
            _log.warning("Skipping skill under %s: %s", skills_dir, detail)
    return _dedup(out)


def resolve_harness_skills(ctx: SkillSourceContext, harness: str | None) -> list[SkillSpec]:
    """
    Return the extra (non-bundled) skills the selected harness exposes.

    Dispatches by harness family. An unknown/other family falls back to
    the generic host walk so behavior is unchanged for harnesses without
    a dedicated provider.

    :param ctx: Session discovery context.
    :param harness: The session's harness id (canonical or alias).
    :returns: Deduplicated skill specs (first occurrence wins).
        Skills marked ``user-invocable: false`` are excluded — they are
        internal orchestration skills, not user-typeable slash commands
        (applied uniformly across every harness).
    """
    from omnigent.harness_aliases import is_native_harness

    family = _harness_family(harness)
    provider = _SKILL_SOURCES.get(family, _generic_host_skills)
    # The terminal-matching resolution — a native session types ``/name`` into
    # the vendor CLI as plaintext, so its menu must mirror what that CLI loads —
    # is native-only. Tag the context so providers keep the in-process SDK
    # harnesses on their pre-scoping behavior (see ``claude_host_skills``).
    native_ctx = replace(ctx, is_native=is_native_harness(harness))
    return [s for s in _dedup(provider(native_ctx)) if s.user_invocable]


# Skills Omnigent ships, each for agents that have the tool group it drives. A skill
# with no group is for the sessions the server offers it to (``SESSION_FRAMEWORK_SKILLS``).
FRAMEWORK_SKILLS_DIR = Path(__file__).resolve().parent.parent / "resources" / "skills"
_FRAMEWORK_SKILL_GROUPS: dict[str, str | None] = {
    "workflow": "journal",
    "save-workflow": "journal",
    "import-memory": "memory",
    "space": "spaces",
    "orchestrator": "scheduled_tasks",
    "setup-project": None,
    "delegate": "agent_discovery",
}
# These also need their server feature enabled; the others follow their tool group alone
# (the runner turns ``spaces`` off for a server without spaces).
WORKFLOW_FRAMEWORK_SKILLS = frozenset({"workflow", "save-workflow"})
SESSION_TRIGGER_FRAMEWORK_SKILLS = frozenset({"orchestrator"})
# Offered only to a session whose session-init names them, e.g. a Factory project's Lead.
SESSION_FRAMEWORK_SKILLS = frozenset({"setup-project"})
# These also need the tools that create a child and collect its result: ``spawn: true``
# registers ``sys_session_create`` and ``async`` (on by default) ``sys_read_inbox``.
DELEGATION_FRAMEWORK_SKILLS = frozenset({"delegate"})


def framework_skill_names(spec: AgentSpec | None = None) -> list[str]:
    """Names of the skills Omnigent ships for the agent's tool groups, e.g. ``["workflow"]``.

    Each lives in ``FRAMEWORK_SKILLS_DIR / name``. Without a spec, return every
    framework name so reused bundles can remove disabled framework-owned links.
    """
    return [
        name
        for name, group in _FRAMEWORK_SKILL_GROUPS.items()
        if spec is None
        or (
            (group is None or getattr(spec.tool_groups, group))
            and (name not in DELEGATION_FRAMEWORK_SKILLS or (spec.spawn and spec.async_enabled))
        )
    ]


def framework_skills(
    spec: AgentSpec,
    *,
    workflows_enabled: bool = False,
    session_triggers_enabled: bool = False,
    session_skills: frozenset[str] = frozenset(),
) -> list[SkillSpec]:
    """The skills Omnigent ships for the agent's tool groups, e.g. ``workflow``.

    Like bundled skills, they ignore ``skills_filter``; an agent drops one by
    turning its tool group off, e.g. ``tool_groups.journal: false``. The
    ``delegate`` skill also needs ``spawn: true`` and ``async``. A memory
    skill follows the memory group alone, so a caller whose server has no memory
    must turn that group off first (``omnigent.memory_availability``).

    :param workflows_enabled: Whether the server offers workflows; required for
        the workflow skills only.
    :param session_triggers_enabled: Whether the server enables omnigent event
        triggers; required for the ``orchestrator`` skill.
    :param session_skills: The skills the server offers this session in its
        session-init, e.g. ``{"setup-project"}``; required for each of
        ``SESSION_FRAMEWORK_SKILLS``.
    """
    names = {
        name
        for name in framework_skill_names(spec)
        if (workflows_enabled or name not in WORKFLOW_FRAMEWORK_SKILLS)
        and (session_triggers_enabled or name not in SESSION_TRIGGER_FRAMEWORK_SKILLS)
        and (name in session_skills or name not in SESSION_FRAMEWORK_SKILLS)
    }
    if not names or not FRAMEWORK_SKILLS_DIR.is_dir():
        return []
    return [
        skill
        for skill in _discover_skills(FRAMEWORK_SKILLS_DIR, skipped=[])
        if skill.name in names
    ]


def resolve_session_skills(
    spec: AgentSpec,
    roots: tuple[Path, ...],
    bundle_dir: Path | None,
    *,
    warnings: list[str] | None = None,
    workflows_enabled: bool = False,
    session_triggers_enabled: bool = False,
    session_skills: frozenset[str] = frozenset(),
) -> list[SkillSpec]:
    """Use identical precedence and filters for menu discovery and invocation."""
    from omnigent.harness_aliases import canonicalize_harness

    merged = [s for s in spec.skills if s.user_invocable]
    seen = {s.name for s in spec.skills}
    seen_dirs = {s.skill_dir.resolve() for s in spec.skills if s.skill_dir is not None}
    harness = canonicalize_harness(spec.executor.harness_kind)
    ctx = skill_source_context_from_env(
        roots=roots,
        harness=harness,
        skills_filter=spec.skills_filter,
        bundle_dir=bundle_dir,
        warnings=warnings,
        os_env=spec.os_env,
    )
    for skill in resolve_harness_skills(ctx, harness):
        if skill.name in seen:
            continue
        resolved_dir = None
        if skill.skill_dir is not None:
            try:
                resolved_dir = skill.skill_dir.resolve()
            except FileNotFoundError:
                _log.warning("Skipping host skill whose directory disappeared during discovery")
                continue
            if resolved_dir in seen_dirs:
                continue
            # A native bundle's link to a session skill the server no longer offers.
            if (
                skill.name in SESSION_FRAMEWORK_SKILLS - session_skills
                and resolved_dir == (FRAMEWORK_SKILLS_DIR / skill.name).resolve()
            ):
                continue
        seen.add(skill.name)
        if resolved_dir is not None:
            seen_dirs.add(resolved_dir)
        merged.append(skill)
    # Last, so an agent's or user's own skill of the same name wins.
    merged.extend(
        skill
        for skill in framework_skills(
            spec,
            workflows_enabled=workflows_enabled,
            session_triggers_enabled=session_triggers_enabled,
            session_skills=session_skills,
        )
        if skill.user_invocable and skill.name not in seen
    )
    return merged


def _read_json(path: Path) -> dict[str, object] | None:
    """Best-effort JSON read; ``None`` unless it is a string-keyed object."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not all(isinstance(key, str) for key in data):
        return None
    return cast(dict[str, object], data)


def _enabled_plugin_settings_files(ctx: SkillSourceContext) -> list[Path]:
    """
    Settings files carrying ``enabledPlugins``, weakest→strongest.

    Claude Code merges ``enabledPlugins`` across its settings tiers, and
    the gitignored ``settings.local.json`` (the "local" tier) wins over
    the shared ``settings.json`` within a scope. Reading only
    ``settings.json`` would miss a plugin toggled in the local file. We
    approximate Claude's precedence for the menu (last-wins):

        user (home) .json → .local  <  bundle .json → .local
            <  workspace .json → .local

    — ``.local`` over ``.json`` within each scope, project (roots) over
    user (home), and the primary workspace (``roots[0]``) over the shipped
    bundle (``roots[1]``), matching the workspace-first precedence the host
    skill walk already uses.

    :param ctx: Session discovery context.
    :returns: Candidate settings paths in increasing precedence order.
    """
    files: list[Path] = []
    # User scope first (weakest): $CLAUDE_CONFIG_DIR itself carries the
    # settings files (default ~/.claude). ``reversed`` then puts the primary
    # workspace (roots[0]) last → strongest.
    user_dir = _claude_user_dir(ctx)
    files.append(user_dir / "settings.json")
    files.append(user_dir / "settings.local.json")
    for scope in reversed(ctx.roots):
        files.append(scope / ".claude" / "settings.json")
        files.append(scope / ".claude" / "settings.local.json")
    return files


def _managed_plugin_keys(ctx: SkillSourceContext) -> set[str]:
    """
    Plugin keys force-enabled by Claude Code's managed (policy) tier.

    ``~/.claude/plugins/managed_plugins.json`` carries a ``managed_plugins``
    list of ``<plugin>@<marketplace>`` keys that an organization's policy
    force-installs. Claude Code treats the managed tier as the highest
    precedence — it cannot be overridden by a user/project ``enabledPlugins``
    toggle — so a managed plugin is enabled even when it carries no
    ``enabledPlugins`` entry (or an explicit ``false``) in any settings file.

    :param ctx: Session discovery context.
    :returns: The set of managed ``<plugin>@<marketplace>`` keys, empty when
        the file is absent, unreadable, or malformed.
    """
    data = _read_json(_claude_user_dir(ctx) / "plugins" / "managed_plugins.json")
    if data is None:
        return set()
    managed = data.get("managed_plugins")
    if not isinstance(managed, list):
        return set()
    return {key for key in managed if isinstance(key, str) and key}


def _enabled_plugin_keys(ctx: SkillSourceContext) -> set[str]:
    """
    Resolve which plugins are enabled, honoring scope + local precedence
    and the managed (policy) tier.

    Merges ``enabledPlugins`` across the settings files from
    :func:`_enabled_plugin_settings_files` in increasing-precedence order
    (last-wins per key), so a plugin enabled globally but explicitly
    disabled in a project's ``settings.local.json`` is correctly excluded
    (and vice-versa). The managed tier (:func:`_managed_plugin_keys`) is then
    unioned on top: it force-enables at the highest precedence and so cannot
    be overridden by a settings disable.

    :param ctx: Session discovery context.
    :returns: The set of ``<plugin>@<marketplace>`` keys whose effective
        enablement is truthy, unioned with the managed (policy) keys.
    """
    state: dict[str, bool] = {}
    for path in _enabled_plugin_settings_files(ctx):
        data = _read_json(path)
        if data is None:
            continue
        ep = data.get("enabledPlugins")
        if isinstance(ep, dict):
            for key, value in ep.items():
                # Accept only a real JSON boolean — a string ``"false"`` is
                # truthy under ``bool()`` and would wrongly enable a plugin.
                # Non-bool values are ignored (they don't override a prior
                # real bool from a weaker-precedence tier).
                if isinstance(value, bool):
                    state[key] = value
    enabled = {key for key, on in state.items() if on}
    # Managed (policy) plugins are force-enabled at the highest precedence and
    # cannot be overridden by a user/project enabledPlugins toggle, so union
    # them on top of the settings-derived set (force-enable, never disable).
    return enabled | _managed_plugin_keys(ctx)


def _plugin_asset_id(key: str, kind: str, source: str = "") -> str:
    """Stable inventory identity without exposing a plugin asset's filesystem path."""
    return hashlib.sha256(json.dumps([key, kind, source]).encode()).hexdigest()


def _trusted_plugin_roots(plugins_root: Path) -> tuple[Path, ...]:
    """The resolved plugins root and any usable user-linked shared cache target."""
    # Profile managers (e.g. ccs) symlink ``plugins/cache`` to a cache shared
    # across config dirs; its target is as trusted as the root that links it.
    plugin_roots = [plugins_root]
    cache_link = plugins_root / "cache"
    try:
        if cache_link.is_symlink():
            # Strict: a non-strict resolve can lexically collapse ``..`` past a
            # loop and name a real directory the link can't actually reach.
            cache_target = cache_link.resolve(strict=True)
            if cache_target.is_dir():
                plugin_roots.append(cache_target)
            else:
                _log.warning(
                    "Ignoring plugins cache %s: target %s is not a directory",
                    cache_link,
                    cache_target,
                )
    except (OSError, RuntimeError) as exc:
        # A loop or dangling link raises here; the root alone keeps other plugins usable.
        _log.warning("Ignoring unresolvable plugins cache %s: %s", cache_link, exc)
    return tuple(plugin_roots)


def _plugin_install_paths(
    ctx: SkillSourceContext, enabled: set[str] | None = None
) -> dict[str, Path]:
    """Map installed plugin keys to trusted paths, optionally filtering by enablement."""
    data = _read_json(_claude_user_dir(ctx) / "plugins" / "installed_plugins.json")
    if data is None:
        return {}
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        return {}
    # Only user-owned plugin roots can become discovery roots.
    plugins_root = (_claude_user_dir(ctx) / "plugins").resolve()
    plugin_roots = _trusted_plugin_roots(plugins_root)
    out: dict[str, Path] = {}
    for key, entries in plugins.items():
        if (enabled is not None and key not in enabled) or not isinstance(entries, list):
            continue
        # A plugin may have multiple scope entries (user/project); take the
        # first one carrying a usable installPath rather than assuming it's
        # entries[0], whose scope may not have an installed path.
        for entry in entries:
            path = entry.get("installPath") if isinstance(entry, dict) else None
            if not (isinstance(path, str) and path):
                continue
            # A relative installPath is resolved against the plugins root
            # (its only sensible base), never the runner's cwd.
            path_obj = Path(path)
            try:
                resolved = (
                    path_obj if path_obj.is_absolute() else plugins_root / path_obj
                ).resolve()
            except (OSError, RuntimeError) as exc:
                _log.warning(
                    "Skipping entry for plugin %r: installPath %r is unresolvable: %s",
                    key,
                    path,
                    exc,
                )
                continue
            if not any(resolved.is_relative_to(root) for root in plugin_roots):
                _log.warning(
                    "Skipping entry for plugin %r: installPath is outside the trusted roots",
                    key,
                )
                continue
            # Python 3.13+ returns a dead path for a symlink loop instead of
            # raising; only an existing directory can be the plugin's install.
            # On 3.12, ``is_dir`` raises for an unsearchable parent directory.
            try:
                is_dir = resolved.is_dir()
            except OSError as exc:
                _log.warning(
                    "Skipping entry for plugin %r: installPath %r is unreadable: %s",
                    key,
                    path,
                    exc,
                )
                continue
            if not is_dir:
                _log.warning(
                    "Skipping entry for plugin %r: installPath %r is not a directory", key, path
                )
                continue
            out[key] = resolved
            break
    return out


# Claude Code's command-loader bounds; the ``.claude/commands`` walk reuses them as a safety net.
_MAX_COMMAND_BYTES = 1024 * 1024
_MAX_COMMAND_DEPTH = 32
_MAX_COMMAND_DIRS = 4096
_COMMAND_SUMMARY_CHARS = 100


def _command_summary(body: str) -> str:
    """Claude Code's fallback label: the first non-empty body line, heading marker dropped."""
    for line in body.splitlines():
        text = re.sub(r"^#+\s+", "", line.strip())
        if text:
            if len(text) > _COMMAND_SUMMARY_CHARS:
                return text[: _COMMAND_SUMMARY_CHARS - 3] + "..."
            return text
    return ""


def _parse_command(
    command_md: Path,
    segments: tuple[str, ...],
    *,
    name_from_frontmatter: bool,
    confine_to: Path | None = None,
    expected: os.stat_result | None = None,
) -> SkillSpec | None:
    """Parse one command file the way Claude Code names and labels it.

    *segments* is the command's path under its commands root, e.g.
    ``("reports", "weekly")`` for ``commands/reports/weekly.md``. With
    *name_from_frontmatter* (plugin commands), a frontmatter ``name`` replaces
    the last segment; Claude Code ignores it for ``.claude/commands`` files.
    Frontmatter is optional and the description falls back to the body's first
    line. Commands carry no ``skill_dir`` because sibling command files are not
    skill resources.

    With *confine_to*, the file is read beneath that directory without
    following any symlink, so a link created after discovery is refused rather
    than read. Where that read can't run, *expected* (the entry the walk saw)
    must match the file opened.

    :returns: The command, or ``None`` for an unreadable or oversized file.
    """
    try:
        confined_reader = None
        if confine_to is not None:
            # Lazy import, only for project commands: omnigent.inner imports this module.
            from omnigent.runner import environment_filesystem

            # Without directory-relative opens (Windows) the confined read can't run, so the
            # plain read stays; the walk has already skipped linked entries there.
            if environment_filesystem._BENEATH_SUPPORTED:
                confined_reader = environment_filesystem.read_regular_file_beneath
        if confine_to is not None and confined_reader is not None:
            data = confined_reader(
                confine_to, command_md.relative_to(confine_to).as_posix(), _MAX_COMMAND_BYTES
            )
            if data is None:
                _log.warning("Skipping unreadable or linked command %s", command_md)
                return None
            if len(data) > _MAX_COMMAND_BYTES:
                _log.warning("Skipping oversized command %s", command_md)
                return None
            # Universal newlines, as the read_text below applies, so CRLF
            # frontmatter still parses.
            text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        else:
            with open(command_md, "rb") as handle:
                opened = os.fstat(handle.fileno())
                if expected is not None and (opened.st_dev, opened.st_ino) != (
                    expected.st_dev,
                    expected.st_ino,
                ):
                    # A file saved by rename after the walk is still fine when the path
                    # now names, without a link, the very file that was opened.
                    current = os.lstat(command_md)
                    if not stat.S_ISREG(current.st_mode) or (current.st_dev, current.st_ino) != (
                        opened.st_dev,
                        opened.st_ino,
                    ):
                        _log.warning("Skipping command %s: it changed after discovery", command_md)
                        return None
                if opened.st_size > _MAX_COMMAND_BYTES:
                    _log.warning("Skipping oversized command %s", command_md)
                    return None
                data = handle.read(_MAX_COMMAND_BYTES + 1)
            text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (ImportError, OSError, UnicodeDecodeError, ValueError) as exc:
        _log.warning("Skipping unreadable command %s: %s", command_md, exc)
        return None
    *parents, name = segments
    description = ""
    user_invocable = True
    body = text
    match = _FRONTMATTER_RE.match(text)
    if match:
        frontmatter_str, body = match.groups()
        try:
            frontmatter = yaml.safe_load(frontmatter_str)
        except yaml.YAMLError:
            # Prose descriptions carry colons; recover them as SKILL.md parsing does.
            try:
                frontmatter = yaml.safe_load(_quote_description_with_colon(frontmatter_str))
            except yaml.YAMLError:
                frontmatter = None
        if isinstance(frontmatter, dict):
            raw_name = frontmatter.get("name")
            if name_from_frontmatter and isinstance(raw_name, str) and raw_name.strip():
                name = raw_name.strip()
            raw = frontmatter.get("description")
            if isinstance(raw, str):
                description = raw.strip()
            user_invocable = not _falsey_flag(frontmatter.get("user-invocable", True))
    return SkillSpec(
        name=":".join((*parents, name)),
        description=description or _command_summary(body),
        content=body.strip(),
        skill_dir=None,
        user_invocable=user_invocable,
    )


def _declared_command_paths(key: str, install_path: Path, declared: object) -> list[Path]:
    """A manifest's usable ``commands`` paths, as declared, dropping any that leave the plugin.

    The declared spelling is kept so a symlinked entry is named as declared.
    """
    entries = [declared] if isinstance(declared, str) else declared
    if not isinstance(entries, list):
        _log.warning("Plugin %r: manifest 'commands' must be a path or a list of paths", key)
        return []
    root = install_path.resolve()
    paths: list[Path] = []
    for entry in entries:
        if not isinstance(entry, str) or not entry:
            continue
        path = install_path / entry
        try:
            inside = path.resolve().is_relative_to(root)
        except (OSError, RuntimeError, ValueError) as exc:  # 3.12: RuntimeError on a link loop
            _log.warning("Plugin %r: command path %r is unusable: %s", key, entry, exc)
            continue
        if not inside:
            _log.warning("Plugin %r: command path %r is outside the plugin; skipped", key, entry)
            continue
        paths.append(path)
    return paths


def _discover_plugin_commands(
    key: str, install_path: Path, manifest: Mapping[str, object] | None
) -> list[SkillSpec]:
    """Read an enabled plugin's commands in stable order, mirroring Claude Code's loader.

    The manifest's ``commands`` paths (one ``.md`` file or a directory each)
    replace the default ``commands/`` directory when present. Under a directory,
    ``<dir>/<name>.md`` is the command ``<dir>:<name>`` with every subdirectory
    adding a segment, a directory holding a ``skill.md`` (``commands/`` itself
    included) is the single command named by that file, any-case ``.md`` files
    count, and symlinked entries are skipped.

    :param key: The ``<plugin>@<marketplace>`` key, for diagnostics.
    :param install_path: The plugin's trusted install directory.
    :param manifest: The parsed ``.claude-plugin/plugin.json``, or ``None``.
    :returns: Parsed commands, or an empty list when nothing is readable.
    """
    out: list[SkillSpec] = []
    scanned = 0
    bounded = False

    def _is_markdown(entry: Path) -> bool:
        return not entry.is_symlink() and entry.is_file() and entry.name.lower().endswith(".md")

    def _stem(entry: Path) -> str:
        # Any-case ``.md`` loads, but only the lowercase spelling is stripped.
        return entry.name[:-3] if entry.name.endswith(".md") else entry.name

    def _add(command_md: Path, segments: tuple[str, ...]) -> None:
        spec = _parse_command(command_md, segments, name_from_frontmatter=True)
        if spec is not None:
            out.append(spec)

    def _walk(directory: Path, prefix: tuple[str, ...], own: tuple[str, ...]) -> None:
        # *prefix* names the children; *own* names the directory itself when it holds a skill.md.
        nonlocal scanned, bounded
        scanned += 1
        if len(prefix) >= _MAX_COMMAND_DEPTH or scanned > _MAX_COMMAND_DIRS:
            if not bounded:
                _log.warning(
                    "Plugin %r: commands beyond the walk's bounds skipped: %s", key, directory
                )
            bounded = True
            return
        try:
            entries = sorted(directory.iterdir())
        except OSError as exc:
            _log.warning("Plugin %r: unreadable commands dir %s: %s", key, directory, exc)
            return
        skill_md = next(
            (e for e in entries if e.name.lower() == "skill.md" and _is_markdown(e)), None
        )
        if skill_md is not None:
            _add(skill_md, own)
            return
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                _walk(entry, (*prefix, entry.name), (*prefix, entry.name))
            elif _is_markdown(entry) and entry.name.lower() != "skill.md":
                _add(entry, (*prefix, _stem(entry)))

    declared = manifest.get("commands") if manifest else None
    if declared is None:
        commands_dir = install_path / "commands"
        if not commands_dir.is_dir():
            return out
        if commands_dir.is_symlink() and not commands_dir.resolve().is_relative_to(
            install_path.resolve()
        ):
            _log.warning("Plugin %r: commands/ links outside the plugin; skipped", key)
            return out
        _walk(commands_dir, (), (commands_dir.name,))
        return out
    for source in _declared_command_paths(key, install_path, declared):
        # A declared entry may itself be a symlink; only entries found by walking are not followed.
        if source.is_dir():
            _walk(source, (), (source.name,))
        elif source.is_file() and source.name.lower().endswith(".md"):
            _add(source, (_stem(source),))
        else:
            _log.warning("Plugin %r: declared command path %s is missing or not .md", key, source)
    return out


def _claude_command_roots(
    ctx: SkillSourceContext,
) -> list[tuple[Path, Path | None, Path | None]]:
    """
    The ``commands`` directories Claude Code reads, in its load order.

    The user tier comes first, then the workspace and its ancestors up to the
    repository root, stopping short of the home directory as Claude Code does.
    Claude Code walks ``.claude/skills`` differently, so the two walks differ too.

    :returns: ``(commands_dir, project, containment)`` triples, where *project*
        is the directory holding a project tier's ``.claude`` and *containment*
        the repository root its links and reads stay within (the tier's own
        directory outside a repository); both ``None`` for the user tier.
    """
    roots: list[tuple[Path, Path | None, Path | None]] = [
        (_claude_user_dir(ctx) / "commands", None, None)
    ]
    if not ctx.roots:
        return roots
    project = repo_scope_dirs(ctx.roots[0], home=ctx.home, outside_repo="ancestors")
    repo_root = project[-1] if project and (project[-1] / ".git").exists() else None
    return roots + [
        (directory / ".claude" / "commands", directory, repo_root or directory)
        for directory in project
    ]


# Each linked project-tier entry is logged once per process; catalog scans repeat every minute.
_logged_skipped_links: set[str] = set()
_MAX_LOGGED_SKIPPED_LINKS = 1000


def _warn_once(key: str, message: str, *args: object) -> None:
    """Log *message* once per *key*.

    Not through ``ctx.warnings``, which would shorten the catalog cache.
    """
    if key in _logged_skipped_links or len(_logged_skipped_links) >= _MAX_LOGGED_SKIPPED_LINKS:
        return
    _logged_skipped_links.add(key)
    _log.warning(message, *args)


def _log_skipped_link(path: Path) -> None:
    """Log a linked project-tier command or folder the walk skips, once per path."""
    try:
        if not stat.S_ISLNK(os.lstat(path).st_mode):
            return
    except OSError:  # An unsearchable parent: the walk skips it with a warning of its own.
        return
    _warn_once(str(path), "Skipping linked project command path %s", path)


# Backends that confine no files: a session under one reads whatever the user can.
_FILE_UNCONFINED_SANDBOXES = frozenset({"none", "windows_jobobject"})


@dataclass(frozen=True)
class _SandboxView:
    """The real paths one resolved sandbox policy lets the session write into and read."""

    writable: tuple[Path, ...]
    readable: tuple[Path, ...]
    readable_files: tuple[Path, ...]
    masks: tuple[Path, ...]
    allow_hidden: frozenset[str]
    recursive: bool

    def writes(self, directory: Path) -> bool:
        return any(directory.is_relative_to(root) for root in self.writable)

    def shows(self, path: Path) -> bool:
        """Whether the sandbox shows *path*, as the backends' dotfile and ``mask_paths`` masks do.

        Hidden names are checked against every readable root holding *path*, a grant
        nested in cwd included, which can only refuse more than the backend masks.
        """
        if any(path.is_relative_to(mask) for mask in self.masks):
            return False
        holders = [root for root in self.readable if path.is_relative_to(root)]
        if not holders:
            return path in self.readable_files
        for holder in holders:
            parts = path.relative_to(holder).parts
            if any(self._masked_name(part) for part in (parts if self.recursive else parts[:1])):
                return False
        return True

    def _masked_name(self, name: str) -> bool:
        return (
            name.startswith(".") and "*" not in self.allow_hidden and name not in self.allow_hidden
        )


# Fail closed: every directory counts as writable and nothing as shown.
_UNKNOWN_SANDBOX_VIEW = _SandboxView((Path(os.sep),), (), (), (), frozenset(), True)


class _SandboxLinkPolicy:
    """Decides which project-tier links a filesystem sandbox lets the session read.

    A link in a directory the session can write is followed only to a path the
    sandbox shows, and everything read beneath such a link is held to the same
    rule. The policy is the backend's own resolution, for both the workspace and
    the spec's declared ``cwd``: a link is followed only if both resolutions show
    its target. A policy that cannot be resolved refuses every project link.
    Nothing is resolved until a link is met.
    """

    def __init__(self, os_env: OSEnvSpec, workspace: Path, home: Path) -> None:
        self._os_env = os_env
        self._workspace = Path(os.path.realpath(workspace))
        self._home = home

    @cached_property
    def _views(self) -> tuple[_SandboxView, ...]:
        try:
            # Lazy, like the confined reader: omnigent.inner imports this module.
            from omnigent.inner import sandbox as sandboxing

            sandbox = self._os_env.sandbox or sandboxing._default_sandbox_for_platform()
            if sandbox.type in _FILE_UNCONFINED_SANDBOXES:
                return ()
            cwds = {self._workspace}
            if self._os_env.cwd:
                declared = self._workspace / os.path.expanduser(self._os_env.cwd)
                cwds.add(Path(os.path.realpath(declared)))
            return tuple(
                self._view(sandboxing.resolve_sandbox(self._os_env, cwd), cwd, sandbox.type)
                for cwd in sorted(cwds)
            )
        except (ImportError, NotImplementedError, OSError, ValueError) as exc:
            _warn_once(
                f"sandbox:{exc}",
                "Skipping linked project commands: the session's sandbox policy "
                "could not be resolved: %s",
                exc,
            )
            return (_UNKNOWN_SANDBOX_VIEW,)

    def _view(self, policy: SandboxPolicy, cwd: Path, backend_type: str) -> _SandboxView:
        def real(paths: Iterable[Path] | None) -> tuple[Path, ...]:
            return tuple(Path(os.path.realpath(path)) for path in paths or ())

        masks = real(policy.mask_paths)
        if backend_type == "darwin_seatbelt":
            # Seatbelt denies ~/Library unless a grant names it; refusing it always is stricter.
            masks += real([self._home / "Library"])
        return _SandboxView(
            writable=(self._workspace, cwd, *real(policy.write_roots)),
            readable=(cwd, *real(policy.write_roots), *real(policy.read_roots)),
            readable_files=real(policy.write_files),
            masks=masks,
            allow_hidden=frozenset(policy.cwd_allow_hidden or ()),
            recursive=policy.cwd_hidden_scan_recursive,
        )

    def session_writable(self, directory: Path) -> bool:
        """Whether the session could have created a link in *directory*."""
        if not self._views:
            return False
        real = Path(os.path.realpath(directory))
        return any(view.writes(real) for view in self._views)

    def shows(self, path: Path) -> bool:
        return all(view.shows(path) for view in self._views)


@dataclass(frozen=True)
class _ProjectLinks:
    """How one project tier follows links.

    :param containment: The resolved repository root every followed link and read stays within.
    :param policy: The session's sandbox policy, or ``None`` outside a session.
    :param commands_root: The tier's own real ``commands`` tree when it was not
        reached through a link the session can write. Its ``.md`` files load as commands
        anyway, so an alias to one exposes nothing new.
    """

    containment: Path
    policy: _SandboxLinkPolicy | None
    commands_root: Path | None

    def follow(self, link: Path, *, directory: bool, sandboxed: bool) -> tuple[Path | None, bool]:
        """The real path *link* may be followed to (or ``None``), and whether the policy
        applies beneath it.

        In a sandboxed walk, every link counts as writable by the session.
        """
        target = _in_repo_link_target(link, self.containment, directory=directory)
        if target is None or self.policy is None:
            return target, False
        session_writable = sandboxed or self.policy.session_writable(link.parent)
        if not session_writable or self._already_listed(target, directory=directory):
            return target, False
        return (target, True) if self.policy.shows(target) else (None, False)

    def _already_listed(self, target: Path, *, directory: bool) -> bool:
        return (
            self.commands_root is not None
            and target.is_relative_to(self.commands_root)
            and (directory or target.name.endswith(".md"))
        )


def _in_repo_link_target(link: Path, containment: Path, *, directory: bool) -> Path | None:
    """The real path a project-tier link points at, if the walk may follow it, else ``None``.

    A link is followed only to a path inside *containment* (the resolved repository
    root) and outside its ``.git``: a directory when *directory*, else a non-hidden
    ``.md`` or ``.markdown`` file (any case). The path returned has no links left in
    it; files beneath it are read without following links.
    """
    target = Path(os.path.realpath(link))
    if target == containment or not target.is_relative_to(containment):
        return None
    if target.relative_to(containment).parts[0] == ".git":
        return None
    if directory:
        return target if target.is_dir() else None
    # Case-insensitive, and .markdown too, as a regular in-repo file would be read.
    if target.suffix.lower() not in (".md", ".markdown"):
        return None
    if target.name.startswith(".") or not target.is_file():
        return None
    return target


def _discover_claude_commands(
    commands_dir: Path,
    seen_files: set[tuple[int, int]],
    project: Path | None = None,
    containment: Path | None = None,
    policy: _SandboxLinkPolicy | None = None,
) -> list[SkillSpec]:
    """
    Read one ``.claude/commands`` root the way Claude Code's loader names it.

    Each ``*.md`` file is the command named by its path joined with ``:``
    (``ops/deploy.md`` is ``ops:deploy``). A directory holding a ``skill.md`` is
    the one command named by that directory, though its subdirectories still
    load. A file already in *seen_files* (device, inode) is skipped so a file
    reached twice loads once.

    The user tier follows symlinks, as Claude Code does. A project tier
    (*project* set) follows a link (a command file, a folder, or the tier's
    ``.claude`` or ``commands``) only to a path in the same repository
    (*containment*) outside ``.git``, and a linked file only to a non-hidden
    ``.md``. Under a filesystem sandbox (*policy* set), a link in a directory
    the session can write is followed only to a path the sandbox shows, and
    everything read beneath such a link is held to the same rule. Other links
    are skipped. Files are read beneath the repository root without following
    links.
    """
    links: _ProjectLinks | None = None
    start = commands_dir
    sandboxed = False
    if project is not None:
        try:
            # Resolved once per tier; every link and read below is checked against it.
            root = Path(os.path.realpath(containment or project))
        except OSError:
            return []
        claude_dir = project / ".claude"
        # The directories holding the tier's linked .claude or commands.
        link_parents = [
            parent
            for link, parent in ((claude_dir, project), (commands_dir, claude_dir))
            if os.path.islink(link)
        ]
        if link_parents:
            target = _in_repo_link_target(commands_dir, root, directory=True)
            if (
                target is not None
                and policy is not None
                and any(map(policy.session_writable, link_parents))
            ):
                sandboxed = True
                target = target if policy.shows(target) else None
            if target is None:
                _log_skipped_link(claude_dir if os.path.islink(claude_dir) else commands_dir)
                return []
            start = target
        links = _ProjectLinks(root, policy, None if sandboxed else Path(os.path.realpath(start)))
    if not start.is_dir():
        return []
    out: list[SkillSpec] = []
    visited: set[tuple[int, int]] = set()

    def _report(exc: OSError) -> None:
        _log.warning("Skipping unreadable commands dir: %s", exc)

    # Real folders to walk, with the command-name segments of where each was
    # linked in, and whether everything under it must be shown by the sandbox.
    pending: list[tuple[Path, tuple[str, ...], bool]] = [(start, (), sandboxed)]
    while pending:
        walk_root, prefix, walk_screened = pending.pop(0)
        out.extend(
            _walk_claude_commands(
                walk_root,
                prefix,
                walk_screened,
                commands_dir,
                seen_files,
                visited,
                pending,
                links,
                _report,
            )
        )
        if len(visited) > _MAX_COMMAND_DIRS:
            break
    return out


def _walk_claude_commands(
    walk_root: Path,
    prefix: tuple[str, ...],
    sandboxed: bool,
    commands_dir: Path,
    seen_files: set[tuple[int, int]],
    visited: set[tuple[int, int]],
    pending: list[tuple[Path, tuple[str, ...], bool]],
    links: _ProjectLinks | None,
    report: Callable[[OSError], None],
) -> list[SkillSpec]:
    """One ``os.walk`` of :func:`_discover_claude_commands`; queues followed folder links.

    In a *sandboxed* walk (one under a link the session can write), a folder or file the
    session's sandbox hides is skipped.
    """
    out: list[SkillSpec] = []
    bounded = False
    follow = links is None
    policy = links.policy if links is not None and sandboxed else None
    for current, dirnames, filenames in os.walk(walk_root, onerror=report, followlinks=follow):
        directory = Path(current)
        relative = (*prefix, *directory.relative_to(walk_root).parts)
        if policy is not None and not policy.shows(directory):
            _warn_once(
                str(directory),
                "Skipping project commands the session's sandbox hides: %s",
                directory,
            )
            dirnames.clear()
            continue
        try:
            info = directory.stat()
        except OSError:
            dirnames.clear()
            continue
        if (info.st_dev, info.st_ino) in visited:
            # A symlink loop, or a second link to a directory already read.
            dirnames.clear()
            continue
        visited.add((info.st_dev, info.st_ino))
        if len(relative) >= _MAX_COMMAND_DEPTH or len(visited) > _MAX_COMMAND_DIRS:
            if not bounded:
                _log.warning("Commands beyond the walk's bounds skipped: %s", directory)
            bounded = True
            dirnames.clear()
            continue
        if links is not None:
            # os.walk lists linked subfolders but does not descend into them without
            # followlinks; an in-repo one is walked from its real path instead.
            for name in sorted(dirnames):
                if not os.path.islink(directory / name):
                    continue
                target, sandboxed_target = links.follow(
                    directory / name, directory=True, sandboxed=sandboxed
                )
                if target is None:
                    _log_skipped_link(directory / name)
                else:
                    pending.append((target, (*relative, name), sandboxed_target))
        dirnames.sort()
        markdown: list[tuple[str, os.stat_result, Path]] = []
        for name in sorted(filenames):
            if not name.endswith(".md"):
                continue
            read_path = directory / name
            try:
                file_info = read_path.stat(follow_symlinks=follow)
                if stat.S_ISLNK(file_info.st_mode) and links is not None:
                    linked, _ = links.follow(read_path, directory=False, sandboxed=sandboxed)
                    if linked is None:
                        _log_skipped_link(read_path)
                        continue
                    read_path = linked
                    file_info = read_path.stat(follow_symlinks=False)
                elif policy is not None and not policy.shows(read_path):
                    _warn_once(
                        str(read_path),
                        "Skipping a project command the session's sandbox hides: %s",
                        read_path,
                    )
                    continue
            except OSError:  # a dangling symlink
                continue
            if stat.S_ISREG(file_info.st_mode):
                markdown.append((name, file_info, read_path))
        skill_md = next((entry for entry in markdown if entry[0].lower() == "skill.md"), None)
        if skill_md is not None:
            # As in Claude Code, a skill.md at the root names the root itself (``/commands``).
            name, file_info, read_path = skill_md
            entries = [(file_info, read_path, relative or (commands_dir.name,))]
        else:
            entries = [
                (file_info, read_path, (*relative, name.removesuffix(".md")))
                for name, file_info, read_path in markdown
            ]
        for file_info, read_path, segments in entries:
            if (file_info.st_dev, file_info.st_ino) in seen_files:
                continue
            seen_files.add((file_info.st_dev, file_info.st_ino))
            spec = _parse_command(
                read_path,
                segments,
                name_from_frontmatter=False,
                confine_to=links.containment if links is not None else None,
                # Only project commands are checked against the walk's entry; a personal
                # command saved by rename mid-scan must not drop for the catalog's cache lifetime.
                expected=file_info if links is not None else None,
            )
            if spec is not None:
                out.append(spec)
    return out


def _claude_code_commands(ctx: SkillSourceContext) -> list[SkillSpec]:
    """
    Claude Code's ``.claude/commands`` entries, personal before project.

    Reading the user tier first lets a personal command win a name collision
    with a project one, as in Claude Code. Commands obey ``skills_filter`` like
    host skills: ``"none"`` (which launches Claude without user or project
    settings) lists none, and a list selects by name.
    """
    if ctx.skills_filter == "none":
        return []
    filter_names = set(ctx.skills_filter) if isinstance(ctx.skills_filter, list) else None
    policy = (
        _SandboxLinkPolicy(ctx.os_env, ctx.roots[0], ctx.home)
        if ctx.os_env is not None and ctx.roots
        else None
    )
    seen_files: set[tuple[int, int]] = set()
    out: list[SkillSpec] = []
    for commands_dir, project, containment in _claude_command_roots(ctx):
        for spec in _discover_claude_commands(
            commands_dir, seen_files, project, containment, policy
        ):
            if filter_names is None or skill_matches_names(spec, filter_names):
                out.append(spec)
    return out


def _claude_plugin_skills(ctx: SkillSourceContext) -> list[SkillSpec]:
    """
    Enabled Claude Code plugin skills and commands, namespaced ``<plugin>:<name>``.

    Both are host skills, so they obey the spec's ``skills_filter`` exactly as
    :func:`discover_host_skills` does: ``"none"`` suppresses them entirely,
    ``"all"`` surfaces every entry of every enabled plugin, and a list selects
    by the bare name. A skill precedes a same-named command, so the menu's
    first-wins dedup keeps the skill.
    """
    if ctx.skills_filter == "none":
        return []
    filter_names: set[str] | None = (
        set(ctx.skills_filter) if isinstance(ctx.skills_filter, list) else None
    )
    enabled = _enabled_plugin_keys(ctx)
    if not enabled:
        return []
    out: list[SkillSpec] = []
    for key, install_path in _plugin_install_paths(ctx, enabled).items():
        plugin = key.split("@", 1)[0]
        skipped: list[str] = []
        specs = _discover_skills(install_path / "skills", skipped=skipped)
        manifest = _read_json(install_path / ".claude-plugin" / "plugin.json")
        specs += _discover_plugin_commands(key, install_path, manifest)
        for spec in specs:
            if filter_names is not None and not skill_matches_names(spec, filter_names):
                continue
            out.append(replace(spec, name=f"{plugin}:{spec.name}"))
        # Surface dropped skills with the plugin key so a missing command is
        # diagnosable rather than silently absent.
        for detail in skipped:
            _log.warning("Plugin %r: skipped skill: %s", key, detail)
    return out


def select_claude_portable_skills(
    portable: list[SkillSpec], native: list[SkillSpec]
) -> list[SkillSpec]:
    """Keep native names/aliases and one portable spelling per case-insensitive name."""
    seen = {skill.name.casefold() for skill in native}
    seen.update(skill.skill_dir.name.casefold() for skill in native if skill.skill_dir)
    selected: list[SkillSpec] = []
    for skill in portable:
        name = skill.name.casefold()
        if name not in seen:
            seen.add(name)
            selected.append(skill)
    return selected


def claude_host_skills(ctx: SkillSourceContext) -> list[SkillSpec]:
    """
    Claude host skills and commands plus enabled plugins.

    Native Claude loads its own tiers before the bridged ``.agents`` skills,
    so a native skill wins a collision with a bridged one. Its ``.claude/commands``
    entries come after the skills, which win a same-named command as they do
    in Claude Code. SDK discovery retains the generic host walk.
    """
    if ctx.is_native:
        # Claude still loads every native skill when a named subset is requested.
        native_ctx = (
            replace(ctx, skills_filter="all") if isinstance(ctx.skills_filter, list) else ctx
        )
        native = _claude_code_skills(native_ctx)
        standalone = (
            [
                skill
                for skill in native
                if not isinstance(ctx.skills_filter, list)
                or skill_matches_names(skill, ctx.skills_filter)
            ]
            + select_claude_portable_skills(_claude_code_skills(ctx, ".agents"), native)
            + _claude_code_commands(ctx)
        )
    else:
        standalone = _generic_host_skills(ctx)
    return standalone + _claude_plugin_skills(ctx)


def codex_host_skills(ctx: SkillSourceContext) -> list[SkillSpec]:
    """
    Codex bundle, standalone, and enabled plugin skills under the filter.

    Reuses the Codex executor's own helpers — ``codex_skill_sources`` (the
    shared source-list builder) and ``select_codex_skill_dirs`` (the shared
    selector) — so the menu draws from the same roots and selection the
    executor symlinks into ``$CODEX_HOME/skills/``, plus the native repo-scope
    ``.agents/skills`` dirs Codex reads from its workspace cwd (first root).
    The menu is the subset of that selection whose ``SKILL.md`` parses: the
    executor links by existence, so a present-but-unparseable skill is linked
    but not shown (correct — Codex won't register a malformed skill as a
    command either).

    Native skills come first and ignore ``skills_filter``: Codex loads repo
    skills whatever the filter and ranks them above the linked user skills.
    Codex lists every same-named copy, and a plain ``$name`` that matches more
    than one injects none of them. Codex has no precedence within the repo
    scope, so the nearest directory wins here.

    A native ``codex-native`` session honors ``$CODEX_HOME``: its launch seeds
    the per-bridge home from the ``$CODEX_HOME``-resolved host home, so the menu
    reads the same resolved home (``ctx.codex_home``) to stay in step with the
    terminal. The in-process ``codex`` (SDK) harness has no such terminal, so it
    keeps the ``~/.codex`` host dir it used before this scoping.

    Standalone names use the **directory name** (the selector's key), not the
    frontmatter ``name``. Codex registers a skill's slash command under its
    directory, and the executor symlinks under that dir name — so when the
    two differ, the menu label must match the directory (mirrors the Cursor
    provider). The lazy import keeps the Codex-specific dependency out of
    ``omnigent.spec``'s module-load path.

    Plugins are loaded directly by Codex from its cache, outside the symlinked
    standalone sources. Ask the CLI for installed versions and enabled state
    so plugin namespaces survive and stale cached skills stay hidden. When that
    inventory cannot be read, ask Codex's model-free ``skills/list`` API for the
    plugin skills it actually loads, including its effective configuration.
    """
    from omnigent.inner.codex_executor import codex_skill_sources, select_codex_skill_dirs
    from omnigent.spec.codex_plugin_skills import discover_codex_plugin_skills

    host_override = ctx.codex_home if ctx.is_native else None
    cwd = ctx.roots[0] if ctx.roots else None
    sources = codex_skill_sources(
        ctx.bundle_dir, ctx.home, codex_home=host_override, workspace=cwd
    )
    selected = select_codex_skill_dirs("all", sources.native)
    for name, skill_dir in select_codex_skill_dirs(ctx.skills_filter, sources.linked).items():
        selected.setdefault(name, skill_dir)
    out: list[SkillSpec] = []
    for name, skill_dir in selected.items():
        try:
            spec = _parse_skill(skill_dir / "SKILL.md")
        except (OmnigentError, OSError):  # best-effort discovery
            continue
        out.append(replace(spec, name=name))
    codex_home = host_override if host_override is not None else ctx.home / ".codex"
    out.extend(
        discover_codex_plugin_skills(codex_home, ctx.skills_filter, cwd=cwd, warnings=ctx.warnings)
    )
    return out


def cursor_host_skills(ctx: SkillSourceContext) -> list[SkillSpec]:
    """
    Cursor skills under ``~/.cursor/skills`` (the ambient real home a
    cursor-native session runs against).

    Cursor names a skill by its ``plugin--skill`` *directory* (e.g.
    ``fe-epl-tools--metric-view-adoption``), not the bare frontmatter
    ``name`` — the dir carries the namespace and is collision-safe across
    the many installed plugins. So this surfaces the dir name, overriding
    the parsed bare name. Honors ``skills_filter`` (``"none"`` hermetic,
    ``"all"`` everything, a list selecting by the surfaced dir name).
    Only ``~/.cursor/skills`` is scanned; ``skills-cursor`` (Cursor's own
    managed built-ins) is left out until confirmed runnable as a command.
    """
    if ctx.skills_filter == "none":
        return []
    filter_names: set[str] | None = (
        set(ctx.skills_filter) if isinstance(ctx.skills_filter, list) else None
    )
    skills_dir = ctx.home / ".cursor" / "skills"
    if not skills_dir.is_dir():
        return []
    try:
        children = sorted(skills_dir.iterdir())
    except OSError as exc:
        # An unreadable skills dir must not 500 the /skills endpoint (matches
        # the lenient codex/_discover_skills behavior) — log and yield nothing.
        _log.warning("Skipping unreadable cursor skills dir %s: %s", skills_dir, exc)
        return []
    out: list[SkillSpec] = []
    for child in children:
        if not child.is_dir() or not (child / "SKILL.md").is_file():
            continue
        if filter_names is not None and child.name not in filter_names:
            continue
        try:
            spec = _parse_skill(child / "SKILL.md")
        except (OmnigentError, OSError):  # best-effort discovery
            continue
        out.append(replace(spec, name=child.name))
    return out


def _agy_skill_dirs(ctx: SkillSourceContext) -> list[tuple[Path, str | None]]:
    """
    agy's skill directories with their namespace, in discovery order.

    The supported skill sources, in Omnigent's first-match order::

        <workspace>/.agents/skills/<skill>/SKILL.md          "Workspace"
        ~/.gemini/antigravity-cli/skills/<skill>/SKILL.md    "Global"
        ~/.gemini/skills/<skill>/SKILL.md                    "Shared"
        ~/.gemini/config/skills/<skill>/SKILL.md             global config
        ~/.gemini/config/plugins/<plugin>/skills/<skill>/…   imported plugins
        ~/.gemini/antigravity-cli/builtin/skills/<skill>/…   shipped builtins

    Only plugin skills are namespaced — agy registers them as
    ``<plugin>:<skill>`` and its TUI accepts only that spelling; every other
    source is bare. The workspace source is ``.agents/skills`` (vendor-neutral),
    NOT ``.claude/skills``: that is the one directory the old generic fallback
    got right for agy.

    A plugin is ENABLED iff it still carries ``plugin.json``: ``agy plugin
    disable`` renames that file to ``plugin.json.disabled`` and changes nothing
    else — ``config/import_manifest.json`` keeps listing the plugin (so does
    ``agy plugin list``) and the ``skills/`` tree stays on disk. The manifest is
    therefore NOT a usable enabled-signal; the manifest file's name is.

    :param ctx: Session discovery context. ``home`` is the real user home, which
        is truthful for every source above even though agy runs under a
        bridge-owned ``--gemini_dir``: the plugin and home skill trees are
        linked back to the real home by ``_seed_isolated_agy_plugins`` /
        ``_seed_isolated_agy_skills``; the workspace tree is not under the Gemini
        dir at all; and agy recreates its builtins in whatever Gemini dir it is
        launched with. Anything listed here therefore resolves in-session — a
        menu entry agy could not expand would just fail, since a native session
        sends ``/name`` to the CLI as plaintext.
    :returns: ``(directory, namespace)`` pairs; ``namespace`` is ``None`` for
        every source except plugins.
    """
    gemini = ctx.home / ".gemini"
    dirs: list[tuple[Path, str | None]] = []
    for root in ctx.roots:
        workspace_skills = root / ".agents" / "skills"
        if workspace_skills.is_dir():
            dirs.append((workspace_skills, None))
    for bare in (
        gemini / "antigravity-cli" / "skills",
        gemini / "skills",
        gemini / "config" / "skills",
    ):
        if bare.is_dir():
            dirs.append((bare, None))
    plugins_root = gemini / "config" / "plugins"
    try:
        plugins = sorted(plugins_root.iterdir()) if plugins_root.is_dir() else []
    except OSError as exc:
        # An unreadable plugins dir must not 500 the /skills endpoint.
        _log.warning("Skipping unreadable agy plugins dir %s: %s", plugins_root, exc)
        plugins = []
    for plugin in plugins:
        if not (plugin / "plugin.json").is_file():
            continue  # absent or renamed to plugin.json.disabled
        skills_dir = plugin / "skills"
        if skills_dir.is_dir():
            dirs.append((skills_dir, plugin.name))
    builtin = gemini / "antigravity-cli" / "builtin" / "skills"
    if builtin.is_dir():
        dirs.append((builtin, None))
    return dirs


def antigravity_host_skills(ctx: SkillSourceContext) -> list[SkillSpec]:
    """
    agy's workspace, home, plugin and builtin skills.

    agy owns a host-skill mechanism (a ``/skills`` TUI listing backed by
    :func:`_agy_skill_dirs`), and unlike Pi's that mechanism is enumerable — so
    agy gets a real provider rather than a no-op. It deliberately does NOT
    compose with :func:`_generic_host_skills` (the way ``claude`` does): the
    generic walk sources ``~/.claude/skills``, which are Claude's, not agy's.
    The menu lists what this agent actually has, matching codex/cursor.

    Honors ``skills_filter`` (``"none"`` hermetic, ``"all"`` everything, a list
    selecting by the surfaced name). Names match what agy's TUI accepts —
    ``<plugin>:<skill>`` for plugin skills, bare elsewhere — because a native
    session's ``/name`` is sent to the vendor CLI as plaintext for it to expand
    (there is no server-side resolve+inject on this path), so a label agy does
    not recognise would simply fail.

    :param ctx: Session discovery context.
    :returns: Parsed skills; unparseable ones are skipped (best-effort).
    """
    if ctx.skills_filter == "none":
        return []
    filter_names: set[str] | None = (
        set(ctx.skills_filter) if isinstance(ctx.skills_filter, list) else None
    )
    out: list[SkillSpec] = []
    for skills_dir, namespace in _agy_skill_dirs(ctx):
        try:
            children = sorted(skills_dir.iterdir())
        except OSError as exc:
            _log.warning("Skipping unreadable agy skills dir %s: %s", skills_dir, exc)
            continue
        for child in children:
            if not child.is_dir() or not (child / "SKILL.md").is_file():
                continue
            try:
                spec = _parse_skill(child / "SKILL.md")
            except (OmnigentError, OSError):  # best-effort discovery
                continue
            # agy is not confirmed to invoke by directory, so keep its frontmatter-name keying.
            base = spec.display_name or spec.name
            name = base if namespace is None else f"{namespace}:{base}"
            if filter_names is not None and name not in filter_names:
                continue
            out.append(replace(spec, name=name, display_name=None))
    return out


def pi_host_skills(ctx: SkillSourceContext) -> list[SkillSpec]:
    """Discover enabled Pi host skills using Pi's own offline resource loader.

    Pi loads bundled skills via ``--skill`` (already carried by ``spec.skills``)
    and auto-discovers global, workspace, configured-path, and installed-package
    skills at runtime when ``skills_filter == "all"``. For ``"none"`` and
    named-list filters, the Pi executor passes ``--no-skills`` so host
    auto-discovery is suppressed; this provider matches that boundary by
    returning ``[]`` for those filters.

    Returned entries are named ``skill:<pi_name>`` so selecting a skill in the
    composer emits ``/skill:<pi_name>`` matching Pi's invocation syntax and
    preserving Pi's frontmatter naming and precedence rules.

    :param ctx: Session discovery context.
    :returns: Enabled Pi host skills in Pi precedence order, or ``[]`` (with a
        warning appended to ``ctx.warnings`` when discovery is unavailable).
    """
    from omnigent.spec.pi_skill_sources import discover_pi_host_skills

    return discover_pi_host_skills(ctx)


def devin_host_skills(ctx: SkillSourceContext) -> list[SkillSpec]:
    """Devin skills: whatever ``devin skills list`` reports as user-invocable.

    Devin loads slash-command skills from its own dirs (``~/.config/devin/skills``,
    ``~/.agents/skills``, ``.devin/skills``, …) *and* from Claude Code's
    ``.claude/skills`` for compatibility, with its own precedence — more than any
    single dir walk here would faithfully reproduce. So the menu is sourced
    authoritatively from the CLI itself, matching exactly the ``/`` commands the
    Devin terminal offers.

    Native only (the wrap types ``/name`` into the real Devin TUI). Best-effort:
    a missing CLI, a non-zero exit, a timeout, or unparseable output yields no
    host skills rather than raising — the bundled skills still show.

    :param ctx: Session discovery context; the first root is the CLI's cwd.
    :returns: One :class:`SkillSpec` per user-invocable Devin skill.
    """
    if not ctx.is_native:
        return []
    root = ctx.roots[0] if ctx.roots else ctx.home
    try:
        proc = subprocess.run(
            ["devin", "skills", "list", "--json", "--trigger", "user"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # best-effort discovery
        _log.debug("devin skills list failed to run: %s", exc)
        return []
    if proc.returncode != 0:
        _log.debug("devin skills list exited %d: %s", proc.returncode, proc.stderr[:200])
        return []
    try:
        entries = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return []
    if not isinstance(entries, list):
        return []
    out: list[SkillSpec] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue
        description = entry.get("description")
        base_dir = entry.get("base_dir")
        out.append(
            SkillSpec(
                name=name,
                description=description if isinstance(description, str) else "",
                content="",
                skill_dir=Path(base_dir) if isinstance(base_dir, str) and base_dir else None,
                user_invocable=True,
            )
        )
    return out


# Keyed by harness family (see _harness_family). A harness with no entry
# (qwen, openai-agents, the in-process antigravity SDK, …) falls through to
# _generic_host_skills in resolve_harness_skills — the ~/.claude/skills walk,
# whose skills omnigent resolves+injects regardless of vendor.
#
# The dividing line is whether the harness owns a host-skill mechanism:
#
#   no mechanism -> generic walk (omnigent injects the skill text)
#   mechanism    -> dedicated provider listing what the agent actually loads
#                   (claude, codex, cursor, devin, pi, antigravity/agy)
#
# agy moved from the first row to the second when it gained plugin + builtin
# skills; it is enumerable (see antigravity_host_skills), so it lists its own.
# pi uses the installed Pi package's offline resource resolver so discovery
# matches Pi's own settings, packages, frontmatter naming, and precedence.
_SKILL_SOURCES: dict[str | None, SkillSource] = {
    "claude": claude_host_skills,
    "codex": codex_host_skills,
    "cursor": cursor_host_skills,
    "devin": devin_host_skills,
    "pi": pi_host_skills,
    "antigravity": antigravity_host_skills,
}

"""Authoritative offline host skill discovery for the Pi harness."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

from omnigent._platform import resolve_cli_binary
from omnigent.harness_startup_config import resolve_harness_path
from omnigent.spec.types import SkillSpec

if TYPE_CHECKING:
    from omnigent.spec.skill_sources import SkillSourceContext

_log = logging.getLogger(__name__)

_DISCOVERY_TIMEOUT_SECONDS = 5
_PI_RESOURCE_LINKS = ("skills", "npm", "git")
_ALLOWED_HELPER_WARNINGS = frozenset(
    {
        "Pi global settings could not be read",
        "Pi project settings could not be read",
        "one or more Pi skill sources could not be read",
    }
)


def _report_warning(message: str, warnings: list[str] | None) -> None:
    """Record a sanitized discovery warning in the host log and caller's menu warnings."""
    _log.warning("%s", message)
    if warnings is not None and message not in warnings:
        warnings.append(message)


def _report_unavailable(summary: str, warnings: list[str] | None) -> list[SkillSpec]:
    """Omit Pi host skills and explain why in the host log and caller's menu warnings."""
    _report_warning(f"Pi host skills unavailable: {summary}.", warnings)
    return []


def _resolve_pi_dist_dir(executable: str) -> Path | None:
    """Locate the installed Pi package's ``dist/`` directory from its CLI binary."""
    cli = Path(executable).resolve()
    dist = next((parent for parent in cli.parents if parent.name == "dist"), cli.parent)
    core = dist / "core"
    if all(
        (core / filename).is_file()
        for filename in ("settings-manager.js", "package-manager.js", "skills.js")
    ):
        return dist
    if (dist / "index.js").is_file():
        return dist
    return None


def _resolve_agent_dir(ctx: SkillSourceContext, cwd: Path) -> Path:
    """Return the effective global Pi agent directory for *ctx* and *cwd*."""
    if ctx.pi_agent_dir is None:
        return ctx.home / ".pi" / "agent"
    agent_dir = ctx.pi_agent_dir.expanduser()
    return cwd / agent_dir if not agent_dir.is_absolute() else agent_dir


def _compose_claude_plugin_agent_dir(
    agent_root: Path, temp_dir: Path, warnings: list[str] | None
) -> Path:
    """Build a read-only-safe temporary agent dir with bridged Claude plugin resources.

    Mirrors ``prepare_managed_pi_agent_dir``'s settings relocation and optional
    ``pi_claude_plugins`` bridging without touching the user's agent dir or
    syncing unrelated MCP state.
    """
    from omnigent.inner.pi_claude_plugins import add_claude_plugin_resources
    from omnigent.inner.pi_settings import _relocate_resource_settings

    resolved_root = Path(os.path.abspath(agent_root.expanduser()))
    settings_path = resolved_root / "settings.json"
    raw_settings: dict[str, object] = {}
    try:
        loaded = json.loads(settings_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        loaded = {}
    except (OSError, ValueError):
        loaded = None
    if isinstance(loaded, dict):
        raw_settings = loaded
    else:
        _report_warning(
            "Pi host skills incomplete: Pi global settings could not be read.", warnings
        )

    settings = _relocate_resource_settings(raw_settings, resolved_root, temp_dir.absolute())
    settings = add_claude_plugin_resources(settings, temp_dir.absolute())
    (temp_dir / "settings.json").write_text(
        json.dumps(settings, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    for name in _PI_RESOURCE_LINKS:
        source = resolved_root / name
        target = temp_dir / name
        try:
            if source.exists():
                target.symlink_to(source, target_is_directory=source.is_dir())
        except OSError:
            _report_warning(
                "Pi host skills incomplete: one or more Pi skill sources could not be read.",
                warnings,
            )
    return temp_dir


def _run_discovery_helper(
    *,
    node: str,
    dist_dir: Path,
    cwd: Path,
    agent_dir: Path,
    home: Path,
    warnings: list[str] | None,
) -> tuple[list[object], list[str]] | None:
    """Run the bundled Node helper against the installed Pi package in offline mode."""
    helper = files("omnigent.resources.pi").joinpath("skill_discovery.cjs")
    env = {
        **os.environ,
        "HOME": str(home),
        "PI_OFFLINE": "1",
        "PI_CODING_AGENT_DIR": str(agent_dir),
    }
    payload = json.dumps({"cwd": str(cwd), "agentDir": str(agent_dir)})
    try:
        proc = subprocess.run(
            [node, str(helper), str(dist_dir)],
            input=payload,
            cwd=str(cwd) if cwd.is_dir() else None,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_DISCOVERY_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        _report_unavailable(f"Pi skill discovery timed out after {exc.timeout:g}s", warnings)
        return None
    except UnicodeDecodeError:
        _report_unavailable("Pi skill discovery returned unreadable output", warnings)
        return None
    except (OSError, subprocess.SubprocessError):
        # Do not include exception text or stderr: diagnostics can carry local config paths.
        _report_unavailable("Pi skill discovery could not be run", warnings)
        return None
    if proc.returncode != 0:
        _report_unavailable(f"Pi skill discovery exited {proc.returncode}", warnings)
        return None
    try:
        decoded = json.loads(proc.stdout)
    except (ValueError, TypeError):
        _report_unavailable("Pi skill discovery returned unreadable output", warnings)
        return None
    entries = decoded.get("skills") if isinstance(decoded, dict) else None
    if not isinstance(entries, list):
        _report_unavailable("Pi skill discovery returned unreadable output", warnings)
        return None
    raw_warnings = decoded.get("warnings") if isinstance(decoded, dict) else None
    helper_warnings: list[str] = []
    if isinstance(raw_warnings, list):
        for item in raw_warnings:
            if isinstance(item, str) and item in _ALLOWED_HELPER_WARNINGS:
                helper_warnings.append(item)
    return entries, helper_warnings


def _parse_pi_skill_entries(entries: list[object]) -> list[SkillSpec]:
    """Convert validated helper payload entries into Pi ``skill:<name>`` specs."""
    out: list[SkillSpec] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        name = raw_name.strip()
        command_name = name if name.startswith("skill:") else f"skill:{name}"
        description = entry.get("description")
        content = entry.get("content")
        file_path_raw = entry.get("filePath")
        base_dir_raw = entry.get("baseDir")
        user_invocable = entry.get("userInvocable") is not False
        skill_dir: Path | None = None
        if (
            isinstance(file_path_raw, str)
            and file_path_raw
            and Path(file_path_raw).name == "SKILL.md"
            and isinstance(base_dir_raw, str)
            and base_dir_raw
        ):
            skill_dir = Path(base_dir_raw)
        out.append(
            SkillSpec(
                name=command_name,
                description=description if isinstance(description, str) else "",
                content=content if isinstance(content, str) else "",
                skill_dir=skill_dir,
                user_invocable=user_invocable,
                display_name=None,
            )
        )
    return out


def discover_pi_host_skills(ctx: SkillSourceContext) -> list[SkillSpec]:
    """Discover enabled Pi host skills for *ctx* using Pi's offline resource loaders.

    Honors the Pi executor's ``skills_filter`` boundary: ``"none"`` and
    named-list filters pass ``--no-skills`` at launch (suppressing host
    auto-discovery), so this provider lists host skills only for ``"all"``.

    :param ctx: Session discovery context.
    :returns: Enabled Pi host skills named ``skill:<pi_name>`` in Pi's own
        precedence order, or ``[]`` (with a warning in ``ctx.warnings`` when
        unavailable).
    """
    if ctx.skills_filter != "all":
        return []

    executable = resolve_cli_binary(resolve_harness_path("pi-native") or "pi")
    if executable is None:
        return _report_unavailable("Pi CLI is not installed or not on PATH", ctx.warnings)
    node = shutil.which("node")
    if node is None:
        return _report_unavailable("Node.js is not installed or not on PATH", ctx.warnings)
    dist_dir = _resolve_pi_dist_dir(executable)
    if dist_dir is None:
        return _report_unavailable(
            "installed Pi package does not expose skill discovery modules", ctx.warnings
        )

    cwd = ctx.roots[0] if ctx.roots else ctx.home
    agent_dir = _resolve_agent_dir(ctx, cwd)

    from omnigent.server.feature_flags import Feature, resolve_feature_flags

    # Claude plugin skills are bridged only into a managed Pi agent dir. A native
    # session may run on Pi's own login or explicit provider args, which skip that
    # preparation, and a native menu selection is typed into Pi as plain text. So
    # native catalogs list only what Pi loads from the user's own agent dir.
    if not ctx.is_native and resolve_feature_flags().enabled(Feature.PI_CLAUDE_PLUGINS):
        try:
            with tempfile.TemporaryDirectory(prefix="omnigent-pi-skills-") as tmp_dir:
                composed_dir = _compose_claude_plugin_agent_dir(
                    agent_dir, Path(tmp_dir), ctx.warnings
                )
                result = _run_discovery_helper(
                    node=node,
                    dist_dir=dist_dir,
                    cwd=cwd,
                    agent_dir=composed_dir,
                    home=ctx.home,
                    warnings=ctx.warnings,
                )
        except OSError:
            return _report_unavailable(
                "Pi discovery agent directory could not be prepared", ctx.warnings
            )
    else:
        result = _run_discovery_helper(
            node=node,
            dist_dir=dist_dir,
            cwd=cwd,
            agent_dir=agent_dir,
            home=ctx.home,
            warnings=ctx.warnings,
        )

    if result is None:
        return []
    entries, helper_warnings = result
    for warning in helper_warnings:
        _report_warning(f"Pi host skills incomplete: {warning}.", ctx.warnings)
    return _parse_pi_skill_entries(entries)

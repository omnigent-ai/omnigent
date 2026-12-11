"""Select installed Claude shell wrappers without changing terminal environments."""

from __future__ import annotations

import functools
import json
import logging
import os
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path

from omnigent.mcp_disabled_servers import McpStrictModeError, _claude_inherited_settings_paths

_logger = logging.getLogger(__name__)
CLAUDE_SHELL_ENV = "CLAUDE_CODE_SHELL"
REAL_SHELL_ENV = "OMNIGENT_CLAUDE_REAL_SHELL"
_SHELLS = Path(__file__).resolve().with_name("shells")


def claude_shell_launch_env(
    environ: Mapping[str, str],
    *,
    cwd: Path | None,
    claude_args: Sequence[str],
    flag_env: Mapping[str, object],
) -> dict[str, str]:
    """Resolve shell variables from enabled disk settings, then invocation settings."""
    from omnigent.harnesses.claude_native.caller_settings import (
        _CLAUDE_REQUIRED_VALUE_FLAGS,
        _read_caller_settings,
    )
    from omnigent.mcp_disabled_servers import _canonical_git_root
    from omnigent.onboarding.ambient import claude_user_settings_path

    selected = None
    tokens = iter(claude_args)
    for token in tokens:
        if token == "--":
            break
        if token == "--setting-sources":
            selected = next(tokens, "")
        elif token.startswith("--setting-sources="):
            selected = token.partition("=")[2]
        elif token in _CLAUDE_REQUIRED_VALUE_FLAGS or token == "--settings":
            # Required option values can look like source restrictions.
            next(tokens, None)
    sources = (
        {"user", "project", "local"}
        if selected is None
        else {source.strip() for source in selected.split(",")}
    )
    paths: list[Path] = []
    if cwd is not None:
        cwd = cwd.resolve()
        if "user" in sources:
            paths.append(claude_user_settings_path(cwd, environ))
        if "project" in sources:
            paths.append(cwd / ".claude" / "settings.json")
        if "local" in sources:
            # Claude 2.1.325 reads project settings at cwd. Local settings use an
            # owned canonical Git root, overriding the legacy cwd-local file.
            paths.append(cwd / ".claude" / "settings.local.json")
            root = _canonical_git_root(cwd)
            if (
                root is not None
                and root.resolve() != Path(environ.get("HOME", "~")).expanduser().resolve()
            ):
                try:
                    owned = hasattr(os, "geteuid") and all(
                        path.lstat().st_uid == os.geteuid()
                        for path in (root, root / ".git", root / ".claude")
                        if path.exists()
                    )
                except OSError:
                    owned = False
                if owned:
                    paths.append(root / ".claude" / "settings.local.json")
    result = dict(environ)

    def apply(values: object) -> None:
        if not isinstance(values, Mapping):
            return
        for key in (CLAUDE_SHELL_ENV, "SHELL", "PATH"):
            value = values.get(key)
            if isinstance(value, (str, int, float, bool)):
                text = str(value).lower() if isinstance(value, bool) else str(value)
                if "\0" not in text:
                    result[key] = text

    # Managed env is applied after flag settings by Claude itself. Never copy it
    # into our flags: a managed shell must remain authoritative and unwrapped.
    for path in dict.fromkeys(paths):
        try:
            settings = json.loads(_read_caller_settings(path))
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(settings, dict):
            apply(settings.get("env"))
    apply(flag_env)
    return result


def _real_shell(environ: Mapping[str, str], *, cwd: Path | None = None) -> str | None:
    """Resolve a bash or zsh from the effective launch environment only."""

    def usable(candidate: str) -> str | None:
        path = Path(candidate)
        if not path.is_absolute() or not any(name in path.name for name in ("bash", "zsh")):
            return None
        try:
            resolved = path.resolve(strict=True)
            if (
                resolved.is_relative_to(_SHELLS)
                or not resolved.is_file()
                or not os.access(resolved, os.X_OK)
            ):
                return None
            if any(
                resolved.samefile(wrapper)
                for wrapper in (_SHELLS / "bash", _SHELLS / "zsh")
                if wrapper.is_file()
            ):
                return None
        except (OSError, RuntimeError):
            return None
        # Invocation names such as rbash carry shell restrictions.
        return candidate

    for candidate in (environ.get(CLAUDE_SHELL_ENV), environ.get("SHELL")):
        if candidate and (found := usable(candidate)):
            return found
    search = environ.get("PATH")
    if not search:
        return None
    directories = []
    for directory in search.split(os.pathsep):
        path = Path(directory)
        if not path.is_absolute():
            if cwd is None:
                continue
            path = cwd / path
        directories.append(str(path))
    search = os.pathsep.join(directories)
    if not search:
        return None
    preferred = ("bash", "zsh") if "bash" in environ.get("SHELL", "") else ("zsh", "bash")
    for name in preferred:
        found = shutil.which(name, path=search)
        if found and (real := usable(found)):
            return real
    return None


@functools.cache
def _warn_disabled(reason: str) -> None:
    _logger.warning("Claude empty-stdin wrapper disabled: %s", reason)


def claude_empty_stdin_env(
    environ: Mapping[str, str], *, cwd: Path | None = None
) -> dict[str, str]:
    """Select an executable package script in Claude settings, or keep its current behavior."""
    if os.name != "posix":
        return {}
    from omnigent.onboarding.ambient import read_claude_managed_settings

    try:
        managed_paths = _claude_inherited_settings_paths(
            cwd or Path.cwd(), "claude-native", environ, ()
        )
    except McpStrictModeError:
        _warn_disabled("managed settings sources could not be enumerated")
        return {}
    for path in managed_paths:
        managed = read_claude_managed_settings((path,))
        managed_env = managed.get("env") if managed else None
        if isinstance(managed_env, Mapping) and any(
            key in managed_env for key in (CLAUDE_SHELL_ENV, "SHELL", "PATH")
        ):
            # Policy must not replace the wrapper and strand its real-shell variable.
            return {}
    real = _real_shell(environ, cwd=cwd)
    if real is None:
        _warn_disabled("the launch environment has no resolvable bash or zsh")
        return {}
    wrapper = _SHELLS / ("zsh" if "zsh" in Path(real).name else "bash")
    if not wrapper.is_file() or not os.access(wrapper, os.X_OK):
        _warn_disabled(f"the installed script is not a regular executable file: {wrapper}")
        return {}
    return {CLAUDE_SHELL_ENV: str(wrapper), REAL_SHELL_ENV: real}

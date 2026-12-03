"""Read-only host launch settings for the selected user-owned host."""

from __future__ import annotations

import getopt
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from omnigent._platform import resolve_cli_binary
from omnigent.config import load_global_config
from omnigent.harness_aliases import canonicalize_harness
from omnigent.harness_startup_config import resolve_harness_config

SUPPORTED_HARNESSES = {"claude-native", "codex-native"}


# ``env -S`` expands only the braced form.
_ENV_VARIABLE_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
# ``env -S`` word separators; other whitespace, such as U+00A0, stays in a word.
_ENV_SPLIT_SEPARATORS = " \t\n"
# Newer ``env`` releases also split on these; older ones keep them in a word.
_ENV_UNMODELED_SEPARATORS = "\v\f\r"


class HarnessEnvironment(BaseModel):
    model_config = ConfigDict(strict=True)

    inherit: bool
    variables: dict[str, str]
    unset: list[str]


class HarnessStartup(BaseModel):
    """Launch metadata returned through the owner-only host API."""

    model_config = ConfigDict(strict=True)

    command: str
    resolved_path: str | None
    command_source: Literal["env", "config", "default"]
    arg_count: int = Field(ge=0)
    # None identifies an older host that reports only arg_count.
    args: list[str] | None = None
    configured_command: str | None = None
    configured_args: list[str] | None = None
    environment: HarnessEnvironment | None = None


@dataclass(frozen=True)
class ClaudeLaunchCheck:
    """Launch check result; host-side ``outer_present`` never proves pane readiness."""

    command: str
    status: Literal["outer_present", "available", "missing", "deferred"]
    reason: str | None = None
    resolved_path: str | None = None


def describe_harness_startup(harness: str) -> HarnessStartup:
    """Describe host defaults for web launches; workspace overrides may differ."""
    from omnigent.host.connect import _build_runner_env

    harness = canonicalize_harness(harness) or harness
    if harness not in SUPPORTED_HARNESSES:
        raise ValueError("launch settings are not reported for this harness")
    _, overrides = resolve_harness_config(load_global_config())
    entry = overrides.get(harness, {})
    env = _build_runner_env(
        os.environ, server_url="", runner_id="", binding_token="", workspace="", parent_pid=0
    )
    name = harness.removesuffix("-native")
    path = env.get("PATH", os.defpath)
    override = env.get(f"OMNIGENT_{name.upper()}_PATH", "").strip()
    command = entry.get("command", name)
    source: Literal["env", "config", "default"] = "config" if "command" in entry else "default"
    # Claude uses env before config; Codex uses config before a resolvable env override.
    if override and (
        harness == "claude-native"
        or (
            "command" not in entry
            and (
                shutil.which(override, path=path)
                or (os.path.isfile(override) and os.access(override, os.X_OK))
            )
        )
    ):
        command, source = override, "env"
    args = entry.get("args", [])
    environment = HarnessEnvironment(inherit=True, variables={}, unset=[])
    unwrapped = _unwrap_env(command, args, path)
    if unwrapped is not None:
        command, args, path, environment = unwrapped
        # env searches only its effective PATH, never our extra install directories.
        resolved = shutil.which(command, path=path)
    else:
        if Path(command).name == "env":
            environment = None
        resolved = resolve_cli_binary(command, which=lambda cmd: shutil.which(cmd, path=path))
    return HarnessStartup(
        command=command,
        resolved_path=resolved,
        command_source=source,
        arg_count=len(args),
        args=args,
        configured_command=entry.get("command"),
        configured_args=entry.get("args", []),
        environment=environment,
    )


def configured_claude_launch_preflight(
    workspace: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> ClaudeLaunchCheck | None:
    """Check only context-invariant facts about a configured Claude command.

    The final terminal environment applies per-session overrides, terminal
    exclusions, and sandbox filtering. The terminal launch checks those facts
    after assembling the pane environment; this host check never runs wrappers.
    """
    from omnigent.harness_startup_config import resolve_harness_startup

    env = os.environ if environ is None else environ
    _, command, _ = resolve_harness_startup(
        "claude-native", default="claude", workspace=workspace, environ=env
    )
    if command == "claude":
        return None
    if not os.path.isabs(command):
        return ClaudeLaunchCheck(command, "deferred")
    if not os.path.isfile(command) or not os.access(command, os.X_OK):
        if workspace is not None and not workspace.is_dir():
            try:
                Path(command).relative_to(workspace)
            except ValueError:
                pass
            else:
                return ClaudeLaunchCheck(command, "deferred")
        return ClaudeLaunchCheck(
            command,
            "missing",
            f"configured launch command {command!r} was not found",
        )
    if Path(command).name == "env":
        return ClaudeLaunchCheck(command, "deferred")
    return ClaudeLaunchCheck(command, "outer_present")


def env_wrapper_environment(
    command: str, args: list[str], environ: Mapping[str, str] | None = None
) -> HarnessEnvironment | None:
    """
    Return the environment changes an ``env`` wrapper launch applies.

    :param command: Configured harness command, e.g. ``"env"`` or ``"claude"``.
    :param args: Arguments passed to *command*, e.g.
        ``["CLAUDE_CONFIG_DIR=/srv/claude", "claude"]``.
    :param environ: Environment the wrapper starts from, used to expand
        ``${NAME}`` in ``-S`` strings; ``None`` treats such strings as unparsed.
    :returns: The wrapper's ``-i``/``-``/``-u``/``-S``/assignment changes, or
        ``None`` when *command* is not a parseable ``env`` wrapper (e.g. it
        uses ``-v``) or runs another ``env``. A ``-C``/``--chdir`` directory
        is reported by :func:`env_wrapper_chdir`.
    """
    parsed = _parse_env_wrapper(command, args, environ)
    return parsed[0] if parsed is not None else None


def env_wrapper_chdir(
    command: str, args: list[str], environ: Mapping[str, str] | None = None
) -> str | None:
    """
    Return the directory an ``env -C``/``--chdir`` wrapper changes into.

    :param command: Configured harness command, e.g. ``"env"``.
    :param args: Arguments passed to *command*, e.g.
        ``["--chdir=/srv/repo", "claude"]``.
    :param environ: Environment the wrapper starts from; see
        :func:`env_wrapper_environment`.
    :returns: The last ``-C``/``--chdir`` value, e.g. ``"/srv/repo"``, or
        ``None`` when there is none or the wrapper is not parseable.
    """
    parsed = _parse_env_wrapper(command, args, environ)
    return parsed[1] if parsed is not None else None


def _parse_env_wrapper(
    command: str, args: list[str], environ: Mapping[str, str] | None
) -> tuple[HarnessEnvironment, str | None, str, list[str]] | None:
    """
    Parse one ``env`` wrapper layer.

    :param command: Configured harness command, e.g. ``"env"``.
    :param args: Arguments passed to *command*.
    :param environ: Environment the wrapper starts from, or ``None``.
    :returns: The wrapper's environment changes, last ``-C`` directory,
        executable and arguments, or ``None`` when *command* is not a
        parseable ``env`` wrapper or its command is another ``env``, whose
        changes are not modeled.
    """
    chdirs: list[str] = []
    try:
        normalized = _normalize_env_wrapper_args(args, chdirs, environ)
    except ValueError:
        return None
    unwrapped = _unwrap_env(command, normalized, os.defpath)
    if unwrapped is None or Path(unwrapped[0]).name == "env":
        return None
    return unwrapped[3], (chdirs[-1] if chdirs else None), unwrapped[0], unwrapped[1]


def env_wrapper_command(
    command: str, args: list[str], environ: Mapping[str, str] | None = None
) -> tuple[str, list[str]] | None:
    """Return the executable and arguments after a supported single env wrapper."""
    parsed = _parse_env_wrapper(command, args, environ)
    return (parsed[2], parsed[3]) if parsed is not None else None


def env_wrapper_launch_problem(
    command: str,
    args: list[str],
    *,
    environ: Mapping[str, str],
    cwd: Path,
) -> str | None:
    """Describe an unusable command or working directory inside a supported env wrapper."""
    check = _env_wrapper_launch_check(command, args, environ=environ, cwd=cwd, probe_version=False)
    return check.reason if check.status == "missing" else None


def _env_wrapper_launch_check(
    command: str,
    args: list[str],
    *,
    environ: Mapping[str, str],
    cwd: Path,
    probe_version: bool = True,
) -> ClaudeLaunchCheck:
    parsed = _parse_env_wrapper(command, args, environ)
    if parsed is None:
        if _env_wrapper_has_no_executable(command, args, environ):
            return ClaudeLaunchCheck(
                command, "missing", "configured launch wrapper has no executable"
            )
        return ClaudeLaunchCheck(command, "deferred")
    environment, chdir, inner_command, _ = parsed
    effective_cwd = cwd
    if chdir is not None:
        effective_cwd = (cwd / chdir).resolve()
        if not chdir or not effective_cwd.is_dir() or not os.access(effective_cwd, os.X_OK):
            return ClaudeLaunchCheck(
                command,
                "missing",
                f"configured launch working directory {str(effective_cwd)!r} is unavailable",
            )
    effective_env: dict[str, str] = dict(environ) if environment.inherit else {}
    for name in environment.unset:
        effective_env.pop(name, None)
    effective_env.update(environment.variables)
    path = os.pathsep.join(
        entry if os.path.isabs(entry) else str(effective_cwd / entry)
        for entry in effective_env.get("PATH", os.defpath).split(os.pathsep)
    )
    lookup = (
        str(effective_cwd / inner_command)
        if os.path.dirname(inner_command) and not os.path.isabs(inner_command)
        else inner_command
    )
    resolved = shutil.which(lookup, path=path)
    if resolved is None:
        return ClaudeLaunchCheck(
            inner_command, "missing", f"configured launch command {inner_command!r} was not found"
        )
    return _claude_executable_launch_check(
        inner_command, resolved, effective_env, effective_cwd, probe_version=probe_version
    )


def _claude_executable_launch_check(
    command: str,
    resolved: str,
    environ: Mapping[str, str],
    cwd: Path,
    *,
    probe_version: bool = True,
) -> ClaudeLaunchCheck:
    if Path(command).name != "claude":
        return ClaudeLaunchCheck(command, "available", resolved_path=resolved)
    if not probe_version:
        return ClaudeLaunchCheck(
            command,
            "deferred",
            "CLI version belongs to contained execution",
            resolved_path=resolved,
        )
    from omnigent.onboarding.harness_install import (
        ANTHROPIC_FAMILY,
        READINESS_CLI_PROBE_TIMEOUT_S,
        harness_cli_version_satisfies,
    )

    try:
        supported = harness_cli_version_satisfies(
            ANTHROPIC_FAMILY,
            binary=resolved,
            environ=environ,
            cwd=cwd,
            timeout=READINESS_CLI_PROBE_TIMEOUT_S,
            raise_on_timeout=True,
        )
    except subprocess.TimeoutExpired:
        return ClaudeLaunchCheck(command, "deferred", "Claude version probe did not respond")
    if not supported:
        return ClaudeLaunchCheck(
            command,
            "missing",
            "configured Claude executable does not satisfy its supported version range",
        )
    return ClaudeLaunchCheck(command, "available", resolved_path=resolved)


def claude_terminal_launch_check(
    command: str,
    args: list[str],
    *,
    environ: Mapping[str, str],
    cwd: Path,
    probe_version: bool = True,
) -> ClaudeLaunchCheck:
    """Check the final launch context; active sandboxes must disable host-side probes."""
    if Path(command).name == "env":
        outer = _resolve_terminal_command(command, environ, cwd, probe_version=probe_version)
        if outer.status != "available":
            return outer
        inner = _env_wrapper_launch_check(
            command, args, environ=environ, cwd=cwd, probe_version=probe_version
        )
        return replace(inner, resolved_path=outer.resolved_path)
    return _resolve_terminal_command(command, environ, cwd, probe_version=probe_version)


def _resolve_terminal_command(
    command: str,
    environ: Mapping[str, str],
    cwd: Path,
    *,
    probe_version: bool = True,
) -> ClaudeLaunchCheck:
    """Resolve one terminal executable without changing process-global state."""
    home = environ.get("HOME")
    if os.path.dirname(command) and not os.path.isabs(command):
        command = str(cwd / command)
    path = os.pathsep.join(
        entry if os.path.isabs(entry) else str(cwd / entry)
        for entry in environ.get("PATH", os.defpath).split(os.pathsep)
    )
    fallback_home = Path(home) if home else None
    on_path = shutil.which(command, path=path)
    if on_path is not None:
        return _claude_executable_launch_check(
            command, on_path, environ, cwd, probe_version=probe_version
        )
    if os.path.isabs(command) or os.path.dirname(command):
        return ClaudeLaunchCheck(
            command,
            "missing",
            f"configured launch command {command!r} was not found",
        )
    if fallback_home is not None:
        fallback = resolve_cli_binary(
            command,
            which=lambda candidate: shutil.which(candidate, path=path),
            fallback_home=fallback_home,
        )
        if fallback is not None:
            return ClaudeLaunchCheck(command, "deferred", "command exists outside the pane PATH")
    return ClaudeLaunchCheck(command, "deferred")


def _env_wrapper_has_no_executable(
    command: str,
    args: list[str],
    environ: Mapping[str, str],
) -> bool:
    """Recognize supported env syntax whose expansions leave no command."""
    if Path(command).name != "env":
        return False
    try:
        normalized = _normalize_env_wrapper_args(args, environ=environ)
        _, remaining = getopt.getopt(normalized, "iu:", ["ignore-environment", "unset="])
    except (getopt.GetoptError, ValueError):
        return False
    return all("=" in argument and argument.partition("=")[0] for argument in remaining)


def _normalize_env_wrapper_args(
    args: list[str],
    chdirs: list[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """
    Rewrite env's legacy ``-``, bundled short options, and ``-S`` split strings.

    Split-string words are scanned again, so options inside them apply; see
    :func:`_split_env_string` for the modeled split syntax. ``-C``/``--chdir``
    options are removed and their directories recorded.

    :param args: ``env`` arguments, e.g. ``["-iS", "A=1 claude"]``.
    :param chdirs: Receives each ``-C``/``--chdir`` directory in order, or
        ``None`` to discard them.
    :param environ: Environment ``-S`` strings expand from, or ``None``.
    :returns: Equivalent arguments, e.g. ``["-i", "A=1", "claude"]``.
    :raises ValueError: If a split string has unbalanced quotes or uses
        syntax that POSIX quoting would read differently from ``env``, or an
        option is missing its value.
    """
    pending = list(args)
    normalized: list[str] = []
    recorded = chdirs if chdirs is not None else []
    while pending:
        arg = pending.pop(0)
        if arg == "-":
            # env's legacy spelling of --ignore-environment also ends its options.
            normalized.extend(["-i", "--", *pending])
            break
        if arg == "--chdir":
            if not pending:
                raise ValueError("env --chdir needs a value")
            recorded.append(pending.pop(0))
        elif arg.startswith("--chdir="):
            recorded.append(arg.partition("=")[2])
        elif arg == "--split-string":
            if not pending:
                raise ValueError("env --split-string needs a value")
            pending[:0] = _split_env_string(pending.pop(0), environ)
        elif arg.startswith("--split-string="):
            pending[:0] = _split_env_string(arg.partition("=")[2], environ)
        elif arg == "--unset" and pending:
            normalized.extend([arg, pending.pop(0)])
        elif arg.startswith("--") and arg != "--":
            normalized.append(arg)
        elif arg.startswith("-") and arg != "--":
            _normalize_short_option_cluster(arg, pending, normalized, recorded, environ)
        else:
            normalized.append(arg)
            normalized.extend(pending)
            break
    return normalized


def _normalize_short_option_cluster(
    arg: str,
    pending: list[str],
    normalized: list[str],
    chdirs: list[str],
    environ: Mapping[str, str] | None,
) -> None:
    """
    Expand one short-option cluster such as ``-iS`` or ``-uNAME``.

    :param arg: The cluster, e.g. ``"-iS"``.
    :param pending: Remaining arguments; ``-u``/``-S``/``-C`` values are taken
        from here, and split-string words are pushed back onto it.
    :param normalized: Output arguments, extended in place.
    :param chdirs: Receives a ``-C`` directory.
    :param environ: Environment ``-S`` strings expand from, or ``None``.
    :returns: None.
    :raises ValueError: If ``-u``, ``-S``, or ``-C`` is missing its value.
    """
    cluster = arg[1:]
    for position, flag in enumerate(cluster):
        if flag == "i":
            normalized.append("-i")
            continue
        if flag in ("u", "S", "C"):
            value = cluster[position + 1 :] or (pending.pop(0) if pending else None)
            if value is None:
                raise ValueError(f"env -{flag} needs a value")
            if flag == "u":
                normalized.extend(["-u", value])
            elif flag == "C":
                chdirs.append(value)
            else:
                pending[:0] = _split_env_string(value, environ)
            return
        # Leave unmodeled flags for the parser to reject.
        normalized.append(f"-{cluster[position:]}")
        return


def _split_env_string(value: str, environ: Mapping[str, str] | None) -> list[str]:
    """
    Split an ``env -S`` string the way GNU ``env`` does.

    Words split on unquoted spaces, tabs, and newlines; single quotes keep
    text literal, and ``${NAME}`` expands from *environ* outside single quotes.
    An unset name adds nothing, so a word made only of unset names is dropped,
    while a set but empty name still yields a word. Backslash escapes, ``#``
    comments, bare ``$NAME``, and ``\\v``/``\\f``/``\\r`` have ``env``-specific
    or version-dependent meanings this does not model.

    :param value: Split string, e.g. ``"CLAUDE_CONFIG_DIR=${HOME}/c claude"``.
    :param environ: Environment ``env`` expands from, or ``None`` when unknown.
    :returns: The arguments, e.g. ``["CLAUDE_CONFIG_DIR=/home/user/c", "claude"]``.
    :raises ValueError: If *value* uses an unmodeled form, unbalanced quotes,
        or an expansion without a known *environ*.
    """
    if any(char in value for char in "\\" + _ENV_UNMODELED_SEPARATORS):
        raise ValueError(f"unsupported env -S syntax: {value!r}")
    words: list[str] = []
    current: list[str] = []
    in_word = False
    quote: str | None = None
    index = 0
    while index < len(value):
        char = value[index]
        if quote is None and char in _ENV_SPLIT_SEPARATORS:
            if in_word:
                words.append("".join(current))
                current, in_word = [], False
            index += 1
            continue
        if quote is None and not in_word and char == "#":
            raise ValueError(f"unsupported env -S comment: {value!r}")
        if quote is None and char in "'\"":
            quote, in_word = char, True
        elif char == quote:
            quote = None
        elif char == "$" and quote != "'":
            match = _ENV_VARIABLE_REFERENCE.match(value, index)
            if match is None or environ is None:
                raise ValueError(f"unsupported env -S expansion: {value!r}")
            if match.group(1) in environ:
                current.append(environ[match.group(1)])
                in_word = True
            index = match.end()
            continue
        else:
            current.append(char)
            in_word = True
        index += 1
    if quote is not None:
        raise ValueError(f"unbalanced quote in env -S string: {value!r}")
    if in_word:
        words.append("".join(current))
    return words


def _unwrap_env(
    command: str, args: list[str], path: str
) -> tuple[str, list[str], str, HarnessEnvironment] | None:
    """Separate env assignments and options from the wrapped command."""
    if Path(command).name != "env":
        return None
    try:
        options, remaining = getopt.getopt(args, "iu:", ["ignore-environment", "unset="])
    except getopt.GetoptError:
        return None
    if remaining[:1] == ["-"]:
        return None  # env's legacy -i spelling; keep this wrapper opaque.
    environment = HarnessEnvironment(inherit=True, variables={}, unset=[])
    for option, value in options:
        if option in ("-i", "--ignore-environment"):
            environment.inherit = False
        else:
            environment.unset.append(value)
        if option in ("-i", "--ignore-environment") or value == "PATH":
            path = os.defpath
    for index, arg in enumerate(remaining):
        key, separator, value = arg.partition("=")
        if not separator:
            return arg, remaining[index + 1 :], path, environment
        if not key:
            return None
        environment.variables[key] = value
        if key == "PATH":
            path = value
    return None

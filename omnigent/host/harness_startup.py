"""Read-only host launch settings for the selected user-owned host."""

from __future__ import annotations

import getopt
import os
import re
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, NamedTuple

import yaml
from pydantic import BaseModel, ConfigDict, Field

from omnigent._platform import resolve_cli_binary
from omnigent.config import load_global_config
from omnigent.harness_aliases import canonicalize_harness
from omnigent.harness_startup_config import resolve_harness_config

SUPPORTED_HARNESSES = {"claude-native", "codex-native"}
_NATIVE_CLAUDE_HARNESSES = frozenset({"claude-native", "native-claude"})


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


class EnvWrapperLaunch(NamedTuple):
    environment: HarnessEnvironment
    chdir: str | None
    command: str
    args: list[str]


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


def configured_claude_launcher(harness: str) -> HarnessStartup | None:
    """
    Describe the configured command a native Claude launch runs instead of ``claude``.

    The runner spawns ``harness.claude-native.command``, unwrapping an ``env``
    wrapper to the command it runs. A launcher such as ``claude-wrapper`` installs and
    pins the Claude Code it starts, so that command must resolve, not ``claude``.

    :param harness: A harness id, e.g. ``"claude-native"``.
    :returns: The launch whose ``command`` is the configured executable, e.g.
        ``"claude-wrapper"`` for ``env WRAPPER_MODE=omni claude-wrapper --``, with
        ``resolved_path`` ``None`` when it or its outer ``env`` does not
        resolve. ``None`` for other harnesses, the default ``claude``, an
        ``OMNIGENT_CLAUDE_PATH`` override, a configured ``claude`` path, an
        ``env`` wrapper that cannot be unwrapped, or an unreadable config.
    """
    if harness not in _NATIVE_CLAUDE_HARNESSES:
        return None
    try:
        _, overrides = resolve_harness_config(load_global_config())
        if "command" not in overrides.get("claude-native", {}):
            return None
        startup = describe_harness_startup("claude-native")
    except (OSError, ValueError, yaml.YAMLError):
        return None
    # An ``env`` left here is a wrapper (nested, ``-S``, ``-C``) that may still run Claude Code.
    if startup.command_source != "config" or Path(startup.command).name in {"claude", "env"}:
        return None
    wrapper = startup.configured_command
    if wrapper is not None and wrapper != startup.command and resolve_cli_binary(wrapper) is None:
        return startup.model_copy(update={"command": wrapper, "resolved_path": None})
    return startup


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
        uses ``-v``). Supported nested wrappers are combined. A ``-C``/``--chdir`` directory
        is reported by :func:`env_wrapper_chdir`.
    """
    parsed = env_wrapper_launch(command, args, environ)
    return parsed.environment if parsed is not None else None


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
    :returns: The combined directory of supported layers, e.g. ``"/srv/repo"``, or
        ``None`` when there is none or the wrapper is not parseable.
    """
    parsed = env_wrapper_launch(command, args, environ)
    return parsed.chdir if parsed is not None else None


def env_wrapper_launch(
    command: str, args: list[str], environ: Mapping[str, str] | None = None
) -> EnvWrapperLaunch | None:
    """
    Parse supported ``env`` layers without resolving paths outside the terminal.

    :param command: Configured harness command, e.g. ``"env"``.
    :param args: Arguments passed to *command*.
    :param environ: Environment the wrapper starts from, or ``None``.
    :returns: Combined environment and directory changes, final command and arguments;
        ``None`` for an unsupported wrapper or more than 32 nested layers.
    """
    if Path(command).name != "env":
        return None
    environment = HarnessEnvironment(inherit=True, variables={}, unset=[])
    chdir: str | None = None
    for _ in range(32):
        chdirs: list[str] = []
        try:
            normalized = _normalize_env_wrapper_args(args, chdirs, environ)
        except ValueError:
            return None
        unwrapped = _unwrap_env(command, normalized, os.defpath)
        if unwrapped is None:
            return None
        command, args, _, layer = unwrapped
        if not layer.inherit:
            environment = HarnessEnvironment(inherit=False, variables={}, unset=[])
        for name in layer.unset:
            environment.variables.pop(name, None)
            if name not in environment.unset:
                environment.unset.append(name)
        environment.variables.update(layer.variables)
        if environ is not None or not layer.inherit:
            environ = dict(environ) if layer.inherit and environ is not None else {}
            for name in layer.unset:
                environ.pop(name, None)
            environ.update(layer.variables)
        if chdirs and chdir != "":
            chdir = str(Path(chdir or ".") / chdirs[-1]) if chdirs[-1] else ""
        if Path(command).name != "env":
            return EnvWrapperLaunch(environment, chdir, command, args)
    return None


def env_wrapper_command(
    command: str, args: list[str], environ: Mapping[str, str] | None = None
) -> tuple[str, list[str]] | None:
    """Return the final executable and arguments after supported env layers."""
    parsed = env_wrapper_launch(command, args, environ)
    return (parsed.command, parsed.args) if parsed is not None else None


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

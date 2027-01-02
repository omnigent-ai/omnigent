"""CLI entry for the native omp harness.

``omnigent omp`` (:func:`run_omp_native`) launches the omp TUI in an
Omnigent terminal: it ensures a local daemon + runner, creates or
resumes the ``omp-native-ui`` session, and attaches this TTY to the
runner-owned tmux pane. omp sessions launched from the web ride the
same machinery through the terminal adapter
(:func:`omnigent.runner.native.orchestration._launch_omp`), which
spawns the omp executable inside the session terminal.

This module also materializes the built-in ``omp-native-ui`` agent spec
(:func:`_materialize_omp_agent_spec`) so the server seeds omp as a
first-class catalog row alongside the other native harnesses. omp rides
pi's RPC protocol, so the spec is pi's spec with omp's name and harness.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory

import click
import yaml

from omnigent._platform import resolve_cli_binary
from omnigent._wrapper_labels import OMP_NATIVE_WRAPPER_VALUE as _OMP_WRAPPER_LABEL_VALUE
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.pi_native.main import (
    NativeHarnessIdentity,
    _normalize_extra_args,
    _preflight_local_tools,
    _run_with_remote_server,
)
from omnigent.native.native_coding_agents import native_shell_terminal_spec
from omnigent.util.json_types import JsonObject as _JsonObject

_AGENT_NAME = "omp-native-ui"
_OMP_PATH_ENV = "OMNIGENT_OMP_PATH"
_DEFAULT_OMP_COMMAND = "omp"
_TERMINAL_NAME = "omp"
_TERMINAL_SESSION_KEY = "main"

OMP_IDENTITY = NativeHarnessIdentity(
    agent_name=_AGENT_NAME,
    wrapper_label=_OMP_WRAPPER_LABEL_VALUE,
    terminal_name=_TERMINAL_NAME,
    terminal_session_key=_TERMINAL_SESSION_KEY,
    display_name="omp",
)


def _find_omp_cli(
    *,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> str | None:
    """
    Return the resolved path to the omp CLI binary, if any.

    Mirrors :func:`omnigent.harnesses.codex_native.main._find_codex_cli`:
    honors the ``OMNIGENT_OMP_PATH`` override (an explicit path or a name
    on ``PATH``), then ``PATH``, then the common global-install ladder, so
    a host daemon with a frozen ``PATH`` still finds an npm-managed omp.

    :param env: Environment mapping to inspect. Defaults to ``os.environ``.
    :param which: PATH-lookup hook for tests; defaults to ``shutil.which``.
    :returns: Absolute executable path, or ``None`` when none resolve.
    """
    env = os.environ if env is None else env
    command = env.get(_OMP_PATH_ENV, "").strip() or _DEFAULT_OMP_COMMAND
    return resolve_cli_binary(command, env_var=None, which=which)


def resolve_omp_executable(
    *,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> str:
    """
    Resolve the native omp executable, raising ``HARNESS_NOT_CONFIGURED``
    when no omp CLI can be found.

    Mirrors :func:`omnigent.harnesses.pi_native.main.resolve_pi_executable`
    but raises :class:`OmnigentError` with ``HARNESS_NOT_CONFIGURED`` (not
    ``click.ClickException``) so the runner's native-terminal error handling
    returns an actionable 412 with the ``OMNIGENT_OMP_PATH`` remedy, matching
    the codex-native harnesses.

    :param env: Environment mapping to inspect. Defaults to ``os.environ``.
    :param which: Resolver hook for tests; defaults to ``shutil.which``.
    :returns: Absolute executable path.
    :raises OmnigentError: With ``HARNESS_NOT_CONFIGURED`` if no omp CLI is available.
    """
    resolved = _find_omp_cli(env=env, which=which)
    if resolved is None:
        raise OmnigentError(
            "Native omp requires the 'omp' CLI on PATH. Install omp "
            "(npm install -g @oh-my-pi/pi-coding-agent), add it to PATH, or "
            f"set {_OMP_PATH_ENV}=/path/to/omp if omp is installed on a PATH "
            "the host daemon didn't inherit (e.g. an npm-managed bin dir).",
            code=ErrorCode.HARNESS_NOT_CONFIGURED,
        )
    return resolved


# Cache for the ``--auto-approve`` feature probe, keyed by executable path
# and the binary's mtime: an omp upgrade changes the mtime and re-probes,
# while repeated launches of the same binary skip the ~15s ``--help``
# subprocess entirely. The probe is a sync subprocess call; callers on the
# event loop must run it via ``asyncio.to_thread`` (see the launch path).
_AUTO_APPROVE_PROBE_CACHE: dict[str, tuple[float, bool]] = {}


def omp_supports_auto_approve(executable: str) -> bool:
    """
    Return ``True`` when the omp CLI at *executable* lists ``--auto-approve``.

    omp errors hard on unknown flags, so the trust pre-accept must be
    feature-detected, not assumed. Fails open — returns ``False`` on any
    probe error so an older omp keeps working without the flag. The result
    is cached per executable path + mtime so the probe runs at most once
    per binary generation.

    A headless runner has no TTY to answer omp's internal tool-approval
    prompts, and ``--no-ui`` only covers extension dialogs, so ``--auto-
    approve`` (which forces omp's ``tools.approvalMode`` to ``yolo``) is
    what a runner-owned session needs. Omnigent stays the approval
    authority: bridged tools are gated server-side.

    :param executable: Resolved path to the omp CLI.
    :returns: ``True`` iff ``omp --help`` advertises ``--auto-approve``.
    """
    try:
        mtime = Path(executable).stat().st_mtime
    except OSError:
        mtime = 0.0
    cached = _AUTO_APPROVE_PROBE_CACHE.get(executable)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    try:
        proc = subprocess.run(
            [executable, "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    # Token-boundary match: a bare substring also fires on prose (the
    # ``--plan-yolo`` help line mentions "auto-approve the plan" without the
    # flag existing) or on a longer flag name. A false positive is a hard
    # spawn error (omp rejects unknown flags), so require the exact token.
    help_text = proc.stdout or ""
    supports = (
        proc.returncode == 0 and re.search(r"--auto-approve(?![\w-])", help_text) is not None
    )
    _AUTO_APPROVE_PROBE_CACHE[executable] = (mtime, supports)
    return supports


def omp_skills_args(skills_filter: str | list[str]) -> list[str]:
    """
    Translate an agent spec's ``skills_filter`` into omp CLI tokens.

    omp exposes three skill knobs: ``--no-skills`` (suppress discovery +
    loading), ``--skills=<globs>`` (comma-separated glob patterns filtering
    the discovered set, e.g. ``git-*,docker``), and ``--skill=<path>``
    (load one skill file/dir explicitly, repeatable; loads under
    ``--no-skills``). The translation uses the first two:

    - ``"all"`` → no flags; omp auto-discovery runs.
    - ``"none"`` → ``["--no-skills"]``; discovery AND loading suppressed.
    - ``list[str]`` → ``["--skills=a,b"]``; entries are glob patterns, so
      a name that matches nothing simply loads no skill — a missing match
      is a no-op, not an error, matching the SDK convention.

    :param skills_filter: ``"all"`` / ``"none"`` / list of skill names
        from the spec.
    :returns: CLI tokens to extend the launch args with; empty for
        ``"all"`` and unknown shapes (omp defaults: auto-discovery on).
    """
    if skills_filter == "all":
        return []
    if skills_filter == "none":
        return ["--no-skills"]
    if isinstance(skills_filter, list):
        names = [name for name in skills_filter if isinstance(name, str)]
        if not names:
            return []
        return [f"--skills={','.join(names)}"]
    # Unknown shape — fall back to omp's defaults (auto-discovery on).
    return []


def run_omp_native(
    *,
    server: str | None,
    session_id: str | None,
    extra_args: tuple[str, ...] | None = None,
    omp_args: tuple[str, ...] | None = None,
    resume_picker: bool = False,
    auto_open_conversation: bool = False,
) -> None:
    """
    Launch the omp TUI in an Omnigent terminal (the ``omnigent omp`` path).

    omp speaks pi's ``--mode rpc`` protocol, so it rides the pi-native
    bridge: the same generated extension and the same daemon-runner launch
    machinery (:func:`omnigent.harnesses.pi_native.main._run_with_remote_server`).
    Only the harness identity differs (agent/bundle name, wrapper label,
    terminal name), carried by :data:`OMP_IDENTITY`.

    Mirrors ``omnigent pi``: ensure a local daemon + runner, create-or-resume
    the ``omp-native-ui`` session (the runner auto-creates the omp terminal),
    then attach this TTY to that runner-owned tmux pane.

    :param server: Resolved Omnigent server URL. ``None`` is an error (the
        CLI must resolve a backend first).
    :param session_id: Optional existing Omnigent conversation id to resume.
    :param omp_args: Raw omp CLI args to persist for the runner-owned TUI.
    :param resume_picker: When ``True``, run the omp-native resume picker.
    :param auto_open_conversation: Open the browser conversation URL on launch.
    :returns: None after the terminal attach session ends.
    """
    omp_args = _normalize_extra_args(
        extra_args=extra_args, legacy_args=omp_args, legacy_param="omp_args"
    )
    _preflight_local_tools()
    if server is None:
        raise click.ClickException(
            "omp requires a resolved Omnigent server URL. The CLI should call "
            "_ensure_backend before run_omp_native."
        )
    with TemporaryDirectory(prefix="omnigent-omp-native-") as tmpdir:
        spec_path = _materialize_omp_agent_spec(Path(tmpdir))
        _run_with_remote_server(
            server.rstrip("/"),
            spec_path,
            session_id=session_id,
            resume_picker=resume_picker,
            pi_args=omp_args,
            auto_open_conversation=auto_open_conversation,
            identity=OMP_IDENTITY,
        )


def _materialize_omp_agent_spec(tmpdir: Path) -> Path:
    """
    Write the terminal-first agent spec used to seed ``omp-native-ui``.

    omp speaks pi's ``--mode rpc`` protocol, so this mirrors
    :func:`omnigent.harnesses.pi_native.main._materialize_pi_agent_spec`
    with omp's name, prompt, and harness. Seeding a built-in row makes
    omp a first-class catalog citizen like the other native harnesses;
    before this, omp reached the picker only as a user-installed agent.

    :param tmpdir: Temporary directory for the generated YAML file.
    :returns: Path to the generated YAML spec.
    """
    yaml_path = tmpdir / f"{_AGENT_NAME}.yaml"
    raw: _JsonObject = {
        "name": _AGENT_NAME,
        "prompt": (
            "OMP is running in the session terminal. Web UI messages are "
            "forwarded into that OMP process through the native extension bridge."
        ),
        "executor": {"harness": "omp-native"},
        "spawn": True,
        "os_env": {
            "type": "caller_process",
            "cwd": ".",
            "sandbox": {"type": "none"},
        },
        # Default shell terminal for the web-UI "+ New shell" affordance;
        # its command follows the user's ``$SHELL`` (zsh/fish/bash).
        "terminals": native_shell_terminal_spec(),
    }
    yaml_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return yaml_path

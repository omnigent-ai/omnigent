"""CLI entry for the native omp harness.

omp sessions are launched by the runner through the terminal adapter
(:func:`omnigent.runner.native.orchestration._launch_omp`), which
spawns the omp executable inside the session terminal. There is no
``omnigent omp`` CLI command yet; this module exists so the provider
seam's ``run_native`` hook resolves to something honest instead of a
dangling path. It raises with guidance if the CLI path is ever
exercised.

This module also materializes the built-in ``omp-native-ui`` agent spec
(:func:`_materialize_omp_agent_spec`) so the server seeds omp as a
first-class catalog row alongside the other native harnesses. omp rides
pi's RPC protocol, so the spec is pi's spec with omp's name and harness.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path

import yaml

from omnigent._platform import resolve_cli_binary
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.native.native_coding_agents import native_shell_terminal_spec
from omnigent.util.json_types import JsonObject as _JsonObject

_AGENT_NAME = "omp-native-ui"
_OMP_PATH_ENV = "OMNIGENT_OMP_PATH"
_DEFAULT_OMP_COMMAND = "omp"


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


def run_omp_native(*args: object, **kwargs: object) -> None:
    """
    CLI entry for ``omnigent omp`` — not implemented.

    omp sessions run through the web UI's runner terminal path; a CLI
    launcher would duplicate the terminal spawn without the bridge
    wiring. Raise with guidance instead of silently doing the wrong
    thing.

    :raises NotImplementedError: Always, with the supported path named.
    """
    raise NotImplementedError(
        "omp-native sessions are launched through the omnigent web UI "
        "(the runner spawns the omp executable in the session terminal). "
        "A standalone 'omnigent omp' CLI launcher is not implemented; "
        "use an agent bound to the omp-native harness."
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

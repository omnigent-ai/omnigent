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

from pathlib import Path

import yaml

from omnigent.native.native_coding_agents import native_shell_terminal_spec
from omnigent.util.json_types import JsonObject as _JsonObject

_AGENT_NAME = "omp-native-ui"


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

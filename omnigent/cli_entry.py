"""Console-script entry point for ``omnigent``.

Importing :mod:`omnigent.cli` takes a few hundred milliseconds. This module
imports almost nothing, so work that should overlap that import starts here.
"""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Sequence


def _is_launched_host_start(argv: Sequence[str]) -> bool:
    """Return whether *argv* is a launcher starting a host, e.g. ``host --server <url>``.

    :param argv: Arguments after the program name.
    """
    from omnigent.host.identity_env import HOST_TOKEN_ENV_VAR

    return (
        len(argv) >= 2
        and argv[0] == "host"
        and argv[1].startswith("--server")
        and bool(os.environ.get(HOST_TOKEN_ENV_VAR))
    )


def main() -> None:
    """Run the CLI, first starting a launched host's runner zygote."""
    if sys.argv[1:] == ["--version"] and "OMNIGENT_REQUIRE_WRAPPER" not in os.environ:
        from omnigent.update_check import format_version

        print(format_version())
        return
    with contextlib.suppress(Exception):
        if _is_launched_host_start(sys.argv[1:]):
            from omnigent.host.runner_zygote import prestart_runner_zygote

            prestart_runner_zygote()

    from omnigent.cli import main as cli_main

    cli_main()

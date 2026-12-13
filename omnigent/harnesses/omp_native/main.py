"""CLI entry for the native omp harness.

omp sessions are launched by the runner through the terminal adapter
(:func:`omnigent.runner.native.orchestration._launch_omp`), which
spawns the omp executable inside the session terminal. There is no
``omnigent omp`` CLI command yet; this module exists so the provider
seam's ``run_native`` hook resolves to something honest instead of a
dangling path. It raises with guidance if the CLI path is ever
exercised.
"""

from __future__ import annotations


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


def _materialize_omp_agent_spec(*args: object, **kwargs: object) -> None:
    """
    Agent-spec seeding for omp-native — not implemented yet.

    The omp-native-ui agent is user-installed (agent bundle); seeding
    a built-in spec is future work. Raises so accidental calls surface
    loudly.

    :raises NotImplementedError: Always, until agent seeding lands.
    """
    raise NotImplementedError(
        "omp-native agent seeding is not implemented; the omp-native-ui "
        "agent is user-installed via an agent bundle."
    )

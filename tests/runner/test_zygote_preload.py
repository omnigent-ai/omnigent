"""The runner zygote preloads what a forked runner needs to build its default caps."""

from __future__ import annotations

import subprocess
import sys

_PROBE = """
import sys
from omnigent.runner import _zygote

_zygote._import_runner_graph()
before = set(sys.modules)

from omnigent.runtime.caps import RuntimeCaps

RuntimeCaps()
print(sorted(set(sys.modules) - before))
"""


def test_default_caps_import_nothing_after_the_zygote_preload() -> None:
    """A forked runner must not import the routing settings' database graph while starting.

    The probe runs in a fresh interpreter because this process has already
    imported most of the package.
    """
    result = subprocess.run(
        [sys.executable, "-c", _PROBE],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )

    assert result.stdout.strip().splitlines()[-1] == "[]"

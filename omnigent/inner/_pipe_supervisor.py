"""Keep a process-group leader alive until a command's output pipes close.

Executed by absolute path using the host Python; keep imports stdlib-only.
"""

from __future__ import annotations

import subprocess
import sys


def main() -> int:
    """Relay a command's output and status, including pipes inherited by children."""
    argv = sys.argv[1:]
    discard_stderr = False
    if argv[:1] == ["--discard-stderr"]:
        discard_stderr = True
        argv = argv[1:]
    if argv[:1] == ["--"]:
        argv = argv[1:]
    try:
        result = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if discard_stderr else subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        if not discard_stderr:
            print(str(exc), file=sys.stderr)
        return 127
    sys.stdout.buffer.write(result.stdout)
    if result.stderr:
        sys.stderr.buffer.write(result.stderr)
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


if __name__ == "__main__":
    sys.exit(main())

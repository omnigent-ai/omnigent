"""Keep a process-group leader alive until a command's output pipes close.

Executed by absolute path using the host Python; keep imports stdlib-only.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys


def main() -> int:
    """Relay a command's output and status, including pipes inherited by children."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable")
    parser.add_argument("--stream-stderr", action="store_true")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    options = parser.parse_args()
    command = options.command
    if command[:1] == ["--"]:
        command = command[1:]
    try:
        if options.stream_stderr:
            # Group teardown already signals the command and its children.
            # Keep their group leader until EOF or the owner's SIGKILL backstop.
            signal.signal(signal.SIGTERM, lambda *_: None)
            with subprocess.Popen(
                command, executable=options.executable, stderr=subprocess.PIPE
            ) as child:
                assert child.stderr is not None
                while chunk := os.read(child.stderr.fileno(), 65536):
                    sys.stderr.buffer.write(chunk)
                    sys.stderr.buffer.flush()
                returncode = child.wait()
            return returncode if returncode >= 0 else 128 - returncode
        result = subprocess.run(
            command, executable=options.executable, capture_output=True, check=False
        )
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 127
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


if __name__ == "__main__":
    sys.exit(main())

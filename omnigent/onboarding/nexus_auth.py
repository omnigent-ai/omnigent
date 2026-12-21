"""Nexus CLI browser-login detection and token-export commands."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

NEXUS_PROVIDER = "nexus"
NEXUS_KIND = "nexus"
NEXUS_INSTALL_HINT = "curl -fsSL https://nexus.fireworks.ai/install.sh | bash"
AUTH_COMMAND = "nexus key export --stored-only"

_STATUS_CACHE: dict[tuple[str, str], float] = {}
_STATUS_CACHE_TTL_S = 60.0


def _home(home: str | None) -> str:
    return str(Path(home).expanduser()) if home is not None else str(Path.home())


def nexus_executable() -> str | None:
    """Return the Nexus CLI path when installed."""
    return shutil.which("nexus")


def nexus_auth_command(*, executable: str | None = None, home: str | None = None) -> str:
    """Return a shell command that prints the stored Nexus credential.

    With no explicit path, use PATH and the host's own Nexus home so the same
    portable command can run wherever the harness executes.
    """
    if executable is None and home is None:
        return AUTH_COMMAND
    binary = executable or nexus_executable() or "nexus"
    return shlex.join([binary, "--home", _home(home), "key", "export", "--stored-only"])


def _query_nexus_signed_in(executable: str, home: str) -> bool:
    try:
        result = subprocess.run(
            [executable, "--home", home, "status", "--json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    try:
        payload = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        return False
    auth = payload.get("auth") if isinstance(payload, dict) else None
    return isinstance(auth, dict) and auth.get("signedIn") is True


def nexus_login_detected(*, executable: str | None = None, home: str | None = None) -> bool:
    """Return whether Nexus reports an active browser sign-in."""
    binary = executable or nexus_executable()
    if binary is None:
        return False
    resolved_home = _home(home)
    cache_key = (binary, resolved_home)
    now = time.monotonic()
    if _STATUS_CACHE.get(cache_key, 0.0) > now:
        return True
    signed_in = _query_nexus_signed_in(binary, resolved_home)
    if signed_in:
        _STATUS_CACHE[cache_key] = now + _STATUS_CACHE_TTL_S
    return signed_in


def _run_interactive(argv: list[str]) -> None:
    """Run a login with a controlling TTY when the parent is piped."""
    tty_fd: int | None = None
    if not sys.stdin.isatty():
        try:
            tty_fd = os.open("/dev/tty", os.O_RDWR)
        except OSError:
            tty_fd = None
    try:
        if tty_fd is not None:
            subprocess.run(
                argv,
                check=False,
                timeout=600,
                stdin=tty_fd,
                stdout=tty_fd,
                stderr=tty_fd,
            )
        else:
            subprocess.run(argv, check=False, timeout=600)
    finally:
        if tty_fd is not None:
            os.close(tty_fd)


def nexus_login(*, executable: str | None = None, home: str | None = None) -> bool:
    """Run Nexus browser login when needed and verify the resulting state."""
    binary = executable or nexus_executable()
    if binary is None:
        return False
    resolved_home = _home(home)
    if nexus_login_detected(executable=binary, home=resolved_home):
        return True
    try:
        _run_interactive([binary, "--home", resolved_home, "login"])
    except (OSError, subprocess.TimeoutExpired):
        return False
    signed_in = _query_nexus_signed_in(binary, resolved_home)
    if signed_in:
        _STATUS_CACHE[(binary, resolved_home)] = time.monotonic() + _STATUS_CACHE_TTL_S
    return signed_in

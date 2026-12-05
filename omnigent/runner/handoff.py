"""Pipe handoff of the runner's control-plane secrets.

The launcher writes the tunnel binding token and the host's initial bearer into
a pipe and passes its read end to the runner on an inherited fd. The secrets
never enter the runner's environment, so they are not visible in
``/proc/<pid>/environ`` or inherited by anything that copies the environment.
The runner reads the pipe once at boot, keeps the values in memory, and closes
the fd.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from omnigent.runner.identity import (
    RUNNER_HANDOFF_FD_ENV_VAR,
    RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR,
    RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
)

# Exit code of a runner whose handoff pipe was missing, malformed or late, so the
# launching host reports a startup fault rather than a sign-in problem. 78 is
# ``EX_CONFIG`` from sysexits.h.
RUNNER_HANDOFF_FAILED_EXIT_CODE = 78
RUNNER_HANDOFF_READ_TIMEOUT_S = 10.0
# Launchers write the whole payload in one call, below PIPE_BUF, so the write
# never blocks before the runner starts reading.
_MAX_HANDOFF_PAYLOAD_BYTES = 4096


class RunnerHandoffError(RuntimeError):
    """The handoff pipe could not be read into a complete, well-formed handoff."""


@dataclass(frozen=True)
class RunnerHandoff:
    """Secrets a launcher gives its runner through the handoff pipe.

    :param binding_token: Tunnel binding token, e.g. ``"uA6Zz..."``; ``None``
        only when a launcher has no binding token to give.
    :param initial_auth_token: Host bearer for the runner's first server
        connection, or ``None`` when the host has none.
    """

    binding_token: str | None = None
    initial_auth_token: str | None = None


def open_handoff_pipe(handoff: RunnerHandoff) -> int:
    """Write *handoff* into a new pipe and return its read end.

    The write end is closed before returning, so the reader sees end-of-file
    after the payload. The caller owns the returned fd and must close it once
    the runner has it, or on failure.

    :param handoff: Secrets to hand over.
    :returns: The read end of the pipe, e.g. ``5``.
    :raises ValueError: If the encoded payload exceeds the one-write limit.
    :raises OSError: If the pipe cannot be created or written.
    """
    payload = json.dumps(
        {
            "binding_token": handoff.binding_token,
            "initial_auth_token": handoff.initial_auth_token,
        }
    ).encode("utf-8")
    if len(payload) > _MAX_HANDOFF_PAYLOAD_BYTES:
        raise ValueError("runner handoff payload is too large for one pipe write")
    read_fd, write_fd = os.pipe()
    try:
        written = os.write(write_fd, payload)
        if written != len(payload):
            raise OSError("runner handoff pipe accepted a partial write")
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)
    return read_fd


def split_runner_handoff(env: Mapping[str, str]) -> tuple[dict[str, str], RunnerHandoff]:
    """Move the runner's secrets out of a spawn environment into a handoff.

    :param env: The spawn environment built for a runner, e.g. from
        ``omnigent.host.connect._build_runner_env``.
    :returns: ``(environment_without_secrets, handoff)``. The input is not mutated.
    """
    remaining = dict(env)
    binding_token = remaining.pop(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, None)
    initial_auth_token = remaining.pop(RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR, None)
    return remaining, RunnerHandoff(
        binding_token=binding_token, initial_auth_token=initial_auth_token
    )


def inherit_handoff_fd(popen_kwargs: Mapping[str, Any], handoff_fd: int) -> dict[str, Any]:
    """Add the handoff fd to a ``Popen`` keyword mapping's ``pass_fds``.

    :param popen_kwargs: Keyword arguments for ``subprocess.Popen``; may already
        carry ``pass_fds``, e.g. from the child logging helper.
    :param handoff_fd: Read end to keep open in the child, e.g. ``5``.
    :returns: A new mapping with ``pass_fds`` including *handoff_fd*.
    """
    merged = dict(popen_kwargs)
    inherited = tuple(merged.pop("pass_fds", ()))
    merged["pass_fds"] = (handoff_fd, *inherited)
    return merged


def read_handoff_fd(fd: int, *, timeout_s: float = RUNNER_HANDOFF_READ_TIMEOUT_S) -> RunnerHandoff:
    """Read a handoff pipe to end-of-file and close *fd*.

    :param fd: Read end passed by the launcher, e.g. the value of
        ``OMNIGENT_RUNNER_HANDOFF_FD``.
    :param timeout_s: Overall deadline for the read, in seconds.
    :returns: The decoded handoff.
    :raises RunnerHandoffError: On a timeout, an OS error, or a payload that is
        not a JSON object of optional strings.
    """
    chunks = bytearray()
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RunnerHandoffError("runner handoff pipe was not closed before the deadline")
            ready, _unused, _unused = select.select([fd], [], [], remaining)
            if not ready:
                raise RunnerHandoffError("runner handoff pipe was not closed before the deadline")
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.extend(chunk)
            if len(chunks) > _MAX_HANDOFF_PAYLOAD_BYTES:
                raise RunnerHandoffError("runner handoff payload is too large")
    except (OSError, ValueError) as exc:
        raise RunnerHandoffError(f"runner handoff pipe read failed: {exc}") from exc
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    return _decode_handoff(bytes(chunks))


def _decode_handoff(raw: bytes) -> RunnerHandoff:
    """Decode a handoff payload.

    :param raw: The complete pipe contents.
    :returns: The decoded handoff.
    :raises RunnerHandoffError: If the payload is malformed.
    """
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise RunnerHandoffError(f"runner handoff payload is not JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise RunnerHandoffError("runner handoff payload must be a JSON object")
    fields: dict[str, str | None] = {}
    for name in ("binding_token", "initial_auth_token"):
        item = value.get(name)
        if item is not None and not isinstance(item, str):
            raise RunnerHandoffError(f"runner handoff field {name} must be a string or null")
        fields[name] = item
    return RunnerHandoff(**fields)


_current_handoff: RunnerHandoff | None = None
_initial_auth_token_taken = False


def load_runner_handoff_from_env(environ: dict[str, str] | os._Environ[str]) -> bool:
    """Load the handoff named by ``OMNIGENT_RUNNER_HANDOFF_FD`` into memory, once.

    The variable is removed from *environ* so a later child cannot inherit the
    descriptor number by accident. Absent variable means a manual run with no
    handoff: the caller keeps its environment fallback.

    :param environ: The process environment, normally ``os.environ``.
    :returns: ``True`` when a handoff was loaded.
    :raises RunnerHandoffError: If the variable is set but the pipe is unusable.
    """
    global _current_handoff
    raw_fd = environ.pop(RUNNER_HANDOFF_FD_ENV_VAR, None)
    if raw_fd is None:
        return False
    try:
        fd = int(raw_fd)
    except ValueError as exc:
        raise RunnerHandoffError(f"{RUNNER_HANDOFF_FD_ENV_VAR} is not an fd number") from exc
    _current_handoff = read_handoff_fd(fd)
    return True


def current_runner_handoff() -> RunnerHandoff | None:
    """Return the handoff loaded at boot, or ``None`` for a manual run.

    :returns: The in-memory handoff, if :func:`load_runner_handoff_from_env` ran.
    """
    return _current_handoff


def take_initial_auth_token() -> str | None:
    """Return the handed-over initial bearer once, then forget it.

    :returns: The bearer, or ``None`` when there was none or it was already taken.
    """
    global _initial_auth_token_taken
    if _current_handoff is None or _initial_auth_token_taken:
        return None
    _initial_auth_token_taken = True
    return _current_handoff.initial_auth_token

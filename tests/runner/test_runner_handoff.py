"""Tests for the launcher-to-runner secrets pipe."""

from __future__ import annotations

import json
import os

import pytest

from omnigent.runner import handoff
from omnigent.runner.handoff import (
    RunnerHandoff,
    RunnerHandoffError,
    current_runner_handoff,
    inherit_handoff_fd,
    load_runner_handoff_from_env,
    open_handoff_pipe,
    read_handoff_fd,
    split_runner_handoff,
    take_initial_auth_token,
)
from omnigent.runner.identity import (
    RUNNER_HANDOFF_FD_ENV_VAR,
    RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR,
    RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
)


@pytest.fixture(autouse=True)
def _reset_loaded_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the module-level loaded handoff from leaking between tests.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(handoff, "_current_handoff", None)
    monkeypatch.setattr(handoff, "_initial_auth_token_taken", False)


def _write_raw_pipe(raw: bytes) -> int:
    """Return the read end of a pipe holding *raw*, with the writer closed.

    :param raw: Bytes to place in the pipe.
    :returns: The read fd.
    """
    read_fd, write_fd = os.pipe()
    os.write(write_fd, raw)
    os.close(write_fd)
    return read_fd


def test_handoff_round_trips_through_a_pipe() -> None:
    """Both secrets come back unchanged, and the reader's fd is closed afterwards."""
    read_fd = open_handoff_pipe(
        RunnerHandoff(binding_token="binding-canary", initial_auth_token="bearer-canary")
    )

    assert read_handoff_fd(read_fd) == RunnerHandoff(
        binding_token="binding-canary", initial_auth_token="bearer-canary"
    )
    with pytest.raises(OSError):
        os.fstat(read_fd)


def test_handoff_with_no_secrets_round_trips_as_nulls() -> None:
    """An empty handoff decodes to empty fields, not to empty strings."""
    read_fd = open_handoff_pipe(RunnerHandoff())

    assert read_handoff_fd(read_fd) == RunnerHandoff(binding_token=None, initial_auth_token=None)


def test_read_gives_up_at_the_deadline_when_the_writer_stays_open() -> None:
    """A pipe that never reaches end-of-file fails at the deadline, and its fd is closed."""
    read_fd, write_fd = os.pipe()
    try:
        with pytest.raises(RunnerHandoffError, match="deadline"):
            read_handoff_fd(read_fd, timeout_s=0.05)
        with pytest.raises(OSError):
            os.fstat(read_fd)
    finally:
        os.close(write_fd)


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"[]",
        json.dumps({"binding_token": 5}).encode(),
        json.dumps({"initial_auth_token": ["x"]}).encode(),
    ],
    ids=["not-json", "not-object", "non-string-token", "non-string-bearer"],
)
def test_malformed_payload_is_refused(raw: bytes) -> None:
    """Anything other than an object of optional strings is refused, not guessed at.

    :param raw: The malformed pipe contents.
    """
    with pytest.raises(RunnerHandoffError):
        read_handoff_fd(_write_raw_pipe(raw))


def test_oversized_payload_is_refused_before_writing() -> None:
    """A payload above the one-write limit is refused, so the write can never block."""
    with pytest.raises(ValueError, match="too large"):
        open_handoff_pipe(RunnerHandoff(binding_token="x" * 5000))


def test_unusable_fd_is_a_handoff_error_not_a_crash() -> None:
    """An fd that is not open reports a handoff error rather than raising OSError."""
    with pytest.raises(RunnerHandoffError):
        read_handoff_fd(-1)


def test_split_moves_both_secrets_out_of_the_environment() -> None:
    """The spawn environment keeps everything else; the secrets move to the handoff."""
    env = {
        "PATH": "/usr/bin",
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "binding-canary",
        RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR: "bearer-canary",
    }

    remaining, runner_handoff = split_runner_handoff(env)

    assert remaining == {"PATH": "/usr/bin"}
    assert runner_handoff == RunnerHandoff("binding-canary", "bearer-canary")
    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR in env, "input must not be mutated"


def test_split_without_secrets_yields_an_empty_handoff() -> None:
    """A launch with no secrets still gets a handoff, with no values in it."""
    remaining, runner_handoff = split_runner_handoff({"PATH": "/usr/bin"})

    assert remaining == {"PATH": "/usr/bin"}
    assert runner_handoff == RunnerHandoff()


def test_inherit_merges_the_handoff_fd_with_logging_pass_fds() -> None:
    """The handoff fd joins any pass_fds the logging helper already asked for."""
    kwargs = {"pass_fds": (7,), "stdin": None}

    merged = inherit_handoff_fd(kwargs, 5)

    assert merged == {"pass_fds": (5, 7), "stdin": None}
    assert kwargs == {"pass_fds": (7,), "stdin": None}, "input must not be mutated"


def test_load_reads_the_fd_named_in_the_environment_once() -> None:
    """Loading consumes the fd variable and keeps the values in memory only."""
    environ = {
        RUNNER_HANDOFF_FD_ENV_VAR: str(
            open_handoff_pipe(RunnerHandoff("binding-canary", "bearer-canary"))
        ),
        "PATH": "/usr/bin",
    }

    assert load_runner_handoff_from_env(environ) is True

    assert RUNNER_HANDOFF_FD_ENV_VAR not in environ
    assert current_runner_handoff() == RunnerHandoff("binding-canary", "bearer-canary")
    assert take_initial_auth_token() == "bearer-canary"
    assert take_initial_auth_token() is None, "the bearer is handed out once"


def test_load_without_the_fd_variable_is_a_manual_run() -> None:
    """A manual run has no handoff, so the environment fallback stays in charge."""
    assert load_runner_handoff_from_env({"PATH": "/usr/bin"}) is False
    assert current_runner_handoff() is None
    assert take_initial_auth_token() is None


def test_load_refuses_a_non_numeric_fd() -> None:
    """A malformed fd variable is an error, not a silent fallback to the environment."""
    with pytest.raises(RunnerHandoffError, match="not an fd number"):
        load_runner_handoff_from_env({RUNNER_HANDOFF_FD_ENV_VAR: "fd-five"})

"""Boot-time behaviour of the runner's handoff: exit codes, memory-first reads, env fallback."""

from __future__ import annotations

import os

import pytest

from omnigent.runner import _entry, handoff
from omnigent.runner.handoff import (
    RUNNER_HANDOFF_FAILED_EXIT_CODE,
    RunnerHandoff,
    open_handoff_pipe,
)
from omnigent.runner.identity import (
    RUNNER_DUMPABLE_OPT_OUT_ENV_VAR,
    RUNNER_HANDOFF_FD_ENV_VAR,
    RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR,
    RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
)


@pytest.fixture(autouse=True)
def _reset_handoff_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear the module-level handoff state around each test.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(handoff, "_current_handoff", None)
    monkeypatch.setattr(handoff, "_initial_auth_token_taken", False)
    monkeypatch.delenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv(RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv(RUNNER_HANDOFF_FD_ENV_VAR, raising=False)
    # Hardening is process-wide; these tests only exercise the handoff.
    monkeypatch.setattr(
        "omnigent.runner.process_hardening.harden_runner_process",
        lambda environ=None: False,
    )


def test_a_malformed_handoff_exits_with_the_handoff_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handoff pipe that does not decode stops the runner with its own exit code.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"definitely not json")
    os.close(write_fd)
    monkeypatch.setenv(RUNNER_HANDOFF_FD_ENV_VAR, str(read_fd))

    with pytest.raises(SystemExit) as excinfo:
        _entry._load_runner_handoff_or_exit()

    assert excinfo.value.code == RUNNER_HANDOFF_FAILED_EXIT_CODE
    assert RUNNER_HANDOFF_FAILED_EXIT_CODE != 77, "must stay distinct from the sign-in exit code"


def test_a_launched_runner_reads_secrets_from_memory_and_drops_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After boot the binding token and bearer come from the handoff, not the environment.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    read_fd = open_handoff_pipe(RunnerHandoff("binding-canary", "bearer-canary"))
    monkeypatch.setenv(RUNNER_HANDOFF_FD_ENV_VAR, str(read_fd))
    # A stale copy in the environment must not win over the handoff.
    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "stale-env-token")

    _entry._load_runner_handoff_or_exit()

    assert RUNNER_HANDOFF_FD_ENV_VAR not in os.environ
    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR not in os.environ
    assert _entry._runner_tunnel_binding_token_from_env() == "binding-canary"
    assert _entry._take_initial_auth_token() == "bearer-canary"
    assert _entry._take_initial_auth_token() is None


def test_a_manual_run_falls_back_to_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a handoff, a manual run keeps the environment variables it was given.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "manual-token")
    monkeypatch.setenv(RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR, "manual-bearer")

    _entry._load_runner_handoff_or_exit()

    assert _entry._runner_tunnel_binding_token_from_env() == "manual-token"
    assert _entry._take_initial_auth_token() == "manual-bearer"
    assert RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR not in os.environ, "bearer is removed on read"


def test_a_handoff_without_a_binding_token_yields_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """A handoff that names no binding token means a tokenless launch, not a stale fallback.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    read_fd = open_handoff_pipe(RunnerHandoff(binding_token=None, initial_auth_token=None))
    monkeypatch.setenv(RUNNER_HANDOFF_FD_ENV_VAR, str(read_fd))
    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "stale-env-token")

    _entry._load_runner_handoff_or_exit()

    assert _entry._runner_tunnel_binding_token_from_env() is None


def test_the_opt_out_variable_is_read_from_the_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boot passes the opt-out through to the hardening call.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    seen: list[object] = []
    monkeypatch.setattr(
        "omnigent.runner.process_hardening.harden_runner_process",
        lambda environ=None: seen.append(environ) or False,
    )
    monkeypatch.setenv(RUNNER_DUMPABLE_OPT_OUT_ENV_VAR, "1")

    _entry._load_runner_handoff_or_exit()

    assert seen == [None], "hardening reads os.environ itself"


def test_the_runner_hardens_before_it_reads_its_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """The secrets never sit in memory while another process could still read it.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    order: list[str] = []
    monkeypatch.setattr(
        "omnigent.runner.process_hardening.harden_runner_process",
        lambda environ=None: order.append("harden") or True,
    )
    monkeypatch.setattr(
        handoff, "load_runner_handoff_from_env", lambda environ: order.append("read") or False
    )

    _entry._load_runner_handoff_or_exit()

    assert order == ["harden", "read"]

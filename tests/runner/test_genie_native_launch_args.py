"""Unit tests for genie-native terminal argv construction."""

from omnigent.runner.native.orchestration import _genie_native_launch_args


def test_genie_native_launch_args_use_in_process_terminal() -> None:
    assert _genie_native_launch_args([], []) == ["--no-daemon"]
    assert _genie_native_launch_args(["--profile", "example"], ["resume", "session-id"]) == [
        "--profile",
        "example",
        "--no-daemon",
        "resume",
        "session-id",
    ]


def test_genie_native_launch_args_do_not_duplicate_no_daemon() -> None:
    assert _genie_native_launch_args(["--no-daemon"], []) == ["--no-daemon"]

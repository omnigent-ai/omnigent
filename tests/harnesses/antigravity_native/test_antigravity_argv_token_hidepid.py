"""An agy launch on a host whose /proc shows other accounts its token is refused when asked."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from omnigent.errors import OmnigentError
from omnigent.harnesses.antigravity_native import launch

PROC_WITHOUT_HIDEPID = (
    "22 28 0:21 / /proc rw,nosuid,nodev,noexec,relatime shared:12 - proc proc rw\n"
    "25 28 0:23 / /dev rw,nosuid shared:2 - devtmpfs udev rw,size=8g\n"
)
PROC_WITH_HIDEPID = (
    "22 28 0:21 / /proc rw,nosuid,nodev,noexec,relatime shared:12 - proc proc "
    "rw,hidepid=invisible,gid=0\n"
)
NO_PROC_MOUNT = "25 28 0:23 / /dev rw,nosuid shared:2 - devtmpfs udev rw,size=8g\n"


def mountinfo(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "mountinfo"
    path.write_text(text)
    return path


@pytest.mark.parametrize(
    "text, expected",
    [
        (PROC_WITHOUT_HIDEPID, False),
        (PROC_WITH_HIDEPID, True),
        (PROC_WITH_HIDEPID.replace("hidepid=invisible", "hidepid=2"), True),
        (PROC_WITH_HIDEPID.replace("hidepid=invisible", "hidepid=0"), False),
        (PROC_WITH_HIDEPID.replace("hidepid=invisible,gid=0", "hidepid=2,gid=1001"), False),
        (PROC_WITH_HIDEPID.replace("hidepid=invisible,gid=0", "hidepid=2"), True),
        (NO_PROC_MOUNT, None),
    ],
)
def test_hidepid_is_read_from_the_proc_mount(tmp_path, text, expected) -> None:
    assert launch.proc_hides_other_users_cmdlines(mountinfo(tmp_path, text)) is expected


@pytest.mark.parametrize("protected_first", [True, False])
def test_stacked_proc_mounts_report_the_least_protected(tmp_path, protected_first) -> None:
    # Path lookup may see either of two stacked /proc mounts, so one unprotected mount
    # means command lines may be readable.
    protected = PROC_WITH_HIDEPID.replace("22 28", "30 28")
    unprotected = PROC_WITHOUT_HIDEPID.splitlines(keepends=True)[0]
    text = protected + unprotected if protected_first else unprotected + protected
    assert launch.proc_hides_other_users_cmdlines(mountinfo(tmp_path, text)) is False


def test_an_unreadable_mountinfo_is_unknown(tmp_path) -> None:
    assert launch.proc_hides_other_users_cmdlines(tmp_path / "missing") is None


@pytest.fixture
def linux_host(monkeypatch, tmp_path):
    """A Linux host whose /proc mount the test chooses; agy itself is never started."""
    monkeypatch.setattr(launch.sys, "platform", "linux")
    monkeypatch.delenv(launch.REQUIRE_HIDEPID_ENV_VAR, raising=False)
    monkeypatch.setattr(launch, "agy_binary_path", lambda: "/usr/local/bin/agy")
    monkeypatch.setattr(
        launch,
        "resolve_native_antigravity_launch",
        lambda model: launch.NativeAntigravityLaunch(auth_mode="subscription", model=model),
    )
    # An empty process table keeps the probe from reading the test host's real /proc.
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    monkeypatch.setattr(launch, "_PROC_ROOT", proc_root)

    def with_proc(text: str) -> None:
        monkeypatch.setattr(launch, "_PROC_MOUNTINFO", mountinfo(tmp_path, text))

    return with_proc


def build(**kwargs) -> list[str]:
    argv, _ = launch.build_agy_launch(conversation_id=None, model=None, resume=False, **kwargs)
    return argv


def test_with_the_refusal_on_an_exposed_host_refuses_to_launch(linux_host, monkeypatch) -> None:
    linux_host(PROC_WITHOUT_HIDEPID)
    monkeypatch.setenv(launch.REQUIRE_HIDEPID_ENV_VAR, "1")

    with pytest.raises(OmnigentError) as raised:
        build()

    assert "mounted without hidepid" in raised.value.message
    assert launch.REQUIRE_HIDEPID_ENV_VAR in raised.value.message


def test_with_the_refusal_off_an_exposed_host_launches_as_before_and_warns(
    linux_host, caplog: pytest.LogCaptureFixture
) -> None:
    linux_host(PROC_WITHOUT_HIDEPID)

    argv = build()

    assert any(arg.startswith("--csrf_token=") for arg in argv)
    assert any(
        "Set" in r.getMessage() and launch.REQUIRE_HIDEPID_ENV_VAR in r.getMessage()
        for r in caplog.records
    )


def test_with_the_refusal_on_a_hidepid_host_launches(linux_host, monkeypatch) -> None:
    linux_host(PROC_WITH_HIDEPID)
    monkeypatch.setenv(launch.REQUIRE_HIDEPID_ENV_VAR, "1")

    assert build()[0] == "/usr/local/bin/agy"


def test_with_the_refusal_on_an_unknown_proc_with_readable_other_cmdlines_refuses(
    linux_host, monkeypatch, tmp_path
) -> None:
    linux_host(NO_PROC_MOUNT)
    monkeypatch.setenv(launch.REQUIRE_HIDEPID_ENV_VAR, "1")
    make_process(tmp_path / "proc", "1")
    monkeypatch.setattr(launch, "_current_uid", lambda: os.getuid() + 1)

    with pytest.raises(OmnigentError) as raised:
        build()

    assert "command lines are readable here" in raised.value.message


def test_with_the_refusal_on_an_unknown_proc_with_unreadable_other_cmdlines_launches(
    linux_host, monkeypatch, tmp_path
) -> None:
    linux_host(NO_PROC_MOUNT)
    monkeypatch.setenv(launch.REQUIRE_HIDEPID_ENV_VAR, "1")
    make_process(tmp_path / "proc", "1", readable=False)
    monkeypatch.setattr(launch, "_current_uid", lambda: os.getuid() + 1)

    assert build()[0] == "/usr/local/bin/agy"


def test_with_the_refusal_off_an_unknown_proc_with_readable_other_cmdlines_warns(
    linux_host, monkeypatch, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    linux_host(NO_PROC_MOUNT)
    make_process(tmp_path / "proc", "1")
    monkeypatch.setattr(launch, "_current_uid", lambda: os.getuid() + 1)

    assert build()[0] == "/usr/local/bin/agy"
    assert any(launch.REQUIRE_HIDEPID_ENV_VAR in r.getMessage() for r in caplog.records)


def test_with_the_refusal_off_an_unknown_proc_launches_silently(linux_host) -> None:
    linux_host(NO_PROC_MOUNT)

    assert build()[0] == "/usr/local/bin/agy"


def make_process(proc_root: Path, pid: str, readable: bool = True) -> None:
    """A process entry whose cmdline is a file when readable, or a directory when not."""
    entry = proc_root / pid
    entry.mkdir()
    if readable:
        (entry / "cmdline").write_bytes(b"agy\0--csrf_token=secret\0")
    else:
        (entry / "cmdline").mkdir()


def test_the_probe_ignores_processes_owned_by_this_account(tmp_path, monkeypatch) -> None:
    make_process(tmp_path, "1")
    monkeypatch.setattr(launch, "_PROC_ROOT", tmp_path)
    monkeypatch.setattr(launch, "_current_uid", lambda: (tmp_path / "1" / "cmdline").stat().st_uid)

    assert launch._other_users_cmdline_readable() is False


def test_a_non_utf8_mount_entry_does_not_break_the_launch(
    tmp_path, linux_host, monkeypatch
) -> None:
    latin1_mount = b"30 28 0:30 / /mnt/caf\xe9 rw - tmpfs tmpfs rw\n"
    path = tmp_path / "mountinfo"
    path.write_bytes(latin1_mount + PROC_WITHOUT_HIDEPID.encode())
    linux_host(PROC_WITHOUT_HIDEPID)
    monkeypatch.setattr(launch, "_PROC_MOUNTINFO", path)

    assert build()[0] == "/usr/local/bin/agy"


def test_a_non_utf8_mount_entry_with_the_refusal_on_refuses_on_the_proc_mount(
    tmp_path, linux_host, monkeypatch
) -> None:
    path = tmp_path / "mountinfo"
    path.write_bytes(
        b"30 28 0:30 / /mnt/caf\xe9 rw - tmpfs tmpfs rw\n" + PROC_WITHOUT_HIDEPID.encode()
    )
    linux_host(PROC_WITHOUT_HIDEPID)
    monkeypatch.setattr(launch, "_PROC_MOUNTINFO", path)
    monkeypatch.setenv(launch.REQUIRE_HIDEPID_ENV_VAR, "1")

    with pytest.raises(OmnigentError) as raised:
        build()

    assert "mounted without hidepid" in raised.value.message


@pytest.mark.parametrize("cause", list(launch._EXPOSURE_MESSAGES))
def test_each_refusal_message_is_short_and_names_the_remedy_first(cause) -> None:
    message = launch._EXPOSURE_MESSAGES[cause]

    assert len(message) < 200
    assert message.startswith(("Mount ", "Remove "))
    assert launch.REQUIRE_HIDEPID_ENV_VAR in message


def test_a_gid_host_is_refused_as_a_gid_cause(linux_host, monkeypatch) -> None:
    linux_host(PROC_WITH_HIDEPID.replace("hidepid=invisible,gid=0", "hidepid=2,gid=1001"))
    monkeypatch.setenv(launch.REQUIRE_HIDEPID_ENV_VAR, "1")

    with pytest.raises(OmnigentError) as raised:
        build()

    assert "gid=" in raised.value.message
    assert "mounted without hidepid" not in raised.value.message


def test_with_the_refusal_on_another_platform_launches(linux_host, monkeypatch) -> None:
    linux_host(PROC_WITHOUT_HIDEPID)
    monkeypatch.setenv(launch.REQUIRE_HIDEPID_ENV_VAR, "1")
    monkeypatch.setattr(launch.sys, "platform", "darwin")

    assert build()[0] == "/usr/local/bin/agy"


def test_the_refusal_title_is_the_literal_the_cli_matches() -> None:
    assert launch.ARGV_TOKEN_REFUSAL_TITLE == "Antigravity can't start on this host"


def test_a_refusal_is_a_harness_not_configured_error() -> None:
    with patch.object(launch.sys, "platform", "linux"):
        with patch.object(launch, "_token_exposure", return_value=launch._EXPOSED_NO_HIDEPID):
            with patch.dict(os.environ, {launch.REQUIRE_HIDEPID_ENV_VAR: "1"}):
                with pytest.raises(launch.ArgvTokenExposureRefused) as raised:
                    launch.check_argv_token_exposure()

    assert raised.value.code == launch.ErrorCode.HARNESS_NOT_CONFIGURED


def test_the_refusal_switch_reaches_the_runner_env(tmp_path) -> None:
    """The runner runs the agy launch check, so a host-set switch must pass the env filter."""
    from omnigent.host import connect

    runner_env = connect._build_runner_env(
        {launch.REQUIRE_HIDEPID_ENV_VAR: "1"},
        server_url="https://example.com",
        runner_id="runner-test",
        binding_token="binding-token",
        workspace=str(tmp_path),
        parent_pid=123,
    )

    assert runner_env[launch.REQUIRE_HIDEPID_ENV_VAR] == "1"

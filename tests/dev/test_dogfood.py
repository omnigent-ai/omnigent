"""The dogfood script keeps a host and UI on the latest main without touching other checkouts."""

import importlib.util
import os
import plistlib
import shlex
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "dev/dogfood/dogfood.py"
spec = importlib.util.spec_from_file_location("dogfood", SCRIPT)
dogfood = importlib.util.module_from_spec(spec)
sys.modules["dogfood"] = dogfood
spec.loader.exec_module(dogfood)


def make_config(tmp_path: Path, **environ: str) -> "dogfood.Config":
    return dogfood.load_config(
        {
            "OMNIGENT_DOGFOOD_HOME": str(tmp_path / "home"),
            "OMNIGENT_DOGFOOD_SERVER": "https://omnigent.example.com",
            **environ,
        }
    )


def test_environment_overrides_saved_settings_and_defaults_apply(tmp_path: Path) -> None:
    home = tmp_path / "home"
    dogfood.write_env_file(
        home / "config.env",
        {
            "OMNIGENT_DOGFOOD_SERVER": "https://saved.example.com",
            "OMNIGENT_DOGFOOD_UI_PORT": "7001",
        },
    )
    assert (home / "config.env").stat().st_mode & 0o777 == 0o600

    config = dogfood.load_config(
        {"OMNIGENT_DOGFOOD_HOME": str(home), "OMNIGENT_DOGFOOD_SERVER": "https://env.example.com"}
    )

    assert config.server == "https://env.example.com"
    assert config.ui_port == 7001
    assert config.ref == "main"
    assert config.keep == 2
    assert config.uv_sync_args == ("--frozen", "--extra", "all")
    assert config.current == home / "current"


def test_keep_never_drops_below_current_and_previous(tmp_path: Path) -> None:
    assert make_config(tmp_path, OMNIGENT_DOGFOOD_KEEP="1").keep == 2


def test_invalid_number_is_reported(tmp_path: Path) -> None:
    with pytest.raises(dogfood.DogfoodError, match="numeric"):
        make_config(tmp_path, OMNIGENT_DOGFOOD_UI_PORT="soon")


def test_env_file_round_trips_values_with_spaces_and_quotes(tmp_path: Path) -> None:
    path = tmp_path / "config.env"
    values = {
        "OMNIGENT_DOGFOOD_UV_SYNC_ARGS": "--extra all --index-url https://mirror.example.com/simple",
        "Q": "it's",
    }
    dogfood.write_env_file(path, values)
    assert dogfood.read_env_file(path) == values


def test_host_enable_environment_drops_a_wrapper_unless_configured(tmp_path: Path) -> None:
    caller = {
        "PATH": "/usr/bin",
        "OMNIGENT_WRAPPER_COMMAND": "corp omni",
        "OMNIGENT_RUNNER_ID": "runner_1",
        "HARNESS_CLAUDE_NATIVE_REQUEST_SESSION_ID": "s1",
        "TMUX": "/tmp/tmux.sock",
        "OMNIGENT_DATABRICKS_ORG_PIN": "https://omnigent.example.com?o=1",
    }

    plain = dogfood.host_enable_environment(make_config(tmp_path), caller)
    assert plain == {
        "PATH": "/usr/bin",
        "OMNIGENT_DATABRICKS_ORG_PIN": "https://omnigent.example.com?o=1",
    }

    wrapped = dogfood.host_enable_environment(
        make_config(tmp_path, OMNIGENT_DOGFOOD_WRAPPER_COMMAND="checkout-wrapper run"), caller
    )
    assert wrapped["OMNIGENT_WRAPPER_COMMAND"] == "checkout-wrapper run"


SYSTEMD_WRAPPED = b"""[Service]
Environment="PATH=/usr/bin"
ExecStart="/opt/tools/corp" "omni" "host-service-entry" "--server" "https://omnigent.example.com"
"""


def test_classify_names_the_wrapper_of_a_users_own_host(tmp_path: Path) -> None:
    host = dogfood.classify_host_service(
        Path("/u/omnigent-host.service"), SYSTEMD_WRAPPED, tmp_path, "Linux"
    )

    assert not host.ours
    assert host.wrapper == ("/opt/tools/corp", "omni")
    message = dogfood.describe_wrapper_drop(host)
    assert "`/opt/tools/corp omni`" in message
    assert "without that wrapper" in message


def test_classify_recognizes_its_own_unit_and_plists(tmp_path: Path) -> None:
    home = tmp_path / "home"
    python = f"{home}/current/.venv/bin/python"
    ours = f'ExecStart="{python}" "-P" "-m" "omnigent.host.service_entry" "--server" "x"\n'
    assert dogfood.classify_host_service(Path("u"), ours.encode(), home, "Linux").ours

    plist = plistlib.dumps(
        {"ProgramArguments": ["/usr/bin/python3", "-m", "omnigent.host.service_entry"]}
    )
    host = dogfood.classify_host_service(Path("p"), plist, home, "Darwin")
    assert not host.ours
    assert host.wrapper == ()


def test_prune_keeps_current_previous_and_newest(tmp_path: Path) -> None:
    releases = []
    for index in range(5):
        path = tmp_path / f"r{index}"
        path.mkdir()
        os.utime(path, (1000 + index, 1000 + index))
        releases.append(path)
    # r0 is current and r1 previous, though they are the oldest.
    pruned = dogfood.releases_to_prune(
        releases, keep=3, protected=[releases[0], releases[1], None]
    )

    assert sorted(path.name for path in pruned) == ["r2", "r3"]


def test_replace_symlink_swaps_atomically(tmp_path: Path) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    link = tmp_path / "current"

    dogfood.replace_symlink(link, first)
    dogfood.replace_symlink(link, second)

    assert dogfood.resolve_link(link) == second.resolve()
    assert dogfood.resolve_link(tmp_path / "missing") is None


def test_status_helpers_read_host_status_json() -> None:
    daemons = [
        {
            "process": "online",
            "host_status": "online",
            "pid": 42,
            "sessions": [
                {"id": "conv_a", "status": "running"},
                {"id": "conv_b", "status": "idle"},
            ],
        }
    ]
    assert dogfood.running_session_ids(daemons) == ["conv_a"]
    assert dogfood.host_pid(daemons) == 42
    assert not dogfood.host_is_healthy(daemons, old_pid=42)
    assert dogfood.host_is_healthy(daemons, old_pid=7)
    assert not dogfood.host_is_healthy([{**daemons[0], "host_status": "offline"}], old_pid=7)


def test_ui_unit_serves_the_current_release_against_the_server(tmp_path: Path) -> None:
    config = make_config(
        tmp_path, OMNIGENT_DOGFOOD_DATABRICKS_PROFILE="dev", OMNIGENT_DOGFOOD_UI_PORT="7002"
    )

    unit = dogfood.ui_systemd_unit(config, {"PATH": "/bin:$HOME/bin", "HOME": "/home/u"})

    assert 'Environment="OMNIGENT_URL=https://omnigent.example.com"' in unit
    assert 'Environment="OMNIGENT_DATABRICKS_PROFILE=dev"' in unit
    assert 'Environment="PATH=/bin:$$HOME/bin"' in unit
    assert f"WorkingDirectory={config.current / 'web'}" in unit.splitlines()
    exec_start = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
    argv = shlex.split(exec_start.removeprefix("ExecStart="))
    assert argv[0] == str(config.current / "web/node_modules/.bin/vite")
    assert argv[1:] == [
        "preview",
        "--outDir",
        str(config.current / "web-dist"),
        "--host",
        "127.0.0.1",
        "--port",
        "7002",
        "--strictPort",
    ]


def test_detached_update_runs_in_its_own_transient_unit(tmp_path: Path) -> None:
    argv = dogfood.detach_command(
        Path("/h/bin/dogfood.py"),
        "omnigent-dogfood-update-1",
        Path("/h/.update.env"),
        ["update", "--force"],
    )

    assert argv[:4] == ["systemd-run", "--user", "--unit=omnigent-dogfood-update-1", "--collect"]
    assert "--property=EnvironmentFile=/h/.update.env" in argv
    assert argv[-4:] == ["/h/bin/dogfood.py", "update", "--force", "--foreground"]


def test_systemd_env_file_skips_session_identity_and_multiline_values() -> None:
    text = dogfood.systemd_env_file(
        {
            "PATH": "/bin",
            "OMNIGENT_RUNNER_ID": "r",
            "MULTI": "a\nb",
            "QUOTE": 'say "hi"',
            "BAD-NAME": "x",
        }
    )
    assert text.splitlines() == ['PATH="/bin"', 'QUOTE="say \\"hi\\""']


def test_update_lock_allows_one_update_at_a_time(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with dogfood.update_lock(config):
        with pytest.raises(dogfood.DogfoodError, match="Another"):
            with dogfood.update_lock(config):
                pass


def test_operator_wrapper_requirement_stops_every_host_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OMNIGENT_DOGFOOD_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OMNIGENT_DOGFOOD_SERVER", "https://omnigent.example.com")
    monkeypatch.setenv("OMNIGENT_REQUIRE_WRAPPER", "1")
    started: list[object] = []
    monkeypatch.setattr(dogfood.subprocess, "Popen", lambda *args, **kwargs: started.append(args))
    monkeypatch.setattr(dogfood.subprocess, "run", lambda *args, **kwargs: started.append(args))

    for command in (["setup"], ["update"], ["rollback"], ["login"]):
        assert dogfood.main(command) == 1
        assert "OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED=1" in capsys.readouterr().err

    assert started == []
    assert not (tmp_path / "home").exists()


def test_unwrapped_opt_in_bypasses_the_guard_for_its_own_commands_only(tmp_path: Path) -> None:
    caller = {"PATH": "/bin", "OMNIGENT_REQUIRE_WRAPPER": "1"}

    assert "OMNIGENT_WRAPPER_BYPASS" not in dogfood.host_enable_environment(
        make_config(tmp_path), caller
    )
    opted_in = make_config(tmp_path, OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED="1")
    dogfood.check_wrapper_policy(opted_in, caller)
    assert dogfood.host_enable_environment(opted_in, caller)["OMNIGENT_WRAPPER_BYPASS"] == "1"
    assert "OMNIGENT_WRAPPER_BYPASS" not in dogfood.host_enable_environment(
        opted_in, {"PATH": "/bin"}
    )

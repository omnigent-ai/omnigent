"""The dogfood script keeps a host and UI on the latest main without touching other checkouts."""

import argparse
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


def test_detached_update_passes_only_allowlisted_names_and_never_writes_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path, OMNIGENT_DOGFOOD_PASS_ENV="EXTRA_FLAG")
    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs["env"]))
        return dogfood.subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(dogfood.platform, "system", lambda: "Linux")
    monkeypatch.setattr(dogfood.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(dogfood.subprocess, "run", fake_run)
    caller = {
        "PATH": "/bin",
        "HOME": "/home/u",
        "GITHUB_TOKEN": "tok-secret-1",
        "DATABRICKS_TOKEN": "tok-secret-2",
        "OPENAI_API_KEY": "tok-secret-3",
        "EXTRA_FLAG": "1",
        "OMNIGENT_DOGFOOD_SERVER": "https://omnigent.example.com",
    }

    dogfood.detach(config, caller, ["update"])
    dogfood.detach(config, caller, ["update"])

    (argv, env), (second_argv, _) = calls
    assert "--setenv=PATH" in argv and "--setenv=EXTRA_FLAG" in argv
    assert "OMNIGENT_DOGFOOD_SERVER" in env and "GITHUB_TOKEN" not in env
    assert not any("tok-secret" in part for part in argv)
    assert argv[-2:] == ["update", "--foreground"]
    unit_names = {next(a for a in args if a.startswith("--unit=")) for args in (argv, second_argv)}
    assert len(unit_names) == 2
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert b"tok-secret" not in path.read_bytes(), path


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


class FakeRunner(dogfood.Runner):
    """Record commands instead of running them."""

    def __init__(self, returncodes: dict[str, list[int]] | None = None) -> None:
        super().__init__(open(os.devnull, "w"))  # noqa: SIM115
        self.commands: list[list[str]] = []
        self.returncodes = returncodes or {}

    def run(self, args, **kwargs):
        argv = [str(arg) for arg in args]
        self.commands.append(argv)
        codes = self.returncodes.get(argv[1] if len(argv) > 1 else "", [])
        code = codes.pop(0) if codes else 0
        return dogfood.subprocess.CompletedProcess(argv, code, "{}", "")


@pytest.fixture
def flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A dogfood home with releases A (current) and Z (previous), and scripted restarts."""
    config = make_config(tmp_path, OMNIGENT_DOGFOOD_UI="0")
    for name in ("a" * 12, "b" * 12, "z" * 12):
        (config.releases / name).mkdir(parents=True)
    dogfood.switch_links(config, config.releases / ("a" * 12), config.releases / ("z" * 12))
    outcomes: list[object] = []

    def restart(*args, **kwargs):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(dogfood, "fetch", lambda *args: "b" * 40)
    monkeypatch.setattr(dogfood, "build_release", lambda c, sha, *a: c.releases / sha[:12])
    monkeypatch.setattr(dogfood, "drain", lambda *args: ([], False))
    monkeypatch.setattr(dogfood, "host_status", lambda *args: [])
    monkeypatch.setattr(dogfood, "restart_services", restart)
    monkeypatch.setattr(dogfood, "prune", lambda *args: None)
    monkeypatch.setattr(dogfood, "session_summary", lambda *args: {})
    return config, outcomes


def links(config: "dogfood.Config") -> tuple[str | None, str | None]:
    current, previous = dogfood.resolve_link(config.current), dogfood.resolve_link(config.previous)
    return (current.name[0] if current else None, previous.name[0] if previous else None)


def test_healthy_update_moves_current_and_previous(flow) -> None:
    config, outcomes = flow
    outcomes.append(True)

    assert dogfood.do_update(config, FakeRunner(), {}, force=False) == 0
    assert links(config) == ("b", "a")
    assert dogfood.read_state(config)["last_update"]["result"] == "ok"


@pytest.mark.parametrize("failure", [False, dogfood.DogfoodError("host enable failed")])
def test_failed_activation_rolls_back_both_links(flow, failure: object) -> None:
    config, outcomes = flow
    outcomes.extend([failure, True])

    assert dogfood.do_update(config, FakeRunner(), {}, force=False) == 1
    assert links(config) == ("a", "z")
    assert dogfood.read_state(config)["last_update"]["result"] == "rolled back"
    assert outcomes == []


def test_failed_build_leaves_the_running_release_alone(flow, monkeypatch) -> None:
    config, _ = flow

    def broken_build(*args):
        raise dogfood.DogfoodError("uv sync failed")

    monkeypatch.setattr(dogfood, "build_release", broken_build)

    assert dogfood.do_update(config, FakeRunner(), {}, force=False) == 1
    assert links(config) == ("a", "z")
    assert dogfood.read_state(config)["last_update"]["result"] == "failed: uv sync failed"


def test_forced_update_of_the_current_release_does_not_roll_back_onto_itself(flow, monkeypatch):
    config, outcomes = flow
    monkeypatch.setattr(dogfood, "fetch", lambda *args: "a" * 40)
    outcomes.append(False)

    assert dogfood.do_update(config, FakeRunner(), {}, force=True) == 1
    assert links(config) == ("a", "z")
    assert outcomes == []


def test_rollback_swaps_links_and_undoes_itself_when_unhealthy(flow) -> None:
    config, outcomes = flow
    outcomes.extend([False, True])

    assert dogfood.do_rollback(config, FakeRunner(), {}) == 1
    assert links(config) == ("a", "z")
    assert dogfood.read_state(config)["last_rollback"]["undone"] is True


@pytest.fixture
def user_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(dogfood.platform, "system", lambda: "Linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    path = tmp_path / "xdg" / "systemd" / "user" / dogfood.HOST_SYSTEMD_UNIT
    path.parent.mkdir(parents=True)
    path.write_bytes(SYSTEMD_WRAPPED)
    return path


def test_setup_backs_up_a_users_unit_once_and_uninstall_restores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_unit: Path, flow
) -> None:
    config, outcomes = flow
    environ = {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    monkeypatch.setattr(dogfood, "check_tools", lambda config: [])
    monkeypatch.setattr(dogfood, "lingering", lambda: True)
    backup = config.home / "backup" / dogfood.HOST_SYSTEMD_UNIT

    with pytest.raises(dogfood.DogfoodError, match="without that wrapper"):
        dogfood.do_setup(config, FakeRunner(), environ, argparse.Namespace(replace_existing=False))
    assert not backup.exists()

    outcomes.append(True)
    dogfood.do_setup(config, FakeRunner(), environ, argparse.Namespace(replace_existing=True))
    assert backup.read_bytes() == SYSTEMD_WRAPPED

    # A later replace must not clobber the original backup with some other unit.
    user_unit.write_bytes(b'[Service]\nExecStart="/opt/other" "host-service-entry"\n')
    outcomes.append(True)
    dogfood.do_setup(config, FakeRunner(), environ, argparse.Namespace(replace_existing=True))
    assert backup.read_bytes() == SYSTEMD_WRAPPED

    runner = FakeRunner()
    dogfood.do_uninstall(config, runner, environ, argparse.Namespace(purge=False))
    assert user_unit.read_bytes() == SYSTEMD_WRAPPED
    assert ["systemctl", "--user", "enable", "--now", dogfood.HOST_SYSTEMD_UNIT] in runner.commands


def test_a_unit_dogfood_wrote_through_a_wrapper_is_recognized_as_its_own(
    tmp_path: Path, user_unit: Path
) -> None:
    config = make_config(tmp_path)
    assert not dogfood.existing_host(config, {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}).ours

    dogfood.record_host_unit(config, {"XDG_CONFIG_HOME": str(tmp_path / "xdg")})

    assert dogfood.existing_host(config, {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}).ours
    user_unit.write_bytes(SYSTEMD_WRAPPED + b"# edited by the user\n")
    assert not dogfood.existing_host(config, {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}).ours


def test_resume_records_the_prior_value_once_and_uninstall_restores_it(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    (config.releases / "r").mkdir(parents=True)
    dogfood.switch_links(config, config.releases / "r", None)

    class PriorRunner(FakeRunner):
        def run(self, args, **kwargs):
            result = super().run(args, **kwargs)
            if dogfood.READ_RESUME_CODE in result.args:
                result.stdout = '{"present": false, "value": null}'
            return result

    runner = PriorRunner()
    dogfood.enable_resume(config, runner, {})
    dogfood.enable_resume(config, runner, {})
    reads = [argv for argv in runner.commands if dogfood.READ_RESUME_CODE in argv]
    assert len(reads) == 1
    assert dogfood.read_state(config)["resume_prior"] == {"present": False, "value": None}

    dogfood.restore_resume(config, runner, {})
    restore = runner.commands[-1]
    assert dogfood.RESTORE_RESUME_CODE in restore
    assert restore[-1] == '{"present": false, "value": null}'
    assert "resume_prior" not in dogfood.read_state(config)


def test_launchd_unload_wait_polls_until_the_job_is_gone(monkeypatch) -> None:
    monkeypatch.setattr(dogfood.time, "sleep", lambda seconds: None)
    runner = FakeRunner({"print": [0, 0, 113]})

    dogfood.wait_launchd_unloaded(runner, "gui/1/ai.omnigent.dogfood-ui")

    assert [argv[1] for argv in runner.commands] == ["print", "print", "print"]

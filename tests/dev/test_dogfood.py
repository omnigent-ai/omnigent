"""The dogfood script keeps a host and UI on the latest main without touching other checkouts."""

import argparse
import importlib.util
import json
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
    assert make_config(tmp_path, OMNIGENT_DOGFOOD_KEEP="1").keep == 2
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
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "PROVIDER_KEY",
        "BASH_FUNC_helper%%": "() { true; }",
    }

    plain = dogfood.host_enable_environment(make_config(tmp_path), caller)
    assert plain == {
        "PATH": "/usr/bin",
        "OMNIGENT_DATABRICKS_ORG_PIN": "https://omnigent.example.com?o=1",
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "PROVIDER_KEY",
    }

    wrapped = dogfood.host_enable_environment(
        make_config(tmp_path, OMNIGENT_DOGFOOD_WRAPPER_COMMAND="checkout-wrapper run"), caller
    )
    assert wrapped["OMNIGENT_WRAPPER_COMMAND"] == "checkout-wrapper run"


SYSTEMD_WRAPPED = b"""[Service]
Environment="PATH=/usr/bin"
ExecStart="/opt/tools/corp" "omni" "host-service-entry" "--server" "https://omnigent.example.com"
"""


def test_classify_tells_own_units_from_users_and_names_the_wrapper(tmp_path: Path) -> None:
    host = dogfood.classify_host_service(
        Path("/u/omnigent-host.service"), SYSTEMD_WRAPPED, tmp_path, "Linux"
    )
    assert not host.ours
    assert host.wrapper == ("/opt/tools/corp", "omni")
    message = dogfood.describe_wrapper_drop(host)
    assert "`/opt/tools/corp omni`" in message
    assert "without that wrapper" in message

    home = tmp_path / "home"
    python = f"{home}/current/.venv/bin/python"
    ours = f'ExecStart="{python}" "-P" "-m" "omnigent.host.service_entry" "--server" "x"\n'
    assert dogfood.classify_host_service(Path("u"), ours.encode(), home, "Linux").ours
    plist = plistlib.dumps(
        {"ProgramArguments": ["/usr/bin/python3", "-m", "omnigent.host.service_entry"]}
    )
    host = dogfood.classify_host_service(Path("p"), plist, home, "Darwin")
    assert (host.ours, host.wrapper) == (False, ())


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
    # Environment= values are literal in systemd; only ExecStart arguments expand `$`.
    assert 'Environment="PATH=/bin:$HOME/bin"' in unit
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


class FakeSystem:
    """Stands in for every subprocess the script runs: git, uv, pnpm, omnigent, systemctl."""

    def __init__(self, tmp_path: Path, config: "dogfood.Config") -> None:
        self.config = config
        self.unit = tmp_path / "xdg" / "systemd" / "user" / dogfood.HOST_SYSTEMD_UNIT
        self.latest = "b" * 40
        self.host_pid: int | None = None
        self.broken: set[str] = set()
        self.global_config: dict[str, object] = {"host": {"name": "box"}}
        self.returncodes: dict[str, int] = {}
        self.launchd_loaded = 0
        self.commands: list[list[str]] = []
        self.envs: list[dict[str, str]] = []
        self.restart_fails: set[str] = set()

    def code(self, key: str) -> int:
        return self.returncodes.get(key, 0)

    def running_release(self) -> str | None:
        current = dogfood.resolve_link(self.config.current)
        return current.name if current else None

    def daemons(self, argv: list[str]) -> list[dict[str, object]]:
        found = []
        if self.host_pid is not None:
            healthy = self.running_release() not in self.broken
            found.append(
                {
                    "process": "online",
                    "host_status": "online" if healthy else "offline",
                    "pid": self.host_pid,
                    "server_url": self.config.server,
                    "sessions": [],
                }
            )
        if "--server" not in argv:
            # Another workspace's healthy host; only shown when status isn't scoped.
            found.append({"process": "online", "host_status": "online", "pid": 999})
        return found

    def omnigent(self, args: list[str], env: dict[str, str]) -> tuple[int, str]:
        if args[:2] == ["host", "status"]:
            return 0, json.dumps({"daemons": self.daemons(args)})
        if args[:2] == ["host", "enable"]:
            if self.code("enable"):
                return self.code("enable"), ""
            kept = [f'Environment="{k}={v}"' for k, v in sorted(env.items()) if k != "PATH"]
            python = self.config.current / ".venv" / "bin" / "python"
            self.unit.parent.mkdir(parents=True, exist_ok=True)
            self.unit.write_text(
                "[Service]\n" + "\n".join(kept) + f'\nExecStart="{python}" "-P" "-m"\n'
            )
            self.host_pid = (self.host_pid or 100) + 1
            return 0, ""
        if args[:2] == ["host", "disable"]:
            self.unit.unlink(missing_ok=True)
            self.host_pid = None
            return 0, ""
        return 0, ""

    def python(self, code: str, argv: list[str]) -> tuple[int, str]:
        host = self.global_config.setdefault("host", {})
        assert isinstance(host, dict)
        if code == dogfood.READ_RESUME_CODE:
            key = "recover_interrupted_sessions"
            return 0, json.dumps({"present": key in host, "value": host.get(key)})
        if code == dogfood.SET_RESUME_CODE:
            host["recover_interrupted_sessions"] = True
        if code == dogfood.RESTORE_RESUME_CODE:
            if self.code("restore"):
                return self.code("restore"), ""
            prior = json.loads(argv[-1])
            host.pop("recover_interrupted_sessions", None)
            if prior["present"]:
                host["recover_interrupted_sessions"] = prior["value"]
        return 0, ""

    def __call__(self, argv, cwd=None, env=None, **kwargs):
        argv = [str(part) for part in argv]
        self.commands.append(argv)
        self.envs.append(dict(env or {}))
        code, out = 0, ""
        if argv[0] == "git":
            if "clone" in argv:
                (Path(argv[-1]) / ".git").mkdir(parents=True)
            elif "rev-parse" in argv:
                out = self.latest + "\n"
            elif argv[3:5] == ["worktree", "add"]:
                Path(argv[-2]).mkdir(parents=True)
            elif argv[3:5] == ["worktree", "remove"]:
                dogfood.shutil.rmtree(argv[-1], ignore_errors=True)
        elif argv[0] == "uv":
            code = self.code("uv")
        elif "-c" in argv:
            code, out = self.python(argv[argv.index("-c") + 1], argv)
        elif "-m" in argv and "omnigent" in argv:
            code, out = self.omnigent(argv[argv.index("omnigent") + 1 :], dict(env or {}))
        elif argv[0] == "systemctl" and "restart" in argv and dogfood.HOST_SYSTEMD_UNIT in argv:
            code = 1 if self.running_release() in self.restart_fails else 0
            if not code:
                self.host_pid = (self.host_pid or 100) + 1
        elif argv[0] == "loginctl":
            out = "Linger=yes\n"
        elif argv[0] == "launchctl" and argv[1] == "print":
            code = 0 if self.launchd_loaded else 113
            self.launchd_loaded = max(0, self.launchd_loaded - 1)
        return dogfood.subprocess.CompletedProcess(argv, code, out, "")

    def ran(self, *words: str) -> bool:
        return any(all(word in argv for word in words) for argv in self.commands)


@pytest.fixture
def system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeSystem:
    config = make_config(
        tmp_path,
        OMNIGENT_DOGFOOD_UI="0",
        OMNIGENT_DOGFOOD_HEALTH_TIMEOUT="0.2",
        OMNIGENT_DOGFOOD_DRAIN_TIMEOUT="0.2",
    )
    fake = FakeSystem(tmp_path, config)
    monkeypatch.setattr(dogfood.subprocess, "run", fake)
    monkeypatch.setattr(dogfood.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(dogfood.platform, "system", lambda: "Linux")
    monkeypatch.setattr(dogfood.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(dogfood, "RECOVERY_SETTLE_S", 0)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    return fake


def runner() -> "dogfood.Runner":
    return dogfood.Runner(open(os.devnull, "w"))


def environ_for(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {"PATH": "/usr/bin", "XDG_CONFIG_HOME": str(tmp_path / "xdg"), **extra}


def setup_args(replace: bool = False) -> argparse.Namespace:
    return argparse.Namespace(replace_existing=replace, foreground=True)


def install(system: FakeSystem, tmp_path: Path, sha: str, **extra: str) -> None:
    system.latest = sha * 40
    dogfood.do_setup(system.config, runner(), environ_for(tmp_path, **extra), setup_args(True))


def links(config: "dogfood.Config") -> tuple[str | None, str | None]:
    current, previous = dogfood.resolve_link(config.current), dogfood.resolve_link(config.previous)
    return (current.name[0] if current else None, previous.name[0] if previous else None)


def update(system: FakeSystem, tmp_path: Path, sha: str, *, force: bool = False) -> int:
    system.latest = sha * 40
    environ = dogfood.detach_environment(system.config, environ_for(tmp_path))
    return dogfood.do_update(system.config, runner(), environ, force=force)


def test_update_moves_both_links_and_restarts_the_installed_unit(system, tmp_path) -> None:
    install(system, tmp_path, "a", OMNIGENT_DISABLE_KEYRING="1")
    installed = system.unit.read_bytes()
    pid = system.host_pid

    assert update(system, tmp_path, "b") == 0

    assert links(system.config) == ("b", "a")
    assert system.host_pid != pid
    # A detached update sees only an allowlisted environment, so it must not rewrite the unit.
    assert system.unit.read_bytes() == installed
    assert b"OMNIGENT_DISABLE_KEYRING=1" in installed
    assert dogfood.read_state(system.config)["last_update"]["result"] == "ok"


def test_an_unrelated_healthy_host_does_not_hide_a_failed_update(system, tmp_path) -> None:
    install(system, tmp_path, "a")
    system.broken.add("b" * 12)

    assert update(system, tmp_path, "b") == 1

    assert links(system.config) == ("a", None)
    assert all("--server" in argv for argv in system.commands if "status" in argv)


@pytest.mark.parametrize(
    ("failure", "result"),
    [("restart", "rolled back"), ("unit-dir", "rollback failed")],
)
def test_any_failure_after_the_switch_rolls_both_links_back(
    system, tmp_path, failure, result
) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    if failure == "restart":
        system.restart_fails.add("b" * 12)
    else:
        # The UI unit path can't be written: an OSError, and the rollback hits it too.
        object.__setattr__(system.config, "ui", True)
        dogfood.ui_service_path(environ_for(tmp_path)).mkdir(parents=True)

    assert update(system, tmp_path, "b") == 1

    assert links(system.config) == ("a", "z")
    assert dogfood.read_state(system.config)["last_update"]["result"] == result


def test_failed_build_leaves_the_running_release_alone(system, tmp_path) -> None:
    install(system, tmp_path, "a")
    pid = system.host_pid
    system.returncodes["uv"] = 1

    assert update(system, tmp_path, "b") == 1

    assert links(system.config) == ("a", None)
    assert system.host_pid == pid
    assert not (system.config.releases / ("b" * 12)).exists()
    assert dogfood.read_state(system.config)["last_update"]["result"].startswith("failed")


def test_forced_update_of_the_current_release_does_not_roll_onto_itself(system, tmp_path):
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    system.broken.add("a" * 12)

    assert update(system, tmp_path, "a", force=True) == 1
    assert links(system.config) == ("a", "z")


def test_a_failed_rollback_undoes_itself(system, tmp_path) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    system.broken.add("z" * 12)

    assert dogfood.do_rollback(system.config, runner(), environ_for(tmp_path)) == 1

    assert links(system.config) == ("a", "z")
    assert dogfood.read_state(system.config)["last_rollback"]["outcome"] == "rolled back"


def test_each_installation_keeps_its_own_backup(system, tmp_path) -> None:
    environ = environ_for(tmp_path)
    system.unit.parent.mkdir(parents=True)
    system.unit.write_bytes(SYSTEMD_WRAPPED)

    with pytest.raises(dogfood.DogfoodError, match="without that wrapper"):
        dogfood.do_setup(system.config, runner(), environ, setup_args(False))
    assert not (system.config.home / "backup").exists()

    install(system, tmp_path, "a")
    dogfood.do_uninstall(system.config, runner(), environ, argparse.Namespace(purge=False))
    assert system.unit.read_bytes() == SYSTEMD_WRAPPED

    # The user installs a different host of their own, then dogfoods again.
    other = SYSTEMD_WRAPPED.replace(b"/opt/tools/corp", b"/opt/tools/other")
    system.unit.write_bytes(other)
    install(system, tmp_path, "a")
    dogfood.do_uninstall(system.config, runner(), environ, argparse.Namespace(purge=False))
    assert system.unit.read_bytes() == other
    assert system.ran("systemctl", "--user", "enable", "--now", dogfood.HOST_SYSTEMD_UNIT)


def test_a_unit_dogfood_wrote_through_a_wrapper_is_recognized_as_its_own(system, tmp_path) -> None:
    config, environ = system.config, environ_for(tmp_path)
    system.unit.parent.mkdir(parents=True)
    system.unit.write_bytes(SYSTEMD_WRAPPED)
    assert not dogfood.existing_host(config, environ).ours

    dogfood.record_host_unit(config, environ)

    assert dogfood.existing_host(config, environ).ours
    system.unit.write_bytes(SYSTEMD_WRAPPED + b"# edited by the user\n")
    assert not dogfood.existing_host(config, environ).ours


@pytest.mark.parametrize("command", ["setup", "uninstall"])
def test_setup_and_uninstall_detach_before_touching_the_host(
    system, tmp_path, monkeypatch, command
) -> None:
    for name, value in environ_for(tmp_path).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("OMNIGENT_DOGFOOD_HOME", str(system.config.home))
    monkeypatch.setenv("OMNIGENT_DOGFOOD_SERVER", system.config.server)
    detached: list[list[str]] = []
    monkeypatch.setattr(dogfood, "detach", lambda config, environ, args: detached.append(args))
    system.host_pid = 101

    assert dogfood.main([command]) in (0, None)

    assert detached and detached[0][0] == command
    assert not system.ran("host", "enable") and not system.ran("host", "disable")
    assert system.host_pid == 101


def test_resume_setting_is_restored_and_kept_when_restoring_fails(system, tmp_path) -> None:
    install(system, tmp_path, "a")
    assert system.global_config["host"] == {"name": "box", "recover_interrupted_sessions": True}
    system.returncodes["restore"] = 1

    with pytest.raises(dogfood.DogfoodError, match="recover_interrupted_sessions"):
        dogfood.do_uninstall(
            system.config, runner(), environ_for(tmp_path), argparse.Namespace(purge=False)
        )
    assert dogfood.read_state(system.config)["resume_prior"] == {"present": False, "value": None}

    system.returncodes["restore"] = 0
    install(system, tmp_path, "a")
    dogfood.do_uninstall(
        system.config, runner(), environ_for(tmp_path), argparse.Namespace(purge=False)
    )
    assert system.global_config["host"] == {"name": "box"}
    assert "resume_prior" not in dogfood.read_state(system.config)


def test_resume_restore_rewrites_the_real_config_file(tmp_path, monkeypatch) -> None:
    config_home = tmp_path / "cfg"
    config_home.mkdir()
    (config_home / "config.yaml").write_text("host:\n  name: box\n")
    config = make_config(tmp_path)
    (config.releases / "r").mkdir(parents=True)
    dogfood.switch_links(config, config.releases / "r", None)
    monkeypatch.setattr(dogfood, "release_python", lambda release: Path(sys.executable))
    environ = {"OMNIGENT_CONFIG_HOME": str(config_home), "HOME": str(tmp_path)}

    dogfood.enable_resume(config, runner(), environ)
    assert "recover_interrupted_sessions: true" in (config_home / "config.yaml").read_text()

    config_home.chmod(0o500)
    (config_home / "config.yaml").chmod(0o400)
    try:
        with pytest.raises(dogfood.DogfoodError):
            dogfood.restore_resume(config, runner(), environ)
        assert "resume_prior" in dogfood.read_state(config)
    finally:
        config_home.chmod(0o700)
        (config_home / "config.yaml").chmod(0o600)

    dogfood.restore_resume(config, runner(), environ)
    text = (config_home / "config.yaml").read_text()
    assert "recover_interrupted_sessions" not in text and "name: box" in text


@pytest.mark.parametrize("still_loaded", [0, 10_000])
def test_launchd_ui_install_waits_for_the_old_job_to_unload(
    system, tmp_path, monkeypatch, still_loaded
) -> None:
    monkeypatch.setattr(dogfood.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(dogfood.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(dogfood, "LAUNCHD_UNLOAD_TIMEOUT_S", 0.05)
    system.launchd_loaded = still_loaded
    plist = tmp_path / "Library" / "LaunchAgents" / f"{dogfood.UI_LAUNCHD_LABEL}.plist"

    if still_loaded:
        with pytest.raises(dogfood.DogfoodError, match="did not unload"):
            dogfood.install_ui(system.config, runner(), {})
        assert not plist.exists()
        assert not system.ran("launchctl", "bootstrap")
    else:
        dogfood.install_ui(system.config, runner(), {})
        payload = plistlib.loads(plist.read_bytes())
        assert payload["ProgramArguments"][:2] == [
            str(system.config.current / "web/node_modules/.bin/vite"),
            "preview",
        ]
        assert system.ran("launchctl", "bootstrap")


def test_settings_shows_the_saved_values(tmp_path, monkeypatch, capsys) -> None:
    home = tmp_path / "home"
    dogfood.write_env_file(
        home / "config.env", {"OMNIGENT_DOGFOOD_SERVER": "https://saved.example.com"}
    )
    monkeypatch.setenv("OMNIGENT_DOGFOOD_HOME", str(home))
    monkeypatch.delenv("OMNIGENT_DOGFOOD_SERVER", raising=False)

    assert dogfood.main(["settings"]) == 0
    assert "OMNIGENT_DOGFOOD_SERVER=https://saved.example.com" in capsys.readouterr().out


def test_logs_are_private_and_hide_credentials_in_urls(tmp_path) -> None:
    config = make_config(tmp_path)
    log = dogfood.open_log(config, "update", {})
    dogfood.Runner(log).say("$ uv sync --index-url https://user:hunter2@mirror.example.com/simple")
    log.flush()

    (path,) = config.logs.glob("update-*.log")
    assert path.stat().st_mode & 0o777 == 0o600
    text = path.read_text()
    assert "hunter2" not in text and "https://***@mirror.example.com" in text


def test_a_rollback_that_fails_too_is_reported_as_such(system, tmp_path) -> None:
    install(system, tmp_path, "a")
    system.broken.update({"a" * 12, "b" * 12})

    assert update(system, tmp_path, "b") == 1

    assert links(system.config) == ("a", None)
    assert dogfood.read_state(system.config)["last_update"]["result"] == "rollback failed"


def test_detached_setup_passes_what_host_enable_keeps_and_no_other_secrets(
    system, tmp_path, monkeypatch
) -> None:
    caller = {
        **environ_for(tmp_path),
        "HOME": str(tmp_path),
        "OMNIGENT_DOGFOOD_HOME": str(system.config.home),
        "OMNIGENT_DOGFOOD_SERVER": system.config.server,
        "OMNIGENT_DISABLE_KEYRING": "1",
        "DATABRICKS_HOST": "https://workspace.example.com",
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "PROVIDER_KEY",
        "PROVIDER_KEY": "listed-for-the-host",
        "GITHUB_TOKEN": "tok-secret-1",
        "OPENAI_API_KEY": "tok-secret-2",
        "OMNIGENT_API_KEY": "tok-secret-3",
        "OMNIGENT_SERVICE_TOKEN": "tok-secret-4",
        "BASH_FUNC_helper%%": "() { true; }",
    }
    monkeypatch.setattr(dogfood.os, "environ", caller)

    assert dogfood.main(["setup"]) == 0

    (index,) = [i for i, argv in enumerate(system.commands) if argv[0] == "systemd-run"]
    argv, env = system.commands[index], system.envs[index]
    names = {part.removeprefix("--setenv=") for part in argv if part.startswith("--setenv=")}
    assert names == set(env)
    assert {"OMNIGENT_DISABLE_KEYRING", "DATABRICKS_HOST", "PROVIDER_KEY"} <= names
    assert "OMNIGENT_RUNNER_ENV_PASSTHROUGH" in names
    forbidden = {"GITHUB_TOKEN", "OPENAI_API_KEY", "OMNIGENT_API_KEY", "OMNIGENT_SERVICE_TOKEN"}
    assert not names & {*forbidden, "BASH_FUNC_helper%%"}
    assert not any("tok-secret" in part for part in argv)
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert b"tok-secret" not in path.read_bytes(), path


def test_a_detached_purge_logs_outside_the_home_it_deletes(system, tmp_path) -> None:
    dogfood.detach(system.config, environ_for(tmp_path), ["uninstall", "--purge"])

    (env,) = [
        env
        for argv, env in zip(system.commands, system.envs, strict=True)
        if argv[0] == "systemd-run"
    ]
    log = Path(env["OMNIGENT_DOGFOOD_LOG"])
    assert system.config.home not in log.parents
    assert log.parent == system.config.home.parent


def test_setup_keeps_the_omnigent_names_the_host_keeps() -> None:
    from omnigent.host import connect, identity_env

    host_kept = {
        name for name in connect._RUNNER_ENV_ALLOWLIST if name.startswith("OMNIGENT_")
    } | {
        identity_env.HOST_ID_ENV_VAR,
        identity_env.HOST_NAME_ENV_VAR,
        identity_env.HOST_TOKEN_ENV_VAR,
    }
    host_prefixes = {
        prefix
        for prefix in connect._RUNNER_ENV_ALLOWLIST_PREFIXES
        if prefix.startswith("OMNIGENT_")
    }

    assert host_kept == dogfood.HOST_KEPT_OMNIGENT_NAMES
    assert set(dogfood.HOST_KEPT_OMNIGENT_PREFIXES) == host_prefixes

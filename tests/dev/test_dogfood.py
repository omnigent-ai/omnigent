"""The dogfood script keeps a host on the latest main without touching other checkouts."""

import contextlib
import importlib.util
import json
import os
import shlex
import signal
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from omnigent.cli import _build_host_daemon_env
from omnigent.host import service as host_service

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
    saved = {
        "OMNIGENT_DOGFOOD_SERVER": "https://saved.example.com",
        "OMNIGENT_DOGFOOD_KEEP": "3",
        "OMNIGENT_DOGFOOD_UV_SYNC_ARGS": "--extra all --index-url https://mirror.example.com/simple",
        "Q": "it's",
    }
    # Private from creation on, not only after a chmod: settings can hold index credentials.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dogfood.Path, "chmod", lambda path, mode: None)
        old_umask = os.umask(0o022)
        try:
            dogfood.write_env_file(home / "config.env", saved)
        finally:
            os.umask(old_umask)
    assert (home / "config.env").stat().st_mode & 0o777 == 0o600
    assert dogfood.read_env_file(home / "config.env") == saved

    config = dogfood.load_config(
        {"OMNIGENT_DOGFOOD_HOME": str(home), "OMNIGENT_DOGFOOD_SERVER": "https://env.example.com"}
    )

    assert config.server == "https://env.example.com"
    assert config.keep == 3
    assert config.ref == "main"
    assert config.uv_sync_args == (
        "--extra",
        "all",
        "--index-url",
        "https://mirror.example.com/simple",
    )
    assert make_config(tmp_path / "fresh").uv_sync_args == ("--frozen", "--extra", "all")
    assert config.current == home / "current"
    assert make_config(tmp_path, OMNIGENT_DOGFOOD_KEEP="1").keep == 2
    with pytest.raises(dogfood.DogfoodError, match="numeric"):
        make_config(tmp_path, OMNIGENT_DOGFOOD_HEALTH_TIMEOUT="soon")


def test_omnigent_commands_never_inherit_a_wrapper_or_the_calling_session(tmp_path: Path) -> None:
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

    assert dogfood.host_enable_environment(make_config(tmp_path), caller) == {
        "PATH": "/usr/bin",
        "OMNIGENT_DATABRICKS_ORG_PIN": "https://omnigent.example.com?o=1",
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "PROVIDER_KEY",
    }
    # Where an operator requires the wrapper, only the opt-in adds the bypass, and only here.
    guarded = {"PATH": "/bin", "OMNIGENT_REQUIRE_WRAPPER": "1"}
    assert "OMNIGENT_WRAPPER_BYPASS" not in dogfood.host_enable_environment(
        make_config(tmp_path), guarded
    )
    opted_in = make_config(tmp_path, OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED="1")
    dogfood.check_wrapper_policy(opted_in, guarded)
    assert dogfood.host_enable_environment(opted_in, guarded)["OMNIGENT_WRAPPER_BYPASS"] == "1"
    assert "OMNIGENT_WRAPPER_BYPASS" not in dogfood.host_enable_environment(
        opted_in, {"PATH": "/bin"}
    )


SYSTEMD_WRAPPED = b"""[Service]
Environment="PATH=/usr/bin"
ExecStart="/opt/tools/corp" "omni" "host-service-entry" "--server" "https://omnigent.example.com"
"""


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


def test_detached_update_passes_only_allowlisted_names_and_never_writes_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path, OMNIGENT_DOGFOOD_PASS_ENV="EXTRA_FLAG,MULTILINE")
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
        "MULTILINE": "first\nsecond",
        "OMNIGENT_DOGFOOD_SERVER": "https://omnigent.example.com",
    }

    dogfood.detach(config, caller, ["update"])
    dogfood.detach(config, caller, ["update"])

    (argv, env), (second_argv, _) = calls
    assert "--setenv=PATH" in argv and "--setenv=EXTRA_FLAG" in argv
    assert "OMNIGENT_DOGFOOD_SERVER" in env and "GITHUB_TOKEN" not in env
    assert env["MULTILINE"] == "first\nsecond" and "--setenv=MULTILINE" in argv
    assert not any("tok-secret" in part for part in argv)
    assert argv[-2:] == ["update", "--foreground"]
    # The updater's interpreter ignores PYTHONPATH/PYTHONHOME from the user manager.
    script = argv.index(str(system_script(config)))
    assert argv[script - 2 : script] == [sys.executable, "-I"]
    assert env["OMNIGENT_DOGFOOD_DETACHED"] == "1"
    # A stop's SIGTERM ends the drain at once, but the rollback it starts needs the host's
    # own stop (systemd's default 90 s) and the health wait before systemd may SIGKILL it.
    (stop_timeout,) = [a for a in argv if a.startswith("--property=TimeoutStopSec=")]
    assert int(stop_timeout.split("=")[-1]) >= config.health_timeout + 90
    unit_names = {next(a for a in args if a.startswith("--unit=")) for args in (argv, second_argv)}
    assert len(unit_names) == 2
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert b"tok-secret" not in path.read_bytes(), path


def system_script(config: "dogfood.Config") -> Path:
    return config.home / "bin" / "dogfood.py"


def test_update_lock_allows_one_update_at_a_time(system, tmp_path: Path) -> None:
    config = system.config
    saved = config.home / "config.env"
    # Two first setups for different servers both passed the saved-server check.
    loser = make_config(tmp_path, OMNIGENT_DOGFOOD_SERVER="https://other.example.com")
    loser_environ = environ_for(tmp_path, OMNIGENT_DOGFOOD_SERVER=loser.server)
    with dogfood.update_lock(config):
        with pytest.raises(dogfood.DogfoodError, match="Another"):
            with dogfood.update_lock(config):
                pass
        # The winner has saved its settings and holds the lock; the loser changes nothing.
        dogfood.write_env_file(saved, {"OMNIGENT_DOGFOOD_SERVER": config.server})
        winner = saved.read_bytes()
        with pytest.raises(dogfood.DogfoodError, match="Another"):
            dogfood.do_setup(loser, runner(), loser_environ)
        assert saved.read_bytes() == winner
        assert not (config.home / "bin" / "dogfood.py").exists()
    # Once the winner is done, the saved-server check runs again under the lock.
    with pytest.raises(dogfood.DogfoodError, match="doesn't switch servers"):
        dogfood.do_setup(loser, runner(), loser_environ)
    assert saved.read_bytes() == winner


def test_operator_wrapper_requirement_stops_every_host_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OMNIGENT_DOGFOOD_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OMNIGENT_DOGFOOD_SERVER", "https://omnigent.example.com")
    monkeypatch.setenv("OMNIGENT_REQUIRE_WRAPPER", "1")
    started: list[object] = []
    monkeypatch.setattr(dogfood.subprocess, "Popen", lambda *args, **kwargs: started.append(args))
    monkeypatch.setattr(dogfood.subprocess, "run", lambda *args, **kwargs: started.append(args))

    for command in (["setup"], ["update"], ["rollback"]):
        assert dogfood.main(command) == 1
        assert "OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED=1" in capsys.readouterr().err

    assert started == []
    assert not (tmp_path / "home").exists()


class FakeSystem:
    """Stands in for every subprocess the script runs: git, uv, pnpm, omnigent, systemctl."""

    def __init__(self, tmp_path: Path, config: "dogfood.Config") -> None:
        self.config = config
        self.unit = tmp_path / "xdg" / "systemd" / "user" / dogfood.HOST_SYSTEMD_UNIT
        self.latest = "b" * 40
        self.host_pid: int | None = None
        self.last_pid = 100
        # The host service's main process; differs from host_pid for a manually started host.
        self.service_pid: int | None = None
        # The release the host process was started from, which can differ from `current`.
        self.host_release: str | None = None
        self.on_status: Callable[[], None] | None = None
        # `host status` calls so far, and how call N fails ("exit", "error" or None).
        self.status_calls = 0
        self.status_failure: Callable[[int], str | None] | None = None
        # Releases whose interpreter is gone after the build, so `host status` can't launch.
        self.missing_python: set[str] = set()
        self.broken: set[str] = set()
        self.returncodes: dict[str, int] = {}
        # Restarting the host can't even launch systemctl for these releases.
        self.restart_raises: set[str] = set()
        self.commands: list[list[str]] = []
        # A controlled clock: sleeping advances it, and each command records when it ran.
        self.now = 0.0
        self.started_at: list[float] = []
        self.envs: list[Mapping[str, str] | None] = []
        # The environment each command really got: its own, or the process's inherited one.
        self.effective_envs: list[dict[str, str]] = []
        self.restart_fails: set[str] = set()
        self.running_sessions: list[dict[str, object]] = []
        # What systemd has loaded: drop-ins that override the unit file, and whether its
        # loaded copy is stale.
        self.drop_ins: list[str] = []
        # The user manager doesn't answer `systemctl show` for the loaded unit, e.g. bus down.
        self.discovery_fails = False
        self.fragment: str | None = None
        self.on_enable: Callable[[], None] | None = None
        # Runs once `host enable` has replaced the unit; may raise, or return an exit code.
        self.after_unit_written: Callable[[], int] | None = None
        # Runs when the host unit is started, before it comes up.
        self.on_start: Callable[[], None] | None = None
        # Runs during the release build, e.g. to install a foreign unit meanwhile.
        self.on_build: Callable[[], None] | None = None
        # Host lifecycle steps in order, with the release `current` named at each.
        self.events: list[tuple[str, str | None]] = []
        # Releases whose host survives `systemctl stop`, which then fails.
        self.stop_fails: set[str] = set()
        # The daemon registry the host registered in; `host status` elsewhere can't see it.
        self.host_data_dir: str | None = None
        # `systemctl show --property=MainPID` answers this (exit code, output) instead.
        self.main_pid_reply: tuple[int, str] | None = None
        # Hosts started by hand in other registries: data directory -> pid.
        self.other_hosts: dict[str, int] = {}
        # Seconds a command takes on the clock; past its timeout it is killed instead.
        self.duration: Callable[[list[str]], float] | None = None

    def new_pid(self) -> int:
        """Like the kernel, never hand a stopped host's pid to the next one."""
        self.last_pid += 1
        return self.last_pid

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def code(self, key: str) -> int:
        return self.returncodes.get(key, 0)

    def running_release(self) -> str | None:
        current = dogfood.resolve_link(self.config.current)
        return current.name if current else None

    def daemons(self, argv: list[str], env: dict[str, str]) -> list[dict[str, object]]:
        found = []
        if self.host_pid is not None and env.get("OMNIGENT_DATA_DIR") == self.host_data_dir:
            # The release the host process runs, not whatever `current` names now.
            healthy = self.host_release not in self.broken
            found.append(
                {
                    "process": "online",
                    "host_status": "online" if healthy else "offline",
                    "pid": self.host_pid,
                    "server_url": self.config.server,
                    "sessions": self.running_sessions,
                }
            )
        for data_dir, pid in self.other_hosts.items():
            if env.get("OMNIGENT_DATA_DIR") == data_dir:
                found.append(
                    {
                        "process": "online",
                        "host_status": "online",
                        "pid": pid,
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
            if self.on_status is not None:
                self.on_status()
            self.status_calls += 1
            failure = self.status_failure(self.status_calls) if self.status_failure else None
            if failure == "exit":
                return 1, ""
            daemons = self.daemons(args, env)
            if failure == "error":
                # What the CLI reports when it can't list the host's sessions, e.g. auth.
                for daemon in daemons:
                    daemon.update(sessions=[], error="host status failed: 401 Unauthorized")
            return 0, json.dumps({"daemons": daemons})
        if args[:2] == ["host", "enable"]:
            if self.on_enable is not None:
                self.on_enable()
            if self.code("enable"):
                return self.code("enable"), ""
            # The real CLI's daemon environment and unit serialization, minus the service manager.
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(os, "environ", dict(env))
                environment = _build_host_daemon_env(server_url=self.config.server)
            python = self.config.current / ".venv" / "bin" / "python"
            command = [str(python), "-P", "-m", "omnigent.host.service_entry"]
            self.unit.parent.mkdir(parents=True, exist_ok=True)
            self.unit.write_bytes(
                host_service._systemd_unit(
                    command=[*command, "--server", self.config.server],
                    environment=host_service._clean_environment(environment),
                )
            )
            if self.after_unit_written is not None and (code := self.after_unit_written()):
                return code, ""
            self.host_pid = self.service_pid = self.new_pid()
            self.host_release = self.running_release()
            self.host_data_dir = env.get("OMNIGENT_DATA_DIR")
            self.events.append(("enable", self.host_release))
            return 0, ""
        if args[:2] == ["host", "disable"]:
            self.unit.unlink(missing_ok=True)
            self.host_pid = None
            return 0, ""
        return 0, ""

    def __call__(self, argv, cwd=None, env=None, **kwargs):
        argv = [str(part) for part in argv]
        self.commands.append(argv)
        self.envs.append(env)
        self.effective_envs.append(dict(env if env is not None else os.environ))
        self.started_at.append(self.now)
        seconds = self.duration(argv) if self.duration is not None else 0.0
        timeout = kwargs.get("timeout")
        if timeout is not None and seconds > timeout:
            self.now += timeout
            raise dogfood.subprocess.TimeoutExpired(argv, timeout)
        self.now += seconds
        launched = str(Path(argv[0]).resolve())
        if "status" in argv and any(name in launched for name in self.missing_python):
            raise FileNotFoundError(argv[0])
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
            if self.on_build is not None:
                self.on_build()
        elif "-I" in argv and "-c" in argv:
            code = self.code("smoke")
        elif "-m" in argv and "omnigent" in argv:
            code, out = self.omnigent(argv[argv.index("omnigent") + 1 :], dict(env or {}))
        elif argv[0] == "systemctl" and "stop" in argv and dogfood.HOST_SYSTEMD_UNIT in argv:
            self.events.append(("stop", self.running_release()))
            if self.host_release in self.stop_fails and self.host_pid is not None:
                code = 1
            else:
                self.host_pid = self.service_pid = None
        elif (
            argv[0] == "systemctl"
            and ("restart" in argv or "start" in argv)
            and dogfood.HOST_SYSTEMD_UNIT in argv
        ):
            self.events.append((argv[2], self.running_release()))
            if self.on_start is not None:
                self.on_start()
            if self.running_release() in self.restart_raises:
                raise OSError("systemctl: Exec format error")
            code = 1 if self.running_release() in self.restart_fails else 0
            if not code:
                self.host_pid = self.service_pid = self.new_pid()
                self.host_release = self.running_release()
        elif argv[0] == "systemctl" and "--property=MainPID" in argv:
            code, out = self.main_pid_reply or (0, f"{self.service_pid or 0}\n")
        elif argv[0] == "systemctl" and "--property=FragmentPath" in argv and self.discovery_fails:
            code = 1
        elif argv[0] == "systemctl" and "--property=FragmentPath" in argv:
            # systemd may load the unit from elsewhere, e.g. /etc/systemd/user, whether or
            # not the per-user file exists.
            fragment = self.fragment
            if fragment is None:
                fragment = str(self.unit) if self.unit.exists() else ""
            out = (
                f"FragmentPath={fragment}\n"
                f"DropInPaths={' '.join(self.drop_ins)}\nNeedDaemonReload=no\n"
            )
        return dogfood.subprocess.CompletedProcess(argv, code, out, "")

    def ran(self, *words: str) -> bool:
        return any(all(word in argv for word in words) for argv in self.commands)


@pytest.fixture
def system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeSystem:
    config = make_config(
        tmp_path,
        OMNIGENT_DOGFOOD_HEALTH_TIMEOUT="0.2",
        OMNIGENT_DOGFOOD_DRAIN_TIMEOUT="0.2",
    )
    fake = FakeSystem(tmp_path, config)
    monkeypatch.setattr(dogfood.subprocess, "run", fake)
    monkeypatch.setattr(dogfood.time, "sleep", fake.sleep)
    monkeypatch.setattr(dogfood.time, "monotonic", lambda: fake.now)
    monkeypatch.setattr(dogfood.platform, "system", lambda: "Linux")
    monkeypatch.setattr(dogfood.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    return fake


def runner() -> "dogfood.Runner":
    return dogfood.Runner(open(os.devnull, "w"))


def environ_for(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {
        "PATH": "/usr/bin",
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "OMNIGENT_CONFIG_HOME": str(tmp_path / "omnigent-config"),
        **extra,
    }


def install(system: FakeSystem, tmp_path: Path, sha: str, **extra: str) -> int:
    system.latest = sha * 40
    return dogfood.do_setup(system.config, runner(), environ_for(tmp_path, **extra))


def links(config: "dogfood.Config") -> tuple[str | None, str | None]:
    current, previous = dogfood.resolve_link(config.current), dogfood.resolve_link(config.previous)
    return (current.name[0] if current else None, previous.name[0] if previous else None)


def update(system: FakeSystem, tmp_path: Path, sha: str, *, force: bool = False) -> int:
    system.latest = sha * 40
    environ = dogfood.detach_environment(system.config, environ_for(tmp_path))
    return dogfood.do_update(system.config, runner(), environ, force=force)


def test_update_moves_both_links_and_restarts_the_installed_unit(system, tmp_path) -> None:
    headers = "x-coding-agent-mode: true\nx-coding-agent: claude-code"
    install(
        system,
        tmp_path,
        "a",
        OMNIGENT_DISABLE_KEYRING="1",
        OMNIGENT_RUNNER_ENV_PASSTHROUGH="ANTHROPIC_CUSTOM_HEADERS",
        ANTHROPIC_CUSTOM_HEADERS=headers,
        # Set for setup only: the host registers there, and the update must look there.
        OMNIGENT_DATA_DIR=str(tmp_path / "data 100%"),
    )
    system.running_sessions.append({"id": "s1", "status": "running"})
    installed = system.unit.read_bytes()
    # A multiline value forwarded to the host reaches its unit, escaped by the CLI's own code.
    escaped = 'Environment="ANTHROPIC_CUSTOM_HEADERS=x-coding-agent-mode: true\\nx-coding-agent:'
    assert escaped.encode() in installed
    pid = system.host_pid
    system.events.clear()

    assert update(system, tmp_path, "b") == 0

    assert links(system.config) == ("b", "a")
    assert system.host_pid != pid
    # The old host is stopped before `current` moves, so it never sees the new release.
    assert system.events == [("stop", "a" * 12), ("start", "b" * 12)]
    # A detached update sees only an allowlisted environment, so it must not rewrite the unit.
    assert system.unit.read_bytes() == installed
    assert b"OMNIGENT_DISABLE_KEYRING=1" in installed
    last_update = dogfood.read_state(system.config)["last_update"]
    # The drain saw the running turn, and the health check saw the new host.
    assert (last_update["result"], last_update["drain_timed_out"]) == ("ok", True)


@pytest.mark.parametrize(
    "main_pid_reply",
    # systemd names the live pid; the query fails, as on a lost user bus; or it's unreadable.
    [None, (1, ""), (0, "[not set]\n")],
    ids=["running", "query fails", "malformed"],
)
def test_a_rollback_leaves_the_links_while_the_failed_release_still_runs(
    system, tmp_path, main_pid_reply
):
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    system.broken.add("b" * 12)
    system.stop_fails.add("b" * 12)
    system.main_pid_reply = main_pid_reply

    assert update(system, tmp_path, "b") == 1

    # `current` must not move under a live host: it runs from its release's files.
    assert (system.host_release, links(system.config)) == ("b" * 12, ("b", "a"))
    assert system.host_pid is not None
    assert dogfood.read_state(system.config)["last_update"]["result"] == "rollback failed"


def test_an_unrelated_healthy_host_does_not_hide_a_failed_update(system, tmp_path) -> None:
    install(system, tmp_path, "a")
    system.broken.add("b" * 12)

    assert update(system, tmp_path, "b") == 1

    assert links(system.config) == ("a", None)
    assert all("--server" in argv for argv in system.commands if "status" in argv)


@pytest.mark.parametrize(
    ("failure", "result"),
    [
        ("restart", "rolled back"),
        ("restart, then no interpreter", "rolled back"),
        ("launch error", "rollback failed"),
    ],
)
def test_any_failure_after_the_switch_rolls_both_links_back(
    system, tmp_path, failure, result
) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    if failure.startswith("restart"):
        system.restart_fails.add("b" * 12)
        if failure.endswith("no interpreter"):
            system.missing_python.add("b" * 12)
    else:
        # An OSError launching systemctl, and the rollback hits it too.
        system.restart_raises.update({"a" * 12, "b" * 12})

    system.commands.clear()
    system.events.clear()

    assert update(system, tmp_path, "b") == 1

    assert links(system.config) == ("a", "z")
    assert dogfood.read_state(system.config)["last_update"]["result"] == result
    if result == "rolled back":
        assert system.host_release == "a" * 12
        # The rollback stops the failed host before moving `current` back, too.
        assert system.events == [
            ("stop", "a" * 12),
            ("start", "b" * 12),
            ("stop", "b" * 12),
            ("start", "a" * 12),
        ]
    if failure.endswith("no interpreter"):
        # The rollback's probe ran the old release's interpreter, not `current`'s.
        old_python = str(dogfood.release_python(system.config.releases / ("a" * 12)))
        assert any(argv[0] == old_python and "status" in argv for argv in system.commands)


def test_an_interrupt_after_the_restart_puts_the_old_release_back(system, tmp_path) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")

    seen_during_rollback: list[str] = []

    def record_state() -> None:
        seen_during_rollback.append(dogfood.read_state(system.config)["last_update"]["result"])

    def interrupt_once_the_new_host_runs() -> None:
        if system.host_release == "b" * 12:
            system.on_status = record_state
            raise KeyboardInterrupt

    system.on_status = interrupt_once_the_new_host_runs

    with pytest.raises(KeyboardInterrupt):
        update(system, tmp_path, "b")

    assert links(system.config) == ("a", "z")
    assert system.host_release == "a" * 12
    result = dogfood.read_state(system.config)["last_update"]["result"]
    assert result == "interrupted; rolled back"
    # If the rollback itself is killed, status still says what was going on.
    assert seen_during_rollback and set(seen_during_rollback) == {"interrupted; rolling back"}


@pytest.mark.parametrize("step", ["uv", "smoke"])
def test_failed_build_leaves_the_running_release_alone(system, tmp_path, step) -> None:
    install(system, tmp_path, "a")
    pid = system.host_pid
    # `uv sync` fails, or it succeeds and the new venv can't import the host entry point.
    system.returncodes[step] = 1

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


@pytest.mark.parametrize(
    ("target_healthy", "current_unusable"),
    [(True, False), (False, False), (True, True)],
    ids=["healthy", "unhealthy", "current's interpreter gone"],
)
def test_rollback_switches_to_previous_or_undoes_itself(
    system, tmp_path, target_healthy, current_unusable
) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    if not target_healthy:
        system.broken.add("z" * 12)
    if current_unusable:
        # The release being left can't run `host status`; the rollback mustn't need it.
        system.missing_python.add("a" * 12)

    code = dogfood.do_rollback(system.config, runner(), environ_for(tmp_path))

    rollback = dogfood.read_state(system.config)["last_rollback"]
    if target_healthy:
        assert code == 0 and links(system.config) == ("z", "a")
        assert system.host_release == "z" * 12 and rollback["outcome"] == "ok"
    else:
        assert code == 1 and links(system.config) == ("a", "z")
        assert system.host_release == "a" * 12 and rollback["outcome"] == "rolled back"


def test_an_update_doesnt_need_the_current_release_to_run_host_status(system, tmp_path):
    install(system, tmp_path, "a")
    system.missing_python.add("a" * 12)
    system.running_sessions.append({"id": "s1", "status": "running"})

    def turn_ends() -> None:
        system.running_sessions.clear()

    system.on_status = turn_ends

    assert update(system, tmp_path, "b") == 0

    # The drain asked through the new release, so it saw the turn end instead of timing out.
    last_update = dogfood.read_state(system.config)["last_update"]
    assert (last_update["result"], last_update["drain_timed_out"]) == ("ok", False)
    assert links(system.config) == ("b", "a") and system.host_release == "b" * 12


def test_rollback_and_update_never_restart_a_host_unit_dogfood_did_not_write(
    system, tmp_path
) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    system.unit.write_bytes(SYSTEMD_WRAPPED)
    pid = system.host_pid

    with pytest.raises(dogfood.DogfoodError, match="isn't the one setup installed"):
        dogfood.do_rollback(system.config, runner(), environ_for(tmp_path))
    assert update(system, tmp_path, "b") == 1

    assert links(system.config) == ("a", "z")
    assert system.host_pid == pid
    assert not system.ran("systemctl", "--user", "restart", dogfood.HOST_SYSTEMD_UNIT)


@pytest.mark.parametrize(
    "where", ["per-user", "elsewhere", "during the build", "during the drain"]
)
def test_setup_refuses_a_host_unit_it_did_not_write_and_gives_the_manual_steps(
    system, tmp_path, where
) -> None:
    unit = SYSTEMD_WRAPPED
    foreign = system.unit
    if where == "elsewhere":
        # A stopped foreign unit systemd loads from /etc/systemd/user, with no per-user
        # file: writing one would shadow it.
        foreign = tmp_path / "etc" / "systemd" / "user" / dogfood.HOST_SYSTEMD_UNIT
        system.fragment = str(foreign)
    if where == "during the drain":
        # A re-run drains dogfood's own host; meanwhile the user installs their own with
        # `omnigent host enable --force`, which is idle, so the drain ends.
        install(system, tmp_path, "a")
        system.running_sessions.append({"id": "s1", "status": "running"})
        probes = {"n": 0}

        def replace_during_the_drain() -> None:
            probes["n"] += 1
            if probes["n"] == 2:  # the first drain probe, after the live-host check
                foreign.write_bytes(unit)
                system.running_sessions.clear()

        system.on_status = replace_during_the_drain
        system.events.clear()
        system.commands.clear()
    foreign.parent.mkdir(parents=True, exist_ok=True)
    if where == "during the build":
        # The user runs their own `omnigent host enable` while setup builds.
        system.on_build = lambda: foreign.write_bytes(unit)
    elif where != "during the drain":
        foreign.write_bytes(unit)

    with pytest.raises(dogfood.DogfoodError) as refused:
        install(system, tmp_path, "b")

    message = str(refused.value)
    assert "never replaces a host service it didn't write" in message
    assert "omnigent host disable" in message and f"Keep a copy of {foreign}" in message
    assert shlex.join(dogfood.service_command(unit)) in message
    assert foreign.read_bytes() == unit
    assert system.unit.exists() == (where != "elsewhere")
    assert system.events == [] and not system.ran("host", "enable")
    assert links(system.config) == (("a", None) if where == "during the drain" else (None, None))
    if where in {"per-user", "elsewhere"}:
        # Only read-only probes of what systemd has loaded ran.
        assert all(argv[:3] == ["systemctl", "--user", "show"] for argv in system.commands)


def test_setup_refuses_when_systemd_cant_say_which_host_unit_it_loaded(system, tmp_path) -> None:
    # A stopped foreign unit in /etc/systemd/user, hidden while the user bus is down.
    foreign = tmp_path / "etc" / "systemd" / "user" / dogfood.HOST_SYSTEMD_UNIT
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(SYSTEMD_WRAPPED)
    system.fragment = str(foreign)
    system.discovery_fails = True

    def manager_recovers() -> None:
        system.discovery_fails = False

    # The bus is back by the time `host enable` would write a per-user unit over it.
    system.on_enable = manager_recovers

    with pytest.raises(dogfood.DogfoodError, match="systemd didn't say"):
        install(system, tmp_path, "a")

    assert not system.ran("host", "enable") and system.events == []
    assert not system.unit.exists() and foreign.read_bytes() == SYSTEMD_WRAPPED


@pytest.mark.parametrize(
    "case", ["no unit", "stopped dogfood unit", "status unavailable", "another registry"]
)
def test_setup_refuses_a_running_host_it_did_not_start(system, tmp_path, case) -> None:
    dogfood_unit = case in {"stopped dogfood unit", "another registry"}
    extra: dict[str, str] = {}
    if dogfood_unit:
        install(system, tmp_path, "a")
    if case == "another registry":
        # dogfood's host runs in the default registry; one started by hand runs in the one
        # this setup names, where `host enable --force` would replace it.
        extra["OMNIGENT_DATA_DIR"] = str(tmp_path / "other-data")
        system.other_hosts[extra["OMNIGENT_DATA_DIR"]] = 4242
    else:
        # A host started by hand serves the server; dogfood's own unit, if any, is stopped.
        system.service_pid = None
        system.host_pid = 4242
    unit = system.unit.read_bytes() if dogfood_unit else None
    system.commands.clear()
    expected = "pid 4242"
    if case == "status unavailable":
        # Without an answer, setup can't tell whose host it is, so it refuses.
        system.status_failure = lambda call: "exit"
        expected = "couldn't check"

    with pytest.raises(dogfood.DogfoodError, match=expected):
        install(system, tmp_path, "b", **extra)

    assert not system.ran("host", "enable")
    assert not system.ran("restart") and not system.ran("stop")
    assert links(system.config) == (("a", None) if dogfood_unit else (None, None))
    assert (system.unit.read_bytes() if dogfood_unit else None) == unit
    assert 4242 in (system.host_pid, *system.other_hosts.values())


def test_the_installed_copy_reinstalls_itself_without_error(tmp_path, monkeypatch) -> None:
    config = make_config(tmp_path)
    installed = dogfood.install_self(config)
    spec = importlib.util.spec_from_file_location("installed_dogfood", installed)
    copy = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "installed_dogfood", copy)
    spec.loader.exec_module(copy)

    assert (
        copy.install_self(copy.load_config({"OMNIGENT_DOGFOOD_HOME": str(config.home)}))
        == installed
    )
    assert installed.read_bytes() == SCRIPT.read_bytes()


def test_only_the_unit_dogfood_recorded_is_its_own(system, tmp_path) -> None:
    config, environ = system.config, environ_for(tmp_path)
    system.unit.parent.mkdir(parents=True)
    python = config.current / ".venv" / "bin" / "python"
    system.unit.write_text(f'[Service]\nExecStart="{python}" "-P" "-m" "omnigent"\n')
    # Running from the dogfood home isn't enough without the record.
    assert not dogfood.existing_host(config, environ).ours
    system.unit.write_bytes(SYSTEMD_WRAPPED)
    host = dogfood.existing_host(config, environ)
    assert not host.ours
    assert host.command[:3] == ("/opt/tools/corp", "omni", "host-service-entry")

    dogfood.record_host_unit(config, environ)

    assert dogfood.existing_host(config, environ).ours
    # An unchanged file isn't enough either: systemd may run another command or file.
    override = str(system.unit.parent / f"{dogfood.HOST_SYSTEMD_UNIT}.d" / "override.conf")
    system.drop_ins = [override]
    host = dogfood.existing_host(config, environ)
    assert not host.ours and host.overrides == (override,)
    # A distro-wide drop-in for every user service (Fedora ships one) doesn't count.
    distro_wide = "/usr/lib/systemd/user/service.d/10-timeout-abort.conf"
    system.drop_ins = [distro_wide]
    assert dogfood.existing_host(config, environ).ours
    system.drop_ins = [distro_wide, override]
    assert dogfood.existing_host(config, environ).overrides == (override,)
    # systemd also applies the unit's truncated-prefix drop-ins and the user's own
    # `service.d/` for every user service; either can set ExecStart.
    for applies in ("omnigent-.service.d/override.conf", "service.d/override.conf"):
        system.drop_ins = [str(system.unit.parent / applies)]
        assert not dogfood.existing_host(config, environ).ours, applies
    system.drop_ins = []
    system.fragment = "/etc/systemd/user/omnigent-host.service"
    assert not dogfood.existing_host(config, environ).ours
    system.fragment = None
    system.unit.write_bytes(SYSTEMD_WRAPPED + b"# edited by the user\n")
    assert not dogfood.existing_host(config, environ).ours


@pytest.mark.parametrize(
    "drop_in_dir",
    [
        "{config}/omnigent-host.service.d",
        # systemd also reads user-level drop-ins from the data and runtime directories.
        "/home/u/.local/share/systemd/user/service.d",
        "/run/user/1000/systemd/user/service.d",
        "/run/user/1000/systemd/transient/omnigent-host.service.d",
    ],
)
def test_update_and_setup_refuse_a_dogfood_unit_a_drop_in_overrides(
    system, tmp_path, drop_in_dir
) -> None:
    install(system, tmp_path, "a")
    directory = drop_in_dir.format(config=system.unit.parent)
    override = f"{directory}/override.conf"
    system.drop_ins = [override]
    pid = system.host_pid
    system.events.clear()

    assert update(system, tmp_path, "b") == 1
    with pytest.raises(dogfood.DogfoodError) as refused:
        install(system, tmp_path, "b")

    assert override in str(refused.value)
    assert links(system.config) == ("a", None)
    assert system.host_pid == pid and system.events == []


def test_logs_are_private_and_hide_credentials_in_urls(tmp_path) -> None:
    config = make_config(tmp_path)
    log = dogfood.open_log(config, "update", {})
    runner = dogfood.Runner(log)
    runner.say("$ uv sync --index-url https://user:hunter2@mirror.example.com/simple")
    # A password may itself contain `@`: everything up to the host's last `@` goes.
    runner.say("$ uv sync --index-url https://user:hunt@er5@mirror.example.com/simple")
    # A child's diagnostics, streamed and captured, go through the same redaction.
    child = (
        "import sys; print('fetch https://user:hunter3@mirror.example.com/a'); "
        "print('warn https://user:hunter4@mirror.example.com/b', file=sys.stderr)"
    )
    runner.run([sys.executable, "-I", "-c", child])
    captured = runner.run([sys.executable, "-I", "-c", child], capture=True)
    assert "hunter3" in captured.stdout
    # A byte that isn't UTF-8, streamed or on captured stderr, is logged rather than raised.
    invalid = (
        "import sys; sys.stdout.buffer.write(b'odd \\xff out\\n'); "
        "sys.stderr.buffer.write(b'odd \\xff err\\n')"
    )
    runner.run([sys.executable, "-I", "-c", invalid])
    runner.run([sys.executable, "-I", "-c", invalid], capture=True)
    log.flush()

    (path,) = config.logs.glob("update-*.log")
    assert path.stat().st_mode & 0o777 == 0o600
    text = path.read_text()
    assert "hunter2" not in text and "https://***@mirror.example.com" in text
    assert "hunter3" not in text and "hunter4" not in text
    lines = text.splitlines()
    assert lines.count("warn https://***@mirror.example.com/b") == 2
    assert lines.count("fetch https://***@mirror.example.com/a") == 1
    assert lines.count("odd \ufffd out") == 1 and lines.count("odd \ufffd err") == 2
    assert "er5" not in text and "hunt" not in text

    # state.json can hold a redacted error message; it's private from creation on too.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dogfood.Path, "chmod", lambda path, mode: None)
        old_umask = os.umask(0o022)
        try:
            dogfood.write_state(config, last_update={"result": "failed: …"})
        finally:
            os.umask(old_umask)
    assert config.state_path.stat().st_mode & 0o777 == 0o600


def test_a_rollback_that_fails_too_is_reported_as_such(system, tmp_path) -> None:
    install(system, tmp_path, "a")
    system.broken.update({"a" * 12, "b" * 12})

    assert update(system, tmp_path, "b") == 1

    assert links(system.config) == ("a", None)
    assert dogfood.read_state(system.config)["last_update"]["result"] == "rollback failed"


@pytest.mark.parametrize("after_unit", [False, True], ids=["before the unit", "after the unit"])
def test_interrupting_a_setup_rerun_puts_both_links_back(system, tmp_path, after_unit) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    installed = system.unit.read_bytes()

    def interrupt_once() -> int:
        system.on_enable = system.after_unit_written = None
        raise KeyboardInterrupt

    if after_unit:
        system.after_unit_written = interrupt_once
    else:
        system.on_enable = interrupt_once

    with pytest.raises(KeyboardInterrupt):
        install(system, tmp_path, "b", OMNIGENT_DISABLE_KEYRING="1")

    assert links(system.config) == ("a", "z")
    assert system.host_release == "a" * 12
    assert dogfood.read_state(system.config)["setup"]["result"] == "interrupted; rolled back"
    assert system.unit.read_bytes() == installed
    assert update(system, tmp_path, "c") == 0


def test_an_unexpected_error_after_the_switch_rolls_back(system, tmp_path) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")

    def fail_for_the_new_release() -> None:
        if system.running_release() == "b" * 12:
            raise RuntimeError("unexpected failure starting a process")

    system.on_enable = fail_for_the_new_release
    assert install(system, tmp_path, "b") == 1

    assert links(system.config) == ("a", "z")
    assert system.host_release == "a" * 12


@pytest.mark.parametrize("probes", ["answer", "exit", "error"])
def test_setup_rerun_drains_for_a_bounded_time_then_replaces_the_host(
    system, tmp_path, probes
) -> None:
    install(system, tmp_path, "a")
    object.__setattr__(system.config, "drain_timeout", 30.0)
    start = system.now
    if probes == "answer":
        system.running_sessions.append({"id": "s1", "status": "running"})
    else:
        # No session listing during the drain: an unknown host isn't an idle one. The
        # first probe after the build, the live-host check, still answers.
        system.status_calls = 0
        system.status_failure = lambda call: (
            probes if call > 1 and system.now < start + 30.0 else None
        )

    assert install(system, tmp_path, "b") == 0

    enable = max(index for index, argv in enumerate(system.commands) if "enable" in argv)
    assert "--force" in system.commands[enable]
    # It waited out the whole drain timeout for the running turn, and no longer.
    assert 30.0 <= system.started_at[enable] - start < 40.0
    assert links(system.config) == ("b", "a")


def use_environ(monkeypatch: pytest.MonkeyPatch, system: FakeSystem, tmp_path: Path, **extra: str):
    """Point `main` at the fixture's home and fake services through the real environment."""
    monkeypatch.delenv("OMNIGENT_REQUIRE_WRAPPER", raising=False)
    for name, value in {
        **environ_for(tmp_path),
        "OMNIGENT_DOGFOOD_HOME": str(system.config.home),
        "OMNIGENT_DOGFOOD_SERVER": system.config.server,
        "OMNIGENT_DOGFOOD_HEALTH_TIMEOUT": "0.2",
        "OMNIGENT_DOGFOOD_LOG": str(tmp_path / "run.log"),
        **extra,
    }.items():
        monkeypatch.setenv(name, value)


def test_a_stop_signal_mid_switch_puts_both_links_back(system, tmp_path, monkeypatch) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    use_environ(monkeypatch, system, tmp_path)
    system.latest = "b" * 40
    system.on_enable = lambda: os.kill(os.getpid(), signal.SIGTERM)
    handler = signal.getsignal(signal.SIGTERM)

    with pytest.raises(SystemExit) as stopped:
        dogfood.main(["setup"])

    assert stopped.value.code == 128 + signal.SIGTERM
    assert links(system.config) == ("a", "z")
    # systemd repeats SIGTERM to the whole unit; the rollback it started still finishes.
    assert system.host_release == "a" * 12
    assert dogfood.read_state(system.config)["setup"]["result"] == "interrupted; rolled back"
    assert signal.getsignal(signal.SIGTERM) is handler


def test_prune_deletes_only_releases_dogfood_built(system, tmp_path) -> None:
    install(system, tmp_path, "a")
    assert update(system, tmp_path, "b") == 0
    releases = system.config.releases
    (releases / "photos").mkdir()
    (releases / "photos" / "keep.txt").write_text("mine")
    (releases / "0123456789ab").mkdir()
    for path in (releases / "photos", releases / "0123456789ab"):
        os.utime(path, (0, 0))

    assert update(system, tmp_path, "c") == 0

    assert sorted(path.name for path in releases.iterdir()) == [
        "0123456789ab",
        "b" * 12,
        "c" * 12,
        "photos",
    ]
    assert (releases / "photos" / "keep.txt").read_text() == "mine"


def test_a_shadow_checkout_on_pythonpath_never_stands_in_for_the_release(
    system, tmp_path, monkeypatch
) -> None:
    shadow = tmp_path / "checkout"
    (shadow / "omnigent").mkdir(parents=True)
    (shadow / "omnigent" / "__init__.py").write_text("raise SystemExit('imported the checkout')\n")
    monkeypatch.setenv("PYTHONPATH", str(shadow))
    caller = environ_for(tmp_path, PYTHONPATH=str(shadow), PYTHONHOME=str(shadow))

    assert dogfood.do_setup(system.config, runner(), caller) == 0

    for env in (
        dogfood.host_enable_environment(system.config, caller),
        dogfood.build_environment(caller),
        dogfood.detach_environment(system.config, caller),
    ):
        assert not {"PYTHONPATH", "PYTHONHOME"} & set(env)
    index = next(i for i, argv in enumerate(system.commands) if "import omnigent.cli" in str(argv))
    smoke, env = system.commands[index], system.envs[index]
    assert env is not None and "PYTHONPATH" not in env
    # Run the real smoke import with this interpreter: it must not import the shadow checkout.
    probe = [sys.executable, *smoke[1:-1], "import omnigent; print(omnigent.__file__)"]
    # subprocess.run is the fake here, so start the probe with Popen.
    with dogfood.subprocess.Popen(
        probe, env=env, cwd=tmp_path, text=True, stdout=-1, stderr=-1
    ) as process:
        origin, errors = process.communicate()
    assert process.returncode == 0, errors
    assert not origin.startswith(str(shadow))


@pytest.mark.parametrize("case", ["macOS", "no systemd-run"])
def test_every_host_command_refuses_where_dogfood_cannot_run(
    system, tmp_path, monkeypatch, capsys, case
) -> None:
    use_environ(monkeypatch, system, tmp_path)
    if case == "macOS":
        monkeypatch.setattr(dogfood.platform, "system", lambda: "Darwin")
        alternative = "omnigent host enable"
    else:
        monkeypatch.setattr(
            dogfood.shutil, "which", lambda name: None if name == "systemd-run" else name
        )
        alternative = "systemd-run"

    for command in (["setup"], ["update"], ["rollback"], ["update", "--foreground"], ["status"]):
        assert dogfood.main(command) == 1
        message = capsys.readouterr().err
        assert "Linux with systemd user services" in message and alternative in message

    assert system.commands == []
    assert not system.config.home.exists()


def test_a_server_other_than_the_saved_one_is_refused(system, tmp_path, monkeypatch, capsys):
    dogfood.write_env_file(
        system.config.home / "config.env", {"OMNIGENT_DOGFOOD_SERVER": system.config.server}
    )
    use_environ(monkeypatch, system, tmp_path, OMNIGENT_DOGFOOD_SERVER="https://other.example.com")

    for command in (["setup"], ["update"], ["rollback"]):
        assert dogfood.main(command) == 1
        message = capsys.readouterr().err
        assert f"set up for {system.config.server}" in message and "Removing it" in message

    assert system.commands == []
    saved = dogfood.read_env_file(system.config.home / "config.env")
    assert saved["OMNIGENT_DOGFOOD_SERVER"] == system.config.server


def test_a_stop_signal_during_the_drain_ends_the_update_at_once(system, tmp_path, monkeypatch):
    install(system, tmp_path, "a")
    use_environ(monkeypatch, system, tmp_path)
    system.latest = "b" * 40
    system.running_sessions.append({"id": "s1", "status": "running"})
    pid = system.host_pid
    system.commands.clear()
    system.on_status = lambda: os.kill(os.getpid(), signal.SIGTERM)

    with pytest.raises(SystemExit):
        dogfood.main(["update", "--foreground"])

    assert links(system.config) == ("a", None)
    assert system.host_pid == pid and not system.ran("restart")
    result = dogfood.read_state(system.config)["last_update"]["result"]
    assert result == "interrupted; links unchanged"


def test_a_stop_signal_during_an_automatic_rollback_lets_it_finish(system, tmp_path, monkeypatch):
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    use_environ(monkeypatch, system, tmp_path)
    system.latest = "b" * 40
    system.restart_fails.add("b" * 12)
    seen: list[str] = []

    def stop_once_the_rollback_runs() -> None:
        # The new release failed to start, so this probe belongs to the rollback.
        if system.events[-1:] == [("start", "b" * 12)]:
            system.on_status = None
            seen.append(dogfood.read_state(system.config)["last_update"]["result"])
            os.kill(os.getpid(), signal.SIGTERM)

    system.on_status = stop_once_the_rollback_runs

    assert dogfood.main(["update", "--foreground"]) == 1

    assert seen == ["rolling back"]
    assert links(system.config) == ("a", "z")
    assert system.host_release == "a" * 12
    assert dogfood.read_state(system.config)["last_update"]["result"] == "rolled back"


def test_a_ctrl_c_during_the_rollback_probe_leaves_the_links_under_a_running_host(
    system, tmp_path
) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    system.broken.add("b" * 12)

    def interrupt_the_rollback_probe() -> None:
        # The rollback probes with the old release's interpreter, before it stops anything.
        if system.events[-1:] == [("start", "b" * 12)] and "a" * 12 in system.commands[-1][0]:
            system.on_status = None
            raise KeyboardInterrupt

    system.on_status = interrupt_the_rollback_probe

    with pytest.raises(KeyboardInterrupt):
        update(system, tmp_path, "b")

    # The failed host still runs from `current`'s files, so the links stay on it.
    assert (system.host_release, links(system.config)) == ("b" * 12, ("b", "a"))
    assert system.host_pid is not None
    result = dogfood.read_state(system.config)["last_update"]["result"]
    assert result == "interrupted; rollback interrupted; the failed release may still run"


@pytest.mark.parametrize("bus_hangs", [False, True], ids=["slow stop", "stop and MainPID hang"])
def test_the_stop_timeout_covers_the_rollback_a_stop_signal_starts(
    system, tmp_path, monkeypatch, bus_hangs
) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    use_environ(monkeypatch, system, tmp_path, OMNIGENT_DOGFOOD_HEALTH_TIMEOUT="10")
    # systemd SIGKILLs the updater this long after the stop's SIGTERM.
    budget = dogfood.rollback_stop_timeout(dogfood.load_config(os.environ))
    system.latest = "b" * 40
    signalled_at: list[float] = []
    stopped: list[float] = []

    def duration(argv: list[str]) -> float:
        if "stop" in argv and dogfood.HOST_SYSTEMD_UNIT in argv:
            stopped.append(system.now)
            # The host's own stop (systemd's default TimeoutStopSec), or a user bus that
            # doesn't answer the stop or the MainPID query that follows it.
            return 600.0 if bus_hangs else 90.0
        if "--property=MainPID" in argv:
            return 600.0 if bus_hangs else 0.0
        # The failed host's status hangs until the rollback stops it.
        return 600.0 if "status" in argv and not stopped else 0.0

    def stop_mid_switch() -> None:
        system.on_start = None
        system.duration = duration
        signalled_at.append(system.now)
        os.kill(os.getpid(), signal.SIGTERM)

    system.on_start = stop_mid_switch

    with pytest.raises(SystemExit):
        dogfood.main(["update", "--foreground"])

    # A MainPID query that times out says nothing, so the links stay where they were.
    assert links(system.config) == (("b", "a") if bus_hangs else ("a", "z"))
    result = "rollback failed" if bus_hangs else "rolled back"
    assert dogfood.read_state(system.config)["last_update"]["result"] == f"interrupted; {result}"
    if not bus_hangs:
        assert system.host_release == "a" * 12
    # The rollback's start and health check finished before systemd would have killed it.
    assert system.now - signalled_at[0] <= budget


def test_the_detached_updater_keeps_only_the_allowlist_from_the_user_manager(
    system, tmp_path, monkeypatch
) -> None:
    install(system, tmp_path, "a")
    # The transient unit inherits the user manager's variables; --setenv only adds names.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    use_environ(
        monkeypatch,
        system,
        tmp_path,
        OMNIGENT_DOGFOOD_DETACHED="1",
        MANAGER_SECRET="tok-manager",
        PYTHONPATH=str(tmp_path / "shadow"),
    )
    system.commands.clear()
    system.effective_envs.clear()

    assert dogfood.main(["update", "--foreground"]) == 0

    assert system.effective_envs
    leaked = [{"MANAGER_SECRET", "PYTHONPATH"} & set(env) for env in system.effective_envs]
    assert not any(leaked), leaked
    assert "MANAGER_SECRET" not in os.environ


@pytest.mark.parametrize("command", [["setup"], ["update", "--foreground"]])
def test_setup_and_update_refuse_a_remote_url_with_credentials(
    system, tmp_path, monkeypatch, capsys, command
) -> None:
    remote = "https://builder:tok-remote-secret@git.example.com/omnigent.git"
    use_environ(monkeypatch, system, tmp_path, OMNIGENT_DOGFOOD_REMOTE=remote)

    # An update clones too when there's no repo/ yet, e.g. after it was deleted.
    assert dogfood.main(command) == 1

    message = capsys.readouterr().err
    if command[0] == "update":
        message = str(dogfood.read_state(system.config)["last_update"]["result"])
    assert "credential helper" in message and "tok-remote-secret" not in message
    assert not system.ran("git", "clone")
    assert not (system.config.home / "repo").exists()


@pytest.mark.parametrize("after_unit", [False, True], ids=["before the unit", "after the unit"])
@pytest.mark.parametrize(
    ("target", "old_healthy", "result"),
    [("b", True, "rolled back"), ("b", False, "rollback failed"), ("a", True, "failed")],
)
def test_a_setup_rerun_whose_host_enable_fails_leaves_the_old_host_running(
    system, tmp_path, capsys, target, old_healthy, result, after_unit
) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    installed = system.unit.read_bytes()
    # Not release-specific, e.g. an expired sign-in: the old release's enable fails too.
    # With target "a", setup re-runs on the commit that is already current.
    if after_unit:
        # `host enable` fails once it has written a unit for this run's environment.
        system.after_unit_written = lambda: 1
    else:
        system.returncodes["enable"] = 1
    if not old_healthy:
        system.broken.add("a" * 12)
    system.events.clear()
    capsys.readouterr()

    assert install(system, tmp_path, target, OMNIGENT_DISABLE_KEYRING="1") == 1

    assert links(system.config) == ("a", "z")
    assert system.host_pid is not None and system.host_release == "a" * 12
    # The rollback starts the installed unit instead of running `host enable` again.
    assert system.events[-1] == ("start", "a" * 12)
    # status tells a working rollback from a failed one, and setup names what runs.
    assert dogfood.read_state(system.config)["setup"]["result"] == result
    printed = capsys.readouterr().out
    assert f"on {'a' * 12}" in printed and "b" * 12 not in printed
    # dogfood's own unit is back, loaded, so it's still dogfood's and an update can use it.
    assert system.unit.read_bytes() == installed
    assert system.ran("systemctl", "daemon-reload") == after_unit
    system.broken.clear()
    system.after_unit_written = None
    assert update(system, tmp_path, "c") == 0


def test_a_link_flip_that_fails_after_the_stop_still_starts_the_old_host(
    system, tmp_path, monkeypatch
) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    real_replace = dogfood.os.replace

    def no_space_for_current(source, target) -> None:
        if Path(target) == system.config.current:
            raise OSError(28, "No space left on device")
        real_replace(source, target)

    monkeypatch.setattr(dogfood.os, "replace", no_space_for_current)

    assert update(system, tmp_path, "b") == 1

    assert links(system.config) == ("a", "z")
    assert system.host_pid is not None and system.host_release == "a" * 12
    assert dogfood.read_state(system.config)["last_update"]["result"] == "rolled back"


@pytest.mark.parametrize(
    ("remote", "refused"),
    [
        ("ssh://git@git.example.com/omnigent.git", False),
        ("git@git.example.com:omnigent.git", False),
        ("https://git.example.com/omnigent.git", False),
        ("https://tok-only@git.example.com/omnigent.git", True),
        ("ssh://builder:tok-pass@git.example.com/omnigent.git", True),
    ],
)
def test_only_remotes_that_carry_a_secret_count_as_credentials(remote, refused) -> None:
    assert dogfood.remote_has_credentials(remote) is refused


class FullDiskLog:
    """A log that stops accepting writes once the disk fills up."""

    def __init__(self, full: Callable[[], bool]) -> None:
        self.full = full

    def write(self, text: str) -> int:
        if self.full():
            raise OSError(28, "No space left on device")
        return len(text)

    def flush(self) -> None:
        if self.full():
            raise OSError(28, "No space left on device")


def test_a_full_disk_during_the_switch_still_leaves_a_host_running(
    system, tmp_path, monkeypatch
) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    system.events.clear()
    # The disk fills up once the old host has stopped: the `current` rename, the log and
    # state.json all live in the dogfood home.
    disk_full = lambda: bool(system.events)  # noqa: E731
    real_replace = dogfood.os.replace

    def replace(source, target) -> None:
        if disk_full():
            raise OSError(28, "No space left on device")
        real_replace(source, target)

    monkeypatch.setattr(dogfood.os, "replace", replace)
    system.latest = "b" * 40
    environ = dogfood.detach_environment(system.config, environ_for(tmp_path))

    with contextlib.suppress(OSError):
        dogfood.do_update(
            system.config, dogfood.Runner(FullDiskLog(disk_full)), environ, force=False
        )

    assert links(system.config) == ("a", "z")
    assert system.host_pid is not None and system.host_release == "a" * 12


def test_status_probes_end_at_the_drain_and_health_deadlines(tmp_path) -> None:
    # A real process: `host status` that takes far longer than either deadline.
    config = make_config(
        tmp_path, OMNIGENT_DOGFOOD_DRAIN_TIMEOUT="1", OMNIGENT_DOGFOOD_HEALTH_TIMEOUT="1"
    )
    python = dogfood.release_python(config.releases / ("a" * 12))
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\nexec sleep 8\n")
    python.chmod(0o755)
    config.current.symlink_to(config.releases / ("a" * 12))
    environ = {"PATH": os.environ["PATH"]}

    started = dogfood.time.monotonic()
    timed_out = dogfood.drain(config, runner(), environ)
    drained = dogfood.time.monotonic() - started
    started = dogfood.time.monotonic()
    healthy = dogfood.wait_for_health(config, runner(), environ, old_pid=None)
    waited = dogfood.time.monotonic() - started

    # The drain gives up as timed out, and an unanswered health check means roll back.
    assert timed_out is True and healthy is False
    assert drained < 4 and waited < 4, (drained, waited)


def test_a_rollback_that_cannot_put_the_links_back_is_reported_as_failed(
    system, tmp_path, monkeypatch
) -> None:
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    real_replace = dogfood.os.replace
    renames = {"allowed": 1}
    link_names = {system.config.current, system.config.previous}

    def replace(source, target) -> None:
        # `current` moves to the new release, then every later link rename fails.
        if Path(target) in link_names:
            if renames["allowed"] == 0:
                raise OSError(28, "No space left on device")
            renames["allowed"] -= 1
        real_replace(source, target)

    monkeypatch.setattr(dogfood.os, "replace", replace)

    assert update(system, tmp_path, "b") == 1

    # The host starts on what `current` names: the new release, so it isn't rolled back.
    assert links(system.config) == ("b", "z")
    assert system.host_release == "b" * 12
    assert dogfood.read_state(system.config)["last_update"]["result"] == "rollback failed"


def test_update_checks_the_host_unit_again_right_before_the_switch(system, tmp_path) -> None:
    install(system, tmp_path, "a")
    # The user replaces the unit with their own while the update builds.
    system.on_build = lambda: system.unit.write_bytes(SYSTEMD_WRAPPED)
    pid = system.host_pid
    system.events.clear()

    assert update(system, tmp_path, "b") == 1

    assert system.unit.read_bytes() == SYSTEMD_WRAPPED
    assert system.events == [] and system.host_pid == pid
    assert links(system.config) == ("a", None)


def test_a_stop_signal_doesnt_cut_short_the_same_commit_restart(system, tmp_path, monkeypatch):
    install(system, tmp_path, "z")
    install(system, tmp_path, "a")
    use_environ(monkeypatch, system, tmp_path)
    system.latest = "a" * 40
    # Setup re-runs on the current commit, its `host enable` fails, and systemd sends
    # SIGTERM while the installed unit is being started again.
    system.returncodes["enable"] = 1

    def stop_once() -> None:
        system.on_start = None
        os.kill(os.getpid(), signal.SIGTERM)

    system.on_start = stop_once

    assert dogfood.main(["setup"]) == 1

    assert links(system.config) == ("a", "z")
    assert system.host_pid is not None and system.host_release == "a" * 12


def test_setup_refuses_a_foreign_unit_it_cannot_read(system, tmp_path) -> None:
    foreign = tmp_path / "etc" / "systemd" / "user" / dogfood.HOST_SYSTEMD_UNIT
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(SYSTEMD_WRAPPED)
    foreign.chmod(0)
    system.fragment = str(foreign)
    try:
        with pytest.raises(dogfood.DogfoodError, match="never replaces a host service"):
            install(system, tmp_path, "b")
    finally:
        foreign.chmod(0o644)

    assert foreign.read_bytes() == SYSTEMD_WRAPPED and not system.unit.exists()

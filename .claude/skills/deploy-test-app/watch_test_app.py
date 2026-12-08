"""Keep a host for the test app running on the integration branch's latest commit.

``watch`` runs in its own tmux session. It runs ``omni host --server <app URL>/``
from a dedicated, detached worktree (the same way the owner's other hosts run,
with the regular ``~/.omnigent`` state), polls the integration branch, and on
a new commit redeploys the app from it, verifies, then moves the worktree and
restarts the host. A crashed host is restarted.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import deploy_test_app as deploy

INTEGRATION_BRANCH = "daniellok/kanban-team-ux"
DEFAULT_WORKTREE = Path.home() / "omnigent-worktrees" / "kanban-team-ux-host"
# The watcher's own interpreter, not whatever `python3` resolves to on PATH,
# which may be another host's virtualenv.
WATCHER_PYTHON = DEFAULT_WORKTREE / ".venv" / "bin" / "python"
TMUX_SESSION = "omni-test-app"
# The owner's own sessions; never created, attached, signalled or killed here.
PROTECTED_TMUX_SESSIONS = frozenset({"omni", "omni-app", "omni-app-2"})
WATCH_DIR = deploy.APP_CACHE / "watch"
LOG_FILE = WATCH_DIR / "watch.log"
STATE_FILE = WATCH_DIR / "state.json"
PID_FILE = WATCH_DIR / "watch.pid"
SCRIPT_COPY = WATCH_DIR / "bin"
SKILL_PATH = Path(".claude") / "skills" / "deploy-test-app"
COPY_IGNORE = shutil.ignore_patterns("__pycache__", "test_*.py")
POLL_SECONDS = 60
FETCH_TIMEOUT_SECONDS = 120
# Failures a poll can hit (git, uv, the deploy script, files, parsing); logged, then retried.
POLL_ERRORS = (OSError, subprocess.SubprocessError, RuntimeError, ValueError, KeyError)
RETRY_FAILED_SYNC_SECONDS = 900
REGULAR_STATE_DIR = Path.home() / ".omnigent"
# Session- and host-scoped variables a launching agent session may carry. watch-start
# also runs the watcher with the tmux server's environment, not the caller's.
DROPPED_ENV_PREFIXES = ("OMNIGENT_", "CLAUDE", "BUNDLE_VAR_")
KEPT_OMNIGENT_VARS = frozenset(
    {"OMNIGENT_WRAPPER_BYPASS", "OMNIGENT_REQUIRE_WRAPPER", "OMNIGENT_WRAPPER_COMMAND"}
)
DROPPED_ENV_VARS = frozenset(
    {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "DATABRICKS_CONFIG_PROFILE"}
)


def log(message: str) -> None:
    stamp = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    line = f"{stamp} {message}"
    print(line, flush=True)
    WATCH_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a") as handle:
        handle.write(line + "\n")


def clean_path(path: str) -> str:
    """Drop session shims and other virtualenvs from PATH."""
    kept: list[str] = []
    for entry in path.split(os.pathsep):
        if not entry or entry.startswith("/tmp/") or entry.rstrip("/").endswith("/.venv/bin"):
            continue
        if entry not in kept:
            kept.append(entry)
    return os.pathsep.join(kept)


def host_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """The launching environment minus anything scoped to another session or host."""
    source = dict(os.environ if base is None else base)
    env = {
        key: value
        for key, value in source.items()
        if key not in DROPPED_ENV_VARS
        and (key in KEPT_OMNIGENT_VARS or not key.startswith(DROPPED_ENV_PREFIXES))
    }
    env["PATH"] = clean_path(source.get("PATH", ""))
    env["OMNIGENT_WRAPPER_BYPASS"] = "1"
    env["OMNIGENT_SKIP_WEB_UI"] = "true"
    return env


def check_tmux_session(name: str) -> str:
    if name in PROTECTED_TMUX_SESSIONS or name != TMUX_SESSION:
        raise deploy.GuardError(f"tmux session must be {TMUX_SESSION!r}, got {name!r}")
    return name


def git(
    worktree: Path, *args: str, check: bool = True, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(worktree), *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=timeout,
    )


def check_watch_worktree(worktree: Path) -> Path:
    """Refuse anything but a dedicated, detached worktree of this repo."""
    worktree = worktree.expanduser().resolve()
    if worktree != DEFAULT_WORKTREE.resolve():
        raise deploy.GuardError(f"the host worktree must be {DEFAULT_WORKTREE}, got {worktree}")
    if git(worktree, "symbolic-ref", "-q", "HEAD", check=False).returncode == 0:
        raise deploy.GuardError(f"{worktree} must have a detached HEAD, not a branch")
    return worktree


def fingerprint_regular_state(server: str) -> dict[str, object]:
    """The owner's default server and other servers' auth entries, to detect changes."""
    import yaml

    config = yaml.safe_load((REGULAR_STATE_DIR / "config.yaml").read_text()) or {}
    tokens_path = REGULAR_STATE_DIR / "auth_tokens.json"
    tokens = json.loads(tokens_path.read_text()) if tokens_path.exists() else {}
    others = {
        key: hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
        for key, value in tokens.items()
        if server.rstrip("/") not in key
    }
    return {"default_server": config.get("server"), "other_auth_entries": others}


def report_regular_state_changes(before: dict[str, object], server: str) -> None:
    after = fingerprint_regular_state(server)
    if after["default_server"] != before["default_server"]:
        log(
            "ALERT: the default server changed from "
            f"{before['default_server']!r} to {after['default_server']!r}; restore it"
        )
    if after["other_auth_entries"] != before["other_auth_entries"]:
        log("ALERT: another server's auth entry in ~/.omnigent/auth_tokens.json changed")


class Host:
    """The ``omni host`` child, in its own process group."""

    def __init__(self, worktree: Path, server: str) -> None:
        self.worktree = worktree
        self.server = server
        self.process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        before = fingerprint_regular_state(self.server)
        command = ["uv", "run", "--no-sync", "omni", "host", "--server", f"{self.server}/"]
        self.process = subprocess.Popen(
            command, cwd=self.worktree, env=host_env(), start_new_session=True
        )
        log(f"host started (pid {self.process.pid}) at {head(self.worktree)[:12]}")
        time.sleep(20)
        report_regular_state_changes(before, self.server)

    def exited(self) -> int | None:
        return None if self.process is None else self.process.poll()

    def stop(self) -> None:
        if self.process is None or self.process.poll() is not None:
            return
        for sig, wait in ((signal.SIGINT, 30), (signal.SIGTERM, 20), (signal.SIGKILL, 5)):
            try:
                os.killpg(self.process.pid, sig)
            except ProcessLookupError:
                break
            try:
                self.process.wait(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
        log(f"host stopped (exit {self.process.poll()})")


def head(worktree: Path) -> str:
    return git(worktree, "rev-parse", "HEAD").stdout.strip()


def fetch_tip(worktree: Path) -> str | None:
    """The branch tip, or None after a failed, rate-limited or hung fetch."""
    try:
        fetched = git(
            worktree,
            "fetch",
            "--quiet",
            "origin",
            INTEGRATION_BRANCH,
            check=False,
            timeout=FETCH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        log(f"fetch timed out after {FETCH_TIMEOUT_SECONDS}s; retrying on the next poll")
        return None
    if fetched.returncode != 0:
        log(f"fetch failed, retrying on the next poll: {fetched.stderr.strip()[:200]}")
        return None
    resolved = git(worktree, "rev-parse", f"origin/{INTEGRATION_BRANCH}", check=False)
    if resolved.returncode != 0:
        log(f"could not resolve origin/{INTEGRATION_BRANCH}; retrying on the next poll")
        return None
    return resolved.stdout.strip()


def move_worktree(worktree: Path, sha: str) -> None:
    """Check out *sha*; only uv's own lockfile rewrite may be discarded."""
    git(worktree, "checkout", "--quiet", "--", "uv.lock")
    dirty = git(worktree, "status", "--porcelain", "--untracked-files=no").stdout.strip()
    if dirty:
        raise RuntimeError(f"host worktree has local changes:\n{dirty}")
    git(worktree, "checkout", "--quiet", "--detach", sha)


def sync_environment(worktree: Path) -> None:
    subprocess.run(
        ["uv", "sync", "--extra", "all"],
        cwd=worktree,
        env=host_env(),
        check=True,
        stdout=subprocess.DEVNULL,
    )
    # uv rewrites the lock's registry to the local mirror; keep the tree clean.
    git(worktree, "checkout", "--quiet", "--", "uv.lock")


def load_state() -> dict:
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n")


def deploy_commit(worktree: Path, sha: str) -> tuple[bool, Path]:
    logs = WATCH_DIR / "sync-logs"
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    deploy_log = logs / f"{stamp}-{sha[:12]}.log"
    script = Path(__file__).resolve().parent / "deploy_test_app.py"
    with deploy_log.open("w") as handle:
        result = subprocess.run(
            [sys.executable, str(script), "deploy", "--ref", sha, "--repo", str(worktree)],
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    return result.returncode == 0, deploy_log


def sync(host: Host, worktree: Path, sha: str, state: dict) -> bool:
    log(f"sync start {sha}: deploying the app")
    ok, deploy_log = deploy_commit(worktree, sha)
    if not ok:
        state.setdefault("failed", {})[sha] = time.time()
        save_state(state)
        log(
            f"sync FAILED {sha}: deploy or verify failed, host left on {head(worktree)[:12]}; "
            f"see {deploy_log}; retrying in {RETRY_FAILED_SYNC_SECONDS // 60} min"
        )
        return False
    log(f"app deployed and verified at {sha[:12]} ({deploy_log.name}); restarting the host")
    host.stop()
    try:
        move_worktree(worktree, sha)
        sync_environment(worktree)
    except (RuntimeError, subprocess.CalledProcessError) as error:
        log(f"sync FAILED {sha}: could not move the host worktree: {error}")
        state.setdefault("failed", {})[sha] = time.time()
        save_state(state)
        host.start()
        return False
    host.start()
    state["synced"] = sha
    state["synced_at"] = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    state.pop("failed", None)
    save_state(state)
    log(f"sync done {sha}: app and host both on {sha[:12]}")
    return True


def copy_scripts(source: Path) -> None:
    shutil.rmtree(SCRIPT_COPY, ignore_errors=True)
    shutil.copytree(source, SCRIPT_COPY, ignore=COPY_IGNORE)


def script_digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(directory.glob("*")):
        if path.is_file() and not path.name.startswith("test_"):
            digest.update(path.name.encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def new_watcher_scripts(worktree: Path) -> Path | None:
    """The worktree's skill dir, when its scripts differ from the running copy and load."""
    source = worktree / SKILL_PATH
    if not source.is_dir() or script_digest(source) == script_digest(SCRIPT_COPY):
        return None
    smoke = subprocess.run(
        [str(WATCHER_PYTHON), str(source / "deploy_test_app.py"), "watch", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    if smoke.returncode != 0:
        log(f"new watcher scripts don't load, keeping the running copy: {smoke.stderr[-300:]}")
        return None
    return source


def command_watch(args: argparse.Namespace) -> int:
    worktree = check_watch_worktree(Path(args.worktree))
    if WATCHER_PYTHON.exists() and Path(sys.executable).absolute() != WATCHER_PYTHON:
        log(f"moving the watcher from {sys.executable} to {WATCHER_PYTHON}")
        os.execv(str(WATCHER_PYTHON), [str(WATCHER_PYTHON), *sys.argv])
    app = deploy.get_app()
    deploy.check_app_identity(app)
    server = app["url"].rstrip("/")
    WATCH_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(f"{os.getpid()}\n")
    state = load_state()
    state.setdefault("synced", head(worktree))
    save_state(state)
    host = Host(worktree, server)
    stopping = False

    def request_stop(signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True
        log(f"received {signal.Signals(signum).name}; stopping")

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, request_stop)

    log(
        f"watcher up (pid {os.getpid()}): {worktree} -> {server}, "
        f"branch origin/{INTEGRATION_BRANCH}, every {args.interval}s"
    )
    host.start()
    restart_delay = 5
    next_poll = 0.0
    try:
        while not stopping:
            code = host.exited()
            if code is not None:
                log(f"host exited ({code}); restarting in {restart_delay}s")
                time.sleep(restart_delay)
                restart_delay = min(restart_delay * 2, 300)
                if not stopping:
                    host.start()
                continue
            if time.monotonic() >= next_poll:
                next_poll = time.monotonic() + args.interval
                try:
                    poll_and_sync(host, worktree, state, args.interval)
                except POLL_ERRORS as error:  # one bad poll must not stop the host
                    log(f"poll error, retrying on the next poll: {error!r}")
                restart_delay = 5 if host.exited() is None else restart_delay
            time.sleep(2)
    finally:
        host.stop()
        PID_FILE.unlink(missing_ok=True)
        log("watcher stopped")
    return 0


def poll_and_sync(host: Host, worktree: Path, state: dict, interval: int) -> None:
    """One poll: sync a new tip, then restart the watcher if its own scripts changed."""
    tip = fetch_tip(worktree)
    if not tip or tip == state["synced"]:
        return
    failed_at = (state.get("failed") or {}).get(tip)
    if failed_at is not None and time.time() - failed_at <= RETRY_FAILED_SYNC_SECONDS:
        return
    if not sync(host, worktree, tip, state):
        return
    source = new_watcher_scripts(worktree)
    if source is None:
        return
    log(f"watcher scripts changed at {tip[:12]}; restarting the watcher")
    host.stop()
    copy_scripts(source)
    script = str(SCRIPT_COPY / "deploy_test_app.py")
    os.execv(
        str(WATCHER_PYTHON),
        [
            str(WATCHER_PYTHON),
            script,
            "watch",
            "--worktree",
            str(worktree),
            "--interval",
            str(interval),
        ],
    )


def tmux(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["tmux", *args], capture_output=True, text=True, check=check)


def session_exists(name: str) -> bool:
    return tmux("has-session", "-t", f"={name}", check=False).returncode == 0


def command_watch_start(args: argparse.Namespace) -> int:
    name = check_tmux_session(TMUX_SESSION)
    worktree = check_watch_worktree(Path(args.worktree))
    if session_exists(name):
        raise SystemExit(f"tmux session {name!r} already exists; run watch-stop first")
    if not WATCHER_PYTHON.exists():
        raise SystemExit(f"{WATCHER_PYTHON} is missing; build the host worktree's .venv first")
    # Run from a copy, so moving the host worktree never changes the watcher's code.
    copy_scripts(Path(__file__).resolve().parent)
    command = (
        f"{WATCHER_PYTHON} {SCRIPT_COPY / 'deploy_test_app.py'} watch "
        f"--worktree {worktree} --interval {args.interval}"
    )
    tmux("new-session", "-d", "-s", name, "-c", str(worktree), command)
    tmux("set-option", "-w", "-t", f"={name}:", "remain-on-exit", "on")
    deploy._log(f"started tmux session {name!r}; log: {LOG_FILE}")
    return 0


def command_watch_stop(_args: argparse.Namespace) -> int:
    name = check_tmux_session(TMUX_SESSION)
    pid = int(PID_FILE.read_text().split()[0]) if PID_FILE.exists() else None
    if pid is not None:
        cmdline = (
            Path(f"/proc/{pid}/cmdline").read_bytes() if Path(f"/proc/{pid}").exists() else b""
        )
        if b"deploy_test_app.py" in cmdline and b"watch" in cmdline:
            os.kill(pid, signal.SIGTERM)
            for _ in range(60):
                if not Path(f"/proc/{pid}").exists():
                    break
                time.sleep(1)
    if session_exists(name):
        tmux("kill-session", "-t", f"={name}")
    deploy._log(f"watcher and tmux session {name!r} stopped")
    return 0


def command_watch_status(_args: argparse.Namespace) -> int:
    import yaml

    state = load_state()
    app = deploy.get_app()
    deploy.check_app_identity(app)
    server = app["url"].rstrip("/")
    config = yaml.safe_load((REGULAR_STATE_DIR / "config.yaml").read_text()) or {}
    # Config stores "host_<hex>"; the API lists the bare hex id.
    host_id = str((config.get("host") or {}).get("host_id") or "").removeprefix("host_")
    status, _, body = deploy.http_get(f"{server}/v1/hosts", deploy.bearer_token())
    hosts = json.loads(body).get("hosts", []) if status == 200 else []
    listed = next((h for h in hosts if h.get("host_id") == host_id), {})
    record_path = deploy.APP_CACHE / "last-deploy.json"
    deployed = json.loads(record_path.read_text()) if record_path.exists() else {}
    report = {
        "tmux_session": TMUX_SESSION if session_exists(TMUX_SESSION) else None,
        "synced": state.get("synced"),
        "synced_at": state.get("synced_at"),
        "host_worktree_head": head(DEFAULT_WORKTREE) if DEFAULT_WORKTREE.exists() else None,
        "app_deployed_commit": deployed.get("commit"),
        "host": {"name": listed.get("name"), "status": listed.get("status", "not listed")},
        "log": str(LOG_FILE),
    }
    print(json.dumps(report, indent=2))
    return 0 if listed.get("status") == "online" else 1


def add_watch_commands(commands) -> None:
    for command, handler, summary in (
        ("watch", command_watch, "run the host + redeploy loop (inside tmux)"),
        ("watch-start", command_watch_start, f"start the watcher in tmux session {TMUX_SESSION}"),
        ("watch-stop", command_watch_stop, "stop the watcher, its host and its tmux session"),
        ("watch-status", command_watch_status, "show the synced commit and host status"),
    ):
        parser = commands.add_parser(command, help=summary)
        if command in ("watch", "watch-start"):
            parser.add_argument("--worktree", default=str(DEFAULT_WORKTREE))
            parser.add_argument("--interval", type=int, default=POLL_SECONDS)
        parser.set_defaults(handler=handler)

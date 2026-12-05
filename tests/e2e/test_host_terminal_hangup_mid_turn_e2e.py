"""A foreground host's terminal hangup must let an in-flight turn finish.

``omnigent host`` runs in the foreground of a real terminal (a pty), a session
on that host has a turn waiting on the model, and the terminal closes. The
kernel delivers SIGHUP to the host, which dies by it. The reply should still
reach the session before the runner exits. SIGTERM and Ctrl-C controls stop
the held turn for both direct and zygote runners, without request replay.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import httpx
import pexpect
import pytest
import yaml

from omnigent.inner import _proc
from omnigent.process_logging import PROCESS_LOG_FILE_ENV_VAR
from tests._helpers.compat import apply_runner_env, compat_runner_cwd, runner_executable
from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server, isolated_process_env
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    configure_mock_llm,
    get_mock_requests,
    poll_session_until_terminal,
    release_mock_gate,
    send_user_message_to_session,
)
from tests.e2e.helpers import final_assistant_text

_HOST_ONLINE_TIMEOUT_S = 120.0
_RUNNER_ONLINE_TIMEOUT_S = 90.0
_GATE_TIMEOUT_S = 60.0
_TURN_TIMEOUT_S = 120.0
_REPLY = "HANGUP_SURVIVOR_REPLY"
_AGENT_YAML = """\
spec_version: 1
name: hangup-turn-agent
prompt: You are a terse test assistant. Reply exactly as asked.
executor:
  model: {model}
  config:
    harness: openai-agents
"""


class _ForegroundHostTerminal:
    """``omnigent host`` as the session leader of a pty, drained like a terminal."""

    def __init__(self, root: Path, base_url: str, mock_url: str, *, use_zygote: bool) -> None:
        home = root / "home"
        config = home / ".omnigent"
        config.mkdir(parents=True)
        self.host_id = uuid.uuid4().hex
        name = f"hangup-{self.host_id[:8]}"
        (config / "config.yaml").write_text(
            yaml.safe_dump({"host": {"host_id": self.host_id, "name": name}})
        )
        self.log_path = root / "host.log"
        env = isolated_process_env(
            home,
            {
                "OPENAI_BASE_URL": f"{mock_url}/v1",
                "OPENAI_API_KEY": "mock-key",
                "OMNIGENT_RUNNER_ZYGOTE": str(int(use_zygote)),
            },
            None,
        )
        env.update(
            OMNIGENT_CONFIG_HOME=str(config),
            OMNIGENT_HOST_ID=self.host_id,
            OMNIGENT_HOST_NAME=name,
            TERM="xterm-256color",
        )
        env[PROCESS_LOG_FILE_ENV_VAR] = str(self.log_path)
        self.child = pexpect.spawn(
            runner_executable(),
            ["-m", "omnigent", "host", "--server", base_url, "--non-interactive", "--no-open"],
            env=apply_runner_env(env),
            cwd=compat_runner_cwd() or str(root),
            encoding="utf-8",
            timeout=5,
            dimensions=(40, 160),
        )
        # A spawn that succeeds but whose post-spawn setup raises would leak the
        # host subprocess, so tear it down before propagating the error.
        try:
            self.transcript = (root / "terminal.txt").open("w", encoding="utf-8")
            self.child.logfile_read = self.transcript
            self._stop = threading.Event()
            self._drain = threading.Thread(target=self._pump, name="host-pty-drain", daemon=True)
            self._drain.start()
        except BaseException:
            with contextlib.suppress(Exception):
                self.child.close(force=True)
            with contextlib.suppress(Exception):
                self.transcript.close()
            raise

    def _pump(self) -> None:
        while not self._stop.is_set():
            try:
                self.child.read_nonblocking(4096, timeout=0.2)
            except pexpect.TIMEOUT:
                continue
            except (pexpect.EOF, OSError, ValueError):
                return

    def hang_up(self) -> None:
        """Close the terminal: the kernel sends SIGHUP to the host's foreground group."""
        self._stop.set()
        self._drain.join(timeout=5)
        assert not self._drain.is_alive(), "pty drain thread did not stop before fd close"
        # Close through ptyprocess so it marks the fd closed; a bare os.close()
        # leaves its fileobj owning the number and GC would reclose a reused fd.
        ptyproc = self.child.ptyproc
        ptyproc.fileobj.close()
        ptyproc.fd = -1
        ptyproc.closed = True
        self.child.child_fd = -1

    def wait_exit(self, timeout: float) -> tuple[int | None, int | None]:
        deadline = time.monotonic() + timeout
        while self.child.isalive() and time.monotonic() < deadline:
            time.sleep(0.1)
        return self.child.exitstatus, self.child.signalstatus

    def close(self) -> None:
        self._stop.set()
        self._drain.join(timeout=5)
        try:
            if self.child.isalive():
                with contextlib.suppress(Exception):
                    self.child.kill(9)
                self.wait_exit(timeout=5)
            if self.child.child_fd != -1:
                with contextlib.suppress(Exception):
                    self.child.close(force=True)
        finally:
            self.transcript.close()


def _pgid_or_none(pid: int | None) -> int | None:
    if not pid:
        return None
    try:
        return os.getpgid(pid)
    except ProcessLookupError:
        return None


def _pid_running(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state not in {"Z", "X"}


def _wait_until(predicate: Callable[[], object], timeout: float, interval: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


@pytest.mark.parametrize("entrypoint", ["start", "host"])
def test_changed_host_identity_does_not_replace_a_busy_daemon(
    tmp_path: Path, isolated_mock_llm_server_url: str, entrypoint: str
) -> None:
    """A new CLI invocation preserves the old host's held model response."""
    mock_url = isolated_mock_llm_server_url
    model = f"identity-turn-{uuid.uuid4().hex[:8]}"
    configure_mock_llm(mock_url, [{"text": _REPLY, "block": True}], key=model)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with (
        isolated_local_server(tmp_path / "server") as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=30) as client,
        isolated_host(
            tmp_path / "host",
            base_url,
            env={"OPENAI_BASE_URL": f"{mock_url}/v1", "OPENAI_API_KEY": "mock-key"},
        ) as host,
    ):
        host.wait_online(client, timeout=_HOST_ONLINE_TIMEOUT_S)
        created = post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle_files({"config.yaml": _AGENT_YAML.format(model=model).encode()}),
        )
        created.raise_for_status()
        session_id = str(created.json()["session_id"])
        launch = client.post(
            f"/v1/hosts/{host.host_id}/runners",
            json={"session_id": session_id, "workspace": str(workspace)},
            timeout=_RUNNER_ONLINE_TIMEOUT_S,
        )
        launch.raise_for_status()
        runner_id = launch.json()["runner_id"]
        assert _wait_until(
            lambda: client.get(f"/v1/runners/{runner_id}/status").json().get("online"),
            _RUNNER_ONLINE_TIMEOUT_S,
        )
        bind_session_runner(client.patch, base_url, session_id, runner_id)
        response_id = send_user_message_to_session(
            client, session_id=session_id, content="Reply once."
        )
        assert _wait_until(
            lambda: httpx.get(f"{mock_url}/gate/pending", trust_env=False).json().get("pending"),
            _GATE_TIMEOUT_S,
        )
        assert client.get(f"/v1/sessions/{session_id}").json()["status"] == "running"
        config = host.home / ".omnigent"
        records = list((config / "daemons").glob("*.json"))
        assert len(records) == 1
        original_record = records[0].read_bytes()
        new_identity = uuid.uuid4().hex
        invocation_env = isolated_process_env(
            host.home,
            {
                "OMNIGENT_CONFIG_HOME": str(config),
                "OMNIGENT_HOST_ID": new_identity,
                "OMNIGENT_HOST_NAME": f"replacement-{new_identity[:8]}",
            },
            None,
        )
        args = ["host", "--background"] if entrypoint == "host" else ["start"]
        command = [runner_executable(), "-m", "omnigent", *args, "--server", base_url, "--no-open"]
        try:
            attempt = subprocess.run(
                command,
                env=apply_runner_env(invocation_env),
                cwd=compat_runner_cwd(),
                capture_output=True,
                text=True,
                timeout=60,
            )
            print(
                f"entrypoint={entrypoint} exit={attempt.returncode} host_exit={host.proc.poll()}"
            )
            print(attempt.stdout + attempt.stderr)
            assert attempt.returncode == 1
            assert "host identity changed" in attempt.stderr
            assert "runner tunnel rejection" not in attempt.stderr
            assert host.proc.poll() is None
            assert records[0].read_bytes() == original_record
            assert client.get(f"/v1/runners/{runner_id}/status").json().get("online") is True
            release_mock_gate(mock_url)
            body = poll_session_until_terminal(
                client, session_id=session_id, response_id=response_id, timeout=_TURN_TIMEOUT_S
            )
            assert body["status"] == "completed"
            assert _REPLY in final_assistant_text(body)
            assert len(get_mock_requests(mock_url, key=model)) == 1
            assert _wait_until(
                lambda: client.get(f"/v1/sessions/{session_id}").json()["status"] == "idle",
                10,
            )
            replacement = subprocess.run(
                command,
                env=apply_runner_env(invocation_env),
                cwd=compat_runner_cwd(),
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert replacement.returncode == 0, replacement.stdout + replacement.stderr
            current_record = json.loads(records[0].read_text())
            assert current_record["host_id"] == new_identity
            assert current_record["pid"] != host.proc.pid
            host.proc.wait(timeout=15)
            print(f"entrypoint={entrypoint}: held turn completed once; idle replacement succeeded")
        finally:
            release_mock_gate(mock_url)
            subprocess.run(
                [
                    runner_executable(),
                    "-m",
                    "omnigent",
                    "host",
                    "stop",
                    "--server",
                    base_url,
                    "--force",
                ],
                env=apply_runner_env(invocation_env),
                cwd=compat_runner_cwd(),
                capture_output=True,
                timeout=30,
            )


@pytest.mark.skipif(sys.platform != "linux", reason="pty hangup semantics; /proc liveness")
@pytest.mark.min_runner_version("0.21.0")
@pytest.mark.timeout(420)
@pytest.mark.parametrize("use_zygote", [True, False], ids=["zygote", "direct"])
@pytest.mark.parametrize("exit_action", ["hangup", "sigterm", "ctrl-c"])
def test_terminal_hangup_lets_in_flight_turn_finish(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
    use_zygote: bool,
    exit_action: str,
) -> None:
    mock_url = isolated_mock_llm_server_url
    model = f"hangup-turn-{uuid.uuid4().hex[:8]}"
    configure_mock_llm(mock_url, [{"text": _REPLY, "block": True}], key=model)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runner_pid: int | None = None
    zygote_pid: int | None = None
    runner_create_time: float | None = None
    zygote_create_time: float | None = None
    with (
        isolated_local_server(tmp_path / "server") as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=30) as client,
    ):
        terminal = _ForegroundHostTerminal(
            tmp_path / "host", base_url, mock_url, use_zygote=use_zygote
        )
        try:

            def _host_online() -> bool:
                try:
                    rows = client.get("/v1/hosts").json().get("hosts", [])
                except (httpx.HTTPError, ValueError):
                    return False  # server still warming up; let _wait_until retry
                return any(
                    r.get("host_id") == terminal.host_id and r.get("status") == "online"
                    for r in rows
                )

            assert _wait_until(_host_online, _HOST_ONLINE_TIMEOUT_S), (
                f"host never came online\n{terminal.log_path.read_text(errors='replace')[-4000:]}"
            )
            bundle = bundle_files({"config.yaml": _AGENT_YAML.format(model=model).encode()})
            created = post_session_bundle(client.post, "/v1/sessions", bundle)
            created.raise_for_status()
            session_id = str(created.json()["session_id"])
            launch = client.post(
                f"/v1/hosts/{terminal.host_id}/runners",
                json={"session_id": session_id, "workspace": str(workspace)},
                timeout=90.0,
            )
            assert launch.status_code == 200, launch.text
            runner_id = launch.json()["runner_id"]

            def _runner_online() -> bool:
                try:
                    status = client.get(f"/v1/runners/{runner_id}/status").json()
                except (httpx.HTTPError, ValueError):
                    return False  # runner still registering; let _wait_until retry
                return status.get("online") is True

            assert _wait_until(_runner_online, _RUNNER_ONLINE_TIMEOUT_S), (
                "host-launched runner never came online"
            )
            bind_session_runner(client.patch, base_url, session_id, runner_id)
            host_log = terminal.log_path.read_text(errors="replace")
            launched = re.search(r"Launched runner \S+ for workspace .*? \(pid=(\d+)\)", host_log)
            assert launched is not None, host_log[-4000:]
            runner_pid = int(launched.group(1))
            runner_create_time = _proc.process_create_time(runner_pid)
            forked = re.search(r"zygote pid=(\d+), runner pid=", host_log)
            zygote_pid = int(forked.group(1)) if forked else None
            assert (zygote_pid is not None) == use_zygote, "requested runner launch path not used"
            zygote_create_time = _proc.process_create_time(zygote_pid) if zygote_pid else None
            host_pgid = _pgid_or_none(terminal.child.pid)
            print(
                f"host pid={terminal.child.pid} pgid={host_pgid} zygote={zygote_pid} "
                f"(pgid={_pgid_or_none(zygote_pid)}) runner={runner_pid} "
                f"(pgid={_pgid_or_none(runner_pid)}) session={session_id} runner_id={runner_id}"
            )

            response_id = send_user_message_to_session(
                client, session_id=session_id, content=f"Reply with exactly {_REPLY}."
            )

            def _gate_pending() -> bool:
                try:
                    body = httpx.get(f"{mock_url}/gate/pending", timeout=5, trust_env=False).json()
                except (httpx.HTTPError, ValueError):
                    return False  # mock server still warming up; let _wait_until retry
                return bool(body.get("pending"))

            assert _wait_until(_gate_pending, _GATE_TIMEOUT_S), "the turn never reached the model"
            assert len(get_mock_requests(mock_url, key=model)) == 1
            before = client.get(f"/v1/sessions/{session_id}").json()
            print(f"status before hangup: {before.get('status')}")

            hangup_at = time.monotonic()
            if exit_action == "hangup":
                terminal.hang_up()
            elif exit_action == "sigterm":
                os.kill(terminal.child.pid, signal.SIGTERM)
            else:
                terminal.child.sendcontrol("c")
            host_exit = terminal.wait_exit(timeout=15)
            print(
                f"host exit (exitstatus, signalstatus)={host_exit} "
                f"after {time.monotonic() - hangup_at:.2f}s"
            )
            assert not terminal.child.isalive(), (
                f"host survived {exit_action} (test precondition): {host_exit}"
            )
            if exit_action != "hangup":
                assert _wait_until(lambda: not _pid_running(runner_pid), 15.0), (
                    f"explicit {exit_action} left the busy runner draining"
                )
                assert len(get_mock_requests(mock_url, key=model)) == 1
                print(f"explicit {exit_action}: runner stopped with the mock reply still held")
                return
            assert host_exit[1] == signal.SIGHUP, f"host should die by SIGHUP, not {host_exit}"
            # custom-lint: disable-next=sleep-then-assert -- negative window: runner must not exit
            time.sleep(2.0)
            runner_alive_at_release = _pid_running(runner_pid)
            assert runner_alive_at_release, (
                "runner must outlive the host's terminal hangup, but it exited "
                f"within 2s of the SIGHUP (host exit {host_exit})"
            )
            release_mock_gate(mock_url)
            print(
                f"gate released {time.monotonic() - hangup_at:.2f}s after hangup; "
                f"runner alive={runner_alive_at_release} zygote alive="
                f"{_pid_running(zygote_pid) if zygote_pid else None}"
            )

            body = poll_session_until_terminal(
                client, session_id=session_id, response_id=response_id, timeout=_TURN_TIMEOUT_S
            )
            settled = client.get(f"/v1/sessions/{session_id}").json()
            error = settled.get("last_task_error") or body.get("error")
            print(
                f"turn terminal {time.monotonic() - hangup_at:.1f}s after hangup: "
                f"status={body['status']} last_task_error={error}"
            )
            assert body["status"] == "completed", (
                f"the in-flight turn did not finish after the terminal hangup: "
                f"status={body['status']} last_task_error={error} "
                f"(runner alive when the model replied: {runner_alive_at_release})"
            )
            assert _REPLY in final_assistant_text(body)
            assert len(get_mock_requests(mock_url, key=model)) == 1, "turn must not be resubmitted"
            assert _wait_until(lambda: not _pid_running(runner_pid), 30.0), (
                f"runner {runner_pid} kept running after its turn finished"
            )
        finally:
            try:
                if zygote_pid is not None and not terminal.child.isalive():
                    assert _wait_until(lambda: not _pid_running(zygote_pid), 15.0), (
                        "runner zygote outlived the host"
                    )
            finally:
                # Confirm PID and start time before killing non-child processes.
                try:
                    for pid, create_time in (
                        (runner_pid, runner_create_time),
                        (zygote_pid, zygote_create_time),
                    ):
                        if (
                            pid
                            and _pid_running(pid)
                            and _proc.process_create_time(pid) == create_time
                        ):
                            with contextlib.suppress(ProcessLookupError, PermissionError):
                                os.kill(pid, 9)
                finally:
                    terminal.close()

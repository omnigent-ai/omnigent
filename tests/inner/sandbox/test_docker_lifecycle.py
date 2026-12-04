"""Owner loss must interrupt Docker startup without waiting for attestation."""

from __future__ import annotations

import contextlib
import io
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from omnigent.inner.sandbox import SandboxPolicy
from omnigent.sandbox import docker
from tests._helpers.polling import poll_until


@pytest.mark.parametrize("now,expected", [(100, 30), (179.75, 0.25), (180, None), (181, None)])
def test_startup_budget_uses_one_absolute_deadline(monkeypatch, now, expected):
    monkeypatch.setattr(docker, "time", SimpleNamespace(monotonic=lambda: now))
    if expected is None:
        with pytest.raises(TimeoutError, match="startup timed out"):
            docker._startup_remaining(180, 30)
    else:
        assert docker._startup_remaining(180, 30) == expected


def test_attestation_http_and_cli_calls_share_the_remaining_startup_budget(tmp_path, monkeypatch):
    client = tmp_path / "client"
    client.mkdir()
    probe = tmp_path / "probe"
    probe.write_bytes(b"probe fixture")
    times = iter([10, 20, 30, 40, 50, 55, 60, 65, 70])
    monkeypatch.setattr(docker, "time", SimpleNamespace(monotonic=lambda: next(times)))
    request = Mock(
        side_effect=[
            (200, b"{}"),
            (201, b'{"Id":"example"}'),
            (204, b""),
            (200, b'{"StatusCode":0}'),
            (204, b""),
        ]
    )
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(docker, "_engine_request", request)
    monkeypatch.setattr(docker.subprocess, "run", run)

    docker._prove_runtime(client / "api.sock", probe, "profile", "docker", os.defpath, 80)

    assert [call.args[-1] for call in request.call_args_list] == [60, 60, 50, 40, 30]
    assert [call.kwargs["timeout"] for call in run.call_args_list] == [25, 20, 15, 10]


@pytest.fixture
def supervisor(tmp_path, monkeypatch):
    short_directory = tempfile.TemporaryDirectory(prefix="docker-test-", dir="/tmp")
    endpoint = Path(short_directory.name) / "client.sock"
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(endpoint))
    listener.listen()
    owner_read, owner_write = os.pipe()
    child = Mock(pid=os.getpid() + 100000, stdout=io.StringIO(""))
    child.poll.return_value = None
    proxy = Mock()
    proxy.server_close.side_effect = listener.close
    handlers = {}
    settings = tmp_path / "supervisor.json"
    settings.write_text(
        json.dumps(
            {
                "command": ["private-engine"],
                "owner": os.getpid(),
                "engine": str(tmp_path / "engine.sock"),
                "client": str(endpoint),
                "policy": SandboxPolicy("linux_bwrap", True, [], [], [], False).to_jsonable(),
                "cwd": str(tmp_path),
                "admissions": str(tmp_path / "admissions"),
                "probe": str(tmp_path / "probe"),
                "nonce": "profile",
                "docker": "docker",
                "path": os.defpath,
            }
        )
    )
    monkeypatch.setattr(docker.os, "pidfd_open", lambda _owner: os.dup(owner_read), raising=False)
    monkeypatch.setattr(
        docker.signal, "signal", lambda number, handler: handlers.update({number: handler})
    )
    monkeypatch.setattr(docker.sys, "stdin", io.StringIO("start\n"))
    monkeypatch.setattr(docker.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(docker, "DockerProxy", Mock(return_value=proxy))
    monkeypatch.setattr(docker, "_engine_request", Mock(return_value=(200, b"OK")))
    try:
        yield SimpleNamespace(
            path=settings,
            endpoint=endpoint,
            owner_write=owner_write,
            handlers=handlers,
            child=child,
        )
    finally:
        listener.close()
        os.close(owner_read)
        os.close(owner_write)
        short_directory.cleanup()


@pytest.mark.parametrize("stage", ["ping", "attestation"])
@pytest.mark.parametrize("cancellation", ["owner-death", "stop"])
def test_owner_monitor_interrupts_blocked_startup(
    supervisor, monkeypatch, capsys, stage, cancellation
):
    entered = threading.Event()
    terminated = threading.Event()
    engine_killed = threading.Event()
    signals = []

    def blocked(*_arguments):
        entered.set()
        assert terminated.wait(2), "Owner monitoring did not interrupt the startup operation"
        raise RuntimeError("Startup interrupted")

    def kill_group(group, number):
        signals.append((group, number))
        if number == signal.SIGKILL:
            assert not supervisor.endpoint.exists()
            with socket.socket(socket.AF_UNIX) as connection:
                with pytest.raises(OSError):
                    connection.connect(str(supervisor.endpoint))
            if group == supervisor.child.pid:
                engine_killed.set()
            else:
                assert group == os.getpid() and engine_killed.is_set()
                terminated.set()

    def cancel():
        if entered.wait(2):
            if cancellation == "owner-death":
                os.write(supervisor.owner_write, b"owner exited")
            else:
                supervisor.handlers[signal.SIGTERM](signal.SIGTERM, None)

    monkeypatch.setattr(
        docker, "_engine_request" if stage == "ping" else "_prove_runtime", blocked
    )
    monkeypatch.setattr(docker.os, "killpg", kill_group)
    trigger = threading.Thread(target=cancel)
    trigger.start()
    try:
        docker._supervise(supervisor.path)
        assert terminated.is_set()
        assert (supervisor.child.pid, signal.SIGKILL) in signals
        assert (os.getpid(), signal.SIGKILL) in signals
        assert "ready" not in capsys.readouterr().out
        assert not any(thread.name == "docker-owner-monitor" for thread in threading.enumerate())
    finally:
        terminated.set()
        trigger.join(timeout=2)
    assert not trigger.is_alive()


def test_failed_attestation_joins_owner_monitor_without_killing_the_supervisor(
    supervisor, monkeypatch
):
    monkeypatch.setattr(docker, "_prove_runtime", Mock(side_effect=RuntimeError("Probe failed")))
    kill_group = Mock()
    monkeypatch.setattr(docker.os, "killpg", kill_group)

    docker._supervise(supervisor.path)

    kill_group.assert_called_once_with(supervisor.child.pid, signal.SIGTERM)
    assert not any(thread.name == "docker-owner-monitor" for thread in threading.enumerate())


def test_monitor_start_failure_still_terminates_the_engine(supervisor, monkeypatch):
    start = threading.Thread.start

    def fail_monitor(thread):
        if thread.name == "docker-owner-monitor":
            raise RuntimeError("No thread available")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_monitor)
    kill_group = Mock()
    monkeypatch.setattr(docker.os, "killpg", kill_group)

    docker._supervise(supervisor.path)

    kill_group.assert_called_once_with(supervisor.child.pid, signal.SIGTERM)
    supervisor.child.wait.assert_called_once_with(timeout=10)


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or os.environ.get("OMNIGENT_TEST_DOCKER") != "1",
    reason="Requires an explicitly enabled Linux Docker host with delegated cgroups",
)
def test_real_owner_death_during_startup_reaps_the_engine_and_detached_workload(tmp_path):
    marker = tmp_path / "startup-held.json"
    wrapper = tmp_path / "supervise.py"
    wrapper.write_text(
        "import json, os, subprocess, sys\n"
        "from pathlib import Path\n"
        "from omnigent.sandbox import docker\n"
        "original = docker._prove_runtime\n"
        "def blocked(*arguments):\n"
        "    original(*arguments)\n"
        "    settings = json.loads(Path(sys.argv[1]).read_text())\n"
        "    endpoint = Path(settings['client'])\n"
        "    status, body = docker._engine_request(endpoint, 'POST', '/containers/create', "
        "json.dumps({'Image': 'omnigent-sandbox-probe', 'Cmd': ['/probe', '--hold'], "
        "'HostConfig': {'NetworkMode': 'none'}}).encode())\n"
        "    assert status == 201, body\n"
        "    identifier = json.loads(body)['Id']\n"
        "    status, body = docker._engine_request(\n"
        "        endpoint, 'POST', f'/containers/{identifier}/start')\n"
        "    assert status == 204, body\n"
        "    settings['supervisor'] = os.getpid()\n"
        "    child = subprocess.Popen([sys.executable, '-I', '-c', "
        "'import signal; signal.pause()'])\n"
        "    settings['probe_child'] = child.pid\n"
        f"    pending = Path({str(marker.with_suffix('.tmp'))!r})\n"
        "    pending.write_text(json.dumps(settings))\n"
        f"    pending.replace({str(marker)!r})\n"
        "    child.wait()\n"
        "docker._prove_runtime = blocked\n"
        "docker._supervise(Path(sys.argv[1]))\n"
    )
    import_root = str(Path(docker.__file__).resolve().parents[2])
    wrapper_code = (
        f"import runpy,sys;sys.path.insert(0,{import_root!r});"
        f"runpy.run_path({str(wrapper)!r},run_name='__main__')"
    )
    owner_code = (
        f"import sys;sys.path.insert(0,{import_root!r})\n"
        "from pathlib import Path\n"
        "from omnigent.inner.sandbox import SandboxPolicy\n"
        "from omnigent.sandbox import docker\n"
        "original = docker._module_command\n"
        "def command(*arguments):\n"
        f"    return [sys.executable, '-I', '-c', {wrapper_code!r}, arguments[1]] "
        "if arguments[0] == '--supervise' else original(*arguments)\n"
        "docker._module_command = command\n"
        "policy = SandboxPolicy('linux_bwrap', True, [], [], [], False, docker=True)\n"
        f"docker.DockerEnvironment(policy, Path({str(tmp_path)!r})).prepare()\n"
    )
    owner = subprocess.Popen(
        [sys.executable, "-I", "-c", owner_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    descriptor = None
    try:

        def held():
            if owner.poll() is not None:
                pytest.fail(f"Docker startup exited before the fault: {owner.communicate()!r}")
            return marker.exists()

        poll_until(held, timeout_s=90, interval_s=0.05)
        settings = json.loads(marker.read_text())
        assert os.getpgid(settings["supervisor"]) == settings["supervisor"]
        assert os.getpgid(settings["probe_child"]) == settings["supervisor"]
        descriptor = os.pidfd_open(settings["supervisor"])
        owner.kill()
        owner.wait(timeout=5)
        assert select.select([descriptor], [], [], 5)[0], "Supervisor waited for the blocked probe"
        endpoint = Path(settings["client"])
        assert not endpoint.exists()
        with socket.socket(socket.AF_UNIX) as connection:
            with pytest.raises(OSError):
                connection.connect(str(endpoint))
        poll_until(lambda: not endpoint.parent.parent.exists(), timeout_s=15, interval_s=0.05)
        assert all(not Path(directory).exists() for directory in settings["cgroups"])
    finally:
        if descriptor is not None:
            os.close(descriptor)
        with contextlib.suppress(ProcessLookupError):
            owner.kill()
        owner.communicate(timeout=10)

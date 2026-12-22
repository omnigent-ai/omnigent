"""A dedicated loopback server leaves a record the desktop shell reads, outside the pidfile."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from omnigent import cli
from omnigent.host import local_server


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(local_server, "_DEDICATED_SERVERS_DIR", tmp_path / "dedicated_servers")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", tmp_path / "local_server.pid")
    return tmp_path


def test_a_dedicated_server_records_its_pid_and_port_and_clears_it(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_server, "_clear_dedicated_server_record_on_sigterm", lambda: None)
    local_server.register_dedicated_server(8123)

    record = data_dir / "dedicated_servers" / f"{os.getpid()}.json"
    assert json.loads(record.read_text()) == {"pid": os.getpid(), "port": 8123}
    # The daemon's pidfile is untouched, so it never reuses a dedicated server.
    assert not (data_dir / "local_server.pid").exists()
    assert [p.name for p in record.parent.iterdir()] == [record.name]

    local_server.clear_dedicated_server_record()
    assert not record.exists()


def test_a_failed_write_does_not_stop_the_server(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_server, "_clear_dedicated_server_record_on_sigterm", lambda: None)
    # A file where the directory should be: the record can't be written.
    (data_dir / "dedicated_servers").write_text("")
    local_server.register_dedicated_server(8123)
    local_server.clear_dedicated_server_record()


def test_the_daemon_spawned_server_writes_no_record(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(local_server.DAEMON_SPAWNED_SERVER_ENV, "1")
    local_server.register_dedicated_server(8123)

    assert not (data_dir / "dedicated_servers").exists()


def test_registering_removes_records_of_servers_that_are_gone(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = data_dir / "dedicated_servers"
    records.mkdir()
    dead, live = 999_999_901, 999_999_902
    for pid in (dead, live):
        (records / f"{pid}.json").write_text(json.dumps({"pid": pid, "port": 9000}))
    monkeypatch.setattr(local_server, "_pid_alive", lambda pid: pid == live)
    monkeypatch.setattr(local_server, "_clear_dedicated_server_record_on_sigterm", lambda: None)

    local_server.register_dedicated_server(8123)

    assert sorted(p.name for p in records.iterdir()) == sorted(
        [f"{live}.json", f"{os.getpid()}.json"]
    )


def test_sigterm_clears_the_record_and_still_ends_the_process(data_dir: Path) -> None:
    records = data_dir / "dedicated_servers"
    script = textwrap.dedent(
        f"""
        import os, signal
        from pathlib import Path
        from omnigent.host import local_server
        local_server._DEDICATED_SERVERS_DIR = Path({str(records)!r})
        local_server.register_dedicated_server(8123)
        assert (local_server._DEDICATED_SERVERS_DIR / f"{{os.getpid()}}.json").exists()
        os.kill(os.getpid(), signal.SIGTERM)
        raise SystemExit("still running after SIGTERM")
        """
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    env.pop(local_server.DAEMON_SPAWNED_SERVER_ENV, None)
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60
    )

    assert result.returncode == -signal.SIGTERM, result.stderr
    assert list(records.iterdir()) == []


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "127.0.0.2"])
def test_loopback_binds_record_their_port(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)

    assert cli._needs_dedicated_server_record(host)


def test_wildcard_bind_records_its_port_only_when_single_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    assert not cli._needs_dedicated_server_record("0.0.0.0")

    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    assert cli._needs_dedicated_server_record("0.0.0.0")


def test_non_loopback_host_without_single_user_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)

    assert not cli._needs_dedicated_server_record("10.1.2.3")

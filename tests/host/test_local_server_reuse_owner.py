"""A pidfile-recorded local server is reused only when its listener belongs to us."""

import asyncio
import http.server
import ipaddress
import logging
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from omnigent.host import local_server
from omnigent.host.connect import _build_runner_env
from omnigent.runner.transports.ws_tunnel import serve

_LINUX_ONLY = pytest.mark.skipif(not Path("/proc/net/tcp").exists(), reason="needs /proc/net/tcp")


def _proc_hex(addr: str) -> str:
    """Encode *addr* the way /proc/net/tcp{,6} prints it (host-order 32-bit words)."""
    packed = ipaddress.ip_address(addr).packed
    words = [packed[i : i + 4] for i in range(0, len(packed), 4)]
    if sys.byteorder == "little":
        words = [word[::-1] for word in words]
    return b"".join(words).hex().upper()


def _proc_row(addr: str, port: int, uid: int, state: str = "0A") -> str:
    """One /proc/net/tcp row for a socket on *addr*:*port* owned by *uid*."""
    return (
        f"   0: {_proc_hex(addr)}:{port:04X} "
        f"{_proc_hex('0.0.0.0' if ':' not in addr else '::')}:0000"
        f" {state} 00000000:00000000 00:00000000 00000000 {uid:>5} 0 12345 1"
    )


@pytest.fixture
def fake_proc_net(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point the listener lookup at fake /proc/net/tcp{,6} files."""

    def write(tcp_rows: list[str], tcp6_rows: list[str] | None = None) -> None:
        header = (
            "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid"
        )
        tcp = tmp_path / "tcp"
        tcp6 = tmp_path / "tcp6"
        tcp.write_text("\n".join([header, *tcp_rows]) + "\n")
        tcp6.write_text("\n".join([header, *(tcp6_rows or [])]) + "\n")
        monkeypatch.setattr(local_server, "_PROC_NET_TCP_PATHS", (str(tcp), str(tcp6)))

    return write


@pytest.fixture
def health_server() -> Iterator[int]:
    """A loopback server owned by this process that answers /health with 200."""

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b'{"status": "ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def pidfile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Record a local server (pid, port) in a temporary pidfile."""
    path = tmp_path / "local_server.pid"
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", path)

    def write(pid: int, port: int) -> None:
        path.write_text(f"{pid}\n{port}\n")

    return write


@pytest.fixture
def health_probes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every /health probe while still sending it."""
    probes: list[str] = []
    real_get = httpx.get

    def recording_get(url: str, *args: object, **kwargs: object) -> httpx.Response:
        probes.append(url)
        return real_get(url, *args, **kwargs)

    monkeypatch.setattr(httpx, "get", recording_get)
    return probes


@pytest.mark.parametrize(
    ("addr", "accepts"),
    [
        ("127.0.0.1", True),
        ("0.0.0.0", True),
        ("::", True),
        ("::ffff:127.0.0.1", True),
        ("::ffff:0.0.0.0", True),
        ("::1", False),
        ("10.1.2.3", False),
        ("127.0.0.2", False),
    ],
)
def test_proc_address_decoding(addr: str, accepts: bool) -> None:
    decoded = local_server._decode_proc_net_address(_proc_hex(addr))
    assert decoded == ipaddress.ip_address(addr)
    assert local_server._accepts_ipv4_loopback(decoded) is accepts


@_LINUX_ONLY
def test_own_listener_is_recognized() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        assert local_server._loopback_listener_uids(port) == {os.getuid()}
        assert local_server._reused_server_listener_is_ours(port, os.getpid())


def test_foreign_listener_is_rejected(fake_proc_net, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    monkeypatch.setattr(local_server.os, "getuid", lambda: 1000, raising=False)
    fake_proc_net([_proc_row("127.0.0.1", 6767, 1001)])
    assert local_server._loopback_listener_uids(6767) == {1001}
    assert not local_server._reused_server_listener_is_ours(6767, 4242)


def test_foreign_wildcard_listener_is_rejected(
    fake_proc_net, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    monkeypatch.setattr(local_server.os, "getuid", lambda: 1000, raising=False)
    fake_proc_net([], [_proc_row("::", 6767, 1001)])
    assert not local_server._reused_server_listener_is_ours(6767, 4242)


def test_our_ipv4_listener_ignores_a_foreign_dual_stack_wildcard(
    fake_proc_net, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    monkeypatch.setattr(local_server.os, "getuid", lambda: 1000, raising=False)
    fake_proc_net([_proc_row("127.0.0.1", 6767, 1000)], [_proc_row("::", 6767, 1001)])
    assert local_server._loopback_listener_uids(6767) == {1000}
    assert local_server._reused_server_listener_is_ours(6767, 4242)


def test_a_second_owner_on_the_port_is_rejected(
    fake_proc_net, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    monkeypatch.setattr(local_server.os, "getuid", lambda: 1000, raising=False)
    fake_proc_net([_proc_row("127.0.0.1", 6767, 1000), _proc_row("0.0.0.0", 6767, 1001)])
    assert not local_server._reused_server_listener_is_ours(6767, 4242)


def test_unrelated_rows_are_ignored(fake_proc_net, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_server.os, "getuid", lambda: 1000, raising=False)
    fake_proc_net(
        [
            _proc_row("127.0.0.1", 6767, 1000),
            _proc_row("127.0.0.1", 6768, 1001),
            _proc_row("10.1.2.3", 6767, 1001),
            _proc_row("127.0.0.1", 6767, 1001, state="01"),
        ]
    )
    assert local_server._loopback_listener_uids(6767) == {1000}
    assert local_server._reused_server_listener_is_ours(6767, 4242)


def test_no_listener_is_not_ours(fake_proc_net, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    fake_proc_net([])
    assert local_server._loopback_listener_uids(6767) == set()
    assert not local_server._reused_server_listener_is_ours(6767, 4242)


def test_kill_switch_restores_probe_only_reuse(
    fake_proc_net, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, "0")
    monkeypatch.setattr(local_server.os, "getuid", lambda: 1000, raising=False)
    fake_proc_net([_proc_row("127.0.0.1", 6767, 1001)])
    assert local_server._reused_server_listener_is_ours(6767, 4242)


def test_without_proc_the_recorded_pid_must_hold_the_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    monkeypatch.setattr(local_server, "_loopback_listener_uids", lambda port: None)
    monkeypatch.setattr(local_server.sys, "platform", "darwin")
    monkeypatch.setattr(local_server, "_pid_listens_on_port", lambda pid, port: pid == 4242)
    assert local_server._reused_server_listener_is_ours(6767, 4242)
    assert not local_server._reused_server_listener_is_ours(6767, 1111)
    monkeypatch.setattr(local_server, "_pid_listens_on_port", lambda pid, port: None)
    assert not local_server._reused_server_listener_is_ours(6767, 4242)


def test_pid_listens_on_port_sees_our_own_listener(health_server: int) -> None:
    assert local_server._pid_listens_on_port(os.getpid(), health_server) is True
    assert local_server._pid_listens_on_port(os.getpid(), health_server + 1) is False


_ME = "CORP\\me"


def _listen(ip: str, port: int, pid: int | None) -> SimpleNamespace:
    """One psutil.net_connections() entry for a socket listening on *ip*:*port*."""
    return SimpleNamespace(
        status=local_server.psutil.CONN_LISTEN, laddr=SimpleNamespace(ip=ip, port=port), pid=pid
    )


@pytest.fixture
def fake_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Run the owner checks as on Windows, against a fake TCP table and process owners.

    The process owners map pid -> username; a pid missing from it can't be opened,
    as with another user's process without admin rights. pid ``None`` is this process.
    """
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    monkeypatch.setattr(local_server.sys, "platform", "win32")
    missing = tmp_path / "no-proc-net"
    monkeypatch.setattr(
        local_server, "_PROC_NET_TCP_PATHS", (str(missing / "tcp"), str(missing / "tcp6"))
    )

    def install(
        connections: list[SimpleNamespace] | None,
        owners: dict[int, str],
        parents: dict[int, int] | None = None,
        started: dict[int, float] | None = None,
    ) -> None:
        def net_connections(kind: str) -> list[SimpleNamespace]:
            if connections is None:
                raise local_server.psutil.AccessDenied()
            return connections

        class FakeProcess:
            def __init__(self, pid: int | None = None) -> None:
                self._pid = pid

            def username(self) -> str:
                if self._pid is None:
                    return _ME
                if self._pid not in owners:
                    raise local_server.psutil.AccessDenied(self._pid)
                return owners[self._pid]

            def ppid(self) -> int:
                return (parents or {}).get(self._pid, 0)

            def create_time(self) -> float:
                return (started or {}).get(self._pid, 0.0)

        monkeypatch.setattr(local_server.psutil, "net_connections", net_connections)
        monkeypatch.setattr(local_server.psutil, "Process", FakeProcess)

    return install


def test_windows_listener_run_by_us_is_reused(fake_windows) -> None:
    fake_windows([_listen("127.0.0.1", 6767, 4242)], {4242: _ME})
    assert local_server._reused_server_listener_is_ours(6767, 4242)


@pytest.mark.parametrize(
    ("connections", "owners"),
    [
        ([_listen("127.0.0.1", 6767, 5151)], {5151: "CORP\\other"}),
        ([_listen("0.0.0.0", 6767, 5151)], {5151: "CORP\\other"}),
        (
            [_listen("127.0.0.1", 6767, 4242), _listen("0.0.0.0", 6767, 5151)],
            {4242: _ME, 5151: "CORP\\other"},
        ),
        ([_listen("::", 6767, 5151)], {5151: "CORP\\other"}),
        ([], {}),
    ],
    ids=[
        "another-user",
        "another-user-wildcard",
        "a-second-ipv4-owner",
        "another-user-ipv6-wildcard-only",
        "nothing-listens",
    ],
)
def test_windows_listener_not_ours_is_not_reused(fake_windows, connections, owners) -> None:
    fake_windows(connections, owners)
    assert local_server._listener_ownership(6767, 4242) is False
    assert not local_server._reused_server_listener_is_ours(6767, 4242)


@pytest.mark.parametrize(
    ("connections", "owners"),
    [
        ([_listen("127.0.0.1", 6767, 5151)], {}),
        ([_listen("127.0.0.1", 6767, None)], {}),
        (None, {}),
    ],
    ids=["owner-unreadable", "pid-unreported", "table-unreadable"],
)
def test_windows_listener_we_cannot_identify_is_not_reused(
    fake_windows, connections, owners
) -> None:
    fake_windows(connections, owners)
    assert local_server._listener_ownership(6767, 4242) is None
    assert not local_server._reused_server_listener_is_ours(6767, 4242)


@pytest.mark.parametrize(
    "owners", [{4242: _ME, 5151: "CORP\\other"}, {4242: _ME}], ids=["readable", "unreadable"]
)
def test_windows_ipv6_wildcard_beside_our_ipv4_listener_is_ignored(fake_windows, owners) -> None:
    # An IPv6-only "::" socket can share the port and can't take 127.0.0.1 traffic; a
    # dual-stack one could not have bound beside our IPv4 listener.
    fake_windows([_listen("127.0.0.1", 6767, 4242), _listen("::", 6767, 5151)], owners)
    assert local_server._listener_ownership(6767, 4242) is True
    assert local_server._reused_server_listener_is_ours(6767, 4242)


def test_windows_ignores_listeners_that_cannot_take_ipv4_loopback(fake_windows) -> None:
    fake_windows(
        [
            _listen("127.0.0.1", 6767, 4242),
            _listen("::1", 6767, 5151),
            _listen("10.1.2.3", 6767, 5151),
            _listen("127.0.0.1", 6768, 5151),
        ],
        {4242: _ME, 5151: "CORP\\other"},
    )
    assert local_server._listener_ownership(6767, 4242) is True


def test_windows_kill_switch_restores_probe_only_reuse(
    fake_windows, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_windows([_listen("127.0.0.1", 6767, 5151)], {5151: "CORP\\other"})
    monkeypatch.setenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, "0")
    assert local_server._reused_server_listener_is_ours(6767, 4242)


def test_windows_spawn_sees_a_foreign_listener_without_lsof(
    fake_windows, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_lsof(port: int) -> None:
        raise AssertionError("lsof is not used on Windows")

    monkeypatch.setattr(local_server, "_pid_listening_on_port", no_lsof)
    fake_windows([_listen("127.0.0.1", 6767, 4242), _listen("127.0.0.1", 6767, 5151)], {})
    assert local_server._foreign_port_owner(6767, 4242) == 5151
    fake_windows([_listen("127.0.0.1", 6767, 4242)], {})
    assert local_server._foreign_port_owner(6767, 4242) is None
    assert not local_server._spawned_listener_unverifiable(6767)


def test_windows_spawn_with_an_unreadable_table_is_unverifiable(
    fake_windows, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_windows(None, {})
    assert local_server._foreign_port_owner(6767, 4242) is None
    assert local_server._spawned_listener_unverifiable(6767)
    monkeypatch.setenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, "0")
    assert not local_server._spawned_listener_unverifiable(6767)


def test_windows_spawn_check_reads_the_table_once(
    fake_windows, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A second read must not hide an unreadable first one: if the table can't be read and a later
    # read would show a foreign listener, the port is still unverifiable.
    calls: list[str] = []

    def flaky_table(kind: str) -> list[SimpleNamespace]:
        calls.append(kind)
        if len(calls) == 1:
            raise local_server.psutil.AccessDenied()
        return [_listen("127.0.0.1", 6767, 5151)]

    fake_windows([], {})
    monkeypatch.setattr(local_server.psutil, "net_connections", flaky_table)
    assert local_server._spawned_port_check(6767, 4242) == (None, True)
    assert calls == ["tcp"]


def test_windows_spawn_that_answered_with_no_listener_shown_is_unverifiable(fake_windows) -> None:
    # Something answered /health, so an empty table doesn't identify it.
    fake_windows([], {})
    assert local_server._spawned_port_check(6767, 4242, answered=True) == (None, True)
    assert local_server._spawned_port_check(6767, 4242, answered=False) == (None, False)


def test_windows_spawn_that_answered_with_our_listener_shown_is_verified(fake_windows) -> None:
    fake_windows([_listen("127.0.0.1", 6767, 4242)], {})
    assert local_server._spawned_port_check(6767, 4242, answered=True) == (None, False)


def test_windows_spawn_ignores_an_ipv6_wildcard_only_beside_our_ipv4_listener(
    fake_windows,
) -> None:
    fake_windows([_listen("127.0.0.1", 6767, 4242), _listen("::", 6767, 5151)], {})
    assert local_server._foreign_port_owner(6767, 4242) is None
    assert local_server._spawned_port_check(6767, 4242, answered=True) == (None, False)
    # Without our IPv4 listener, the "::" listener may be dual-stack and is still foreign.
    fake_windows([_listen("::", 6767, 5151)], {})
    assert local_server._spawned_port_check(6767, 4242, answered=True) == (5151, False)


@pytest.mark.parametrize("two_process", [False, True])
def test_windows_spawn_accepts_the_interpreter_a_venv_launcher_started(
    fake_windows, two_process
) -> None:
    # The venv's python.exe (4242) runs the base interpreter (5252), which holds the listener.
    fake_windows([_listen("127.0.0.1", 6767, 5252)], {}, parents={5252: 4242})
    assert local_server._foreign_port_owner(6767, 4242, two_process=two_process) is None
    assert local_server._spawned_port_check(6767, 4242, two_process=two_process) == (None, False)


def test_windows_spawn_accepts_a_two_process_server_under_a_venv_launcher(fake_windows) -> None:
    fake_windows([_listen("127.0.0.1", 6767, 6363)], {}, parents={6363: 5252, 5252: 4242})
    assert local_server._foreign_port_owner(6767, 4242, two_process=True) is None


@pytest.mark.parametrize(
    ("parents", "started"),
    [
        ({5151: 999}, {}),
        ({5151: 4242}, {5151: 1.0, 4242: 2.0}),
    ],
    ids=["unrelated-parent", "stale-parent-pid"],
)
def test_windows_spawn_still_sees_a_listener_we_did_not_start(
    fake_windows, parents, started
) -> None:
    fake_windows([_listen("127.0.0.1", 6767, 5151)], {}, parents=parents, started=started)
    assert local_server._foreign_port_owner(6767, 4242) == 5151


def test_windows_kill_switch_covers_the_spawn_check(
    fake_windows, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_windows([_listen("127.0.0.1", 6767, 5151)], {5151: "CORP\\other"})
    monkeypatch.setenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, "0")
    assert local_server._foreign_port_owner(6767, 4242) is None
    assert local_server._spawned_port_check(6767, 4242) == (None, False)


def test_spawn_check_is_windows_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    monkeypatch.setattr(local_server.sys, "platform", "linux")
    monkeypatch.setattr(local_server, "_windows_loopback_listener_pids", lambda port: None)
    assert not local_server._spawned_listener_unverifiable(6767)


def test_ensure_stops_a_windows_server_whose_port_listeners_are_unknown(
    fake_windows, pidfile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The parent would send its admin token to whatever listens once /health answers.
    fake_windows(None, {})
    monkeypatch.setattr(local_server, "server_config_signature", lambda **_: "sig")
    monkeypatch.setattr(local_server, "_resolve_effective_base_path", lambda: "/")
    monkeypatch.setattr(local_server, "_resolve_effective_frame_ancestors", lambda: "")
    monkeypatch.setattr(local_server, "pick_local_port", lambda: 6767)
    child = SimpleNamespace(pid=4242)
    log_path = tmp_path / "server.log"
    monkeypatch.setattr(
        local_server,
        "_spawn_local_server",
        lambda port, *args, **kwargs: local_server._SpawnedLocalServer(
            proc=child, log_path=log_path, base_url=f"http://127.0.0.1:{port}", port=port
        ),
    )
    monkeypatch.setattr(
        local_server, "_wait_for_local_omnigent_server", lambda *args, **kwargs: None
    )
    terminated: list[int] = []
    monkeypatch.setattr(local_server, "_terminate_pid", terminated.append)
    monkeypatch.setattr(local_server, "_record_server_startup_failure", lambda path: None)

    def must_not_record(*args: object, **kwargs: object) -> None:
        raise AssertionError("an unverified server was recorded")

    monkeypatch.setattr(local_server, "_write_local_server_record", must_not_record)

    with pytest.raises(local_server.LocalServerStartupError, match="could not be identified"):
        local_server.ensure_local_omnigent_server()
    assert terminated == [4242]


@_LINUX_ONLY
def test_recorded_server_we_own_is_reused(
    health_server: int, pidfile, health_probes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    pidfile(os.getpid(), health_server)
    assert local_server.local_server_url_if_healthy() == f"http://127.0.0.1:{health_server}"
    assert len(health_probes) == 1


@_LINUX_ONLY
def test_recorded_port_taken_by_another_user_is_not_probed(
    health_server: int,
    pidfile,
    health_probes: list[str],
    fake_proc_net,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    pidfile(os.getpid(), health_server)
    fake_proc_net([_proc_row("127.0.0.1", health_server, os.getuid() + 1)])
    assert local_server.local_server_url_if_healthy() is None
    assert health_probes == []


@_LINUX_ONLY
def test_reconnect_gate_refuses_a_port_another_user_took(
    health_server: int, pidfile, fake_proc_net, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The daemon resends the admin bearer token whenever this gate passes.
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    pidfile(os.getpid(), health_server)
    url = f"http://127.0.0.1:{health_server}"
    fake_proc_net([_proc_row("127.0.0.1", health_server, os.getuid())])
    assert local_server.local_server_still_serves(url)
    fake_proc_net([_proc_row("127.0.0.1", health_server, os.getuid() + 1)])
    assert not local_server.local_server_still_serves(url)


def test_ensure_refuses_a_second_server_when_the_listener_is_unverifiable(
    pidfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A second server on the same data dir would overwrite the pidfile and leave the first running.
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    pidfile(os.getpid(), 6767)
    monkeypatch.setattr(local_server, "_loopback_listener_uids", lambda port: None)
    monkeypatch.setattr(local_server, "_pid_listens_on_port", lambda pid, port: None)
    monkeypatch.setattr(local_server, "_process_uses_local_data_dir", lambda pid: True)
    monkeypatch.setattr(local_server, "server_config_signature", lambda **_: "sig")
    monkeypatch.setattr(local_server, "_resolve_effective_base_path", lambda: "/")

    def must_not_spawn(port: int, base_path: str) -> None:
        raise AssertionError("a second server was spawned on the same data dir")

    monkeypatch.setattr(local_server, "_spawn_local_server", must_not_spawn)

    with pytest.raises(local_server.LocalServerStartupError, match="could not be verified"):
        local_server.ensure_local_omnigent_server()


@_LINUX_ONLY
def test_daemon_url_with_a_foreign_listener_is_flagged(
    fake_proc_net, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    monkeypatch.setattr(local_server.os, "getuid", lambda: 1000, raising=False)
    fake_proc_net([_proc_row("127.0.0.1", 6767, 1001)])
    assert local_server.local_url_has_foreign_listener("http://127.0.0.1:6767")


@_LINUX_ONLY
def test_daemon_url_with_only_our_or_no_listener_is_not_flagged(
    fake_proc_net, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    monkeypatch.setattr(local_server.os, "getuid", lambda: 1000, raising=False)
    fake_proc_net([_proc_row("127.0.0.1", 6767, 1000)])
    assert not local_server.local_url_has_foreign_listener("http://127.0.0.1:6767")
    fake_proc_net([])
    assert not local_server.local_url_has_foreign_listener("http://127.0.0.1:6767")
    monkeypatch.setenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, "0")
    fake_proc_net([_proc_row("127.0.0.1", 6767, 1001)])
    assert not local_server.local_url_has_foreign_listener("http://127.0.0.1:6767")


_NETSTAT_LISTEN_6767 = (
    "tcp4       0      0  127.0.0.1.6767         *.*                    LISTEN\n"
)


def _fake_subprocess_run(outputs: dict[str, tuple[int, str]]):
    """Stand in for ``subprocess.run``: each command name maps to (returncode, stdout)."""

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        returncode, stdout = outputs[argv[0]]
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

    return run


def test_darwin_listener_owner_comes_from_lsof(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        local_server.subprocess,
        "run",
        _fake_subprocess_run({"netstat": (0, _NETSTAT_LISTEN_6767), "lsof": (0, "p123\nu501\n")}),
    )
    assert local_server._darwin_listener_uids(6767) == {501}


def test_darwin_listener_that_lsof_cannot_attribute_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Without root, lsof omits other users' sockets, so a listener only netstat sees is unknown.
    monkeypatch.setattr(
        local_server.subprocess,
        "run",
        _fake_subprocess_run({"netstat": (0, _NETSTAT_LISTEN_6767), "lsof": (1, "")}),
    )
    assert local_server._darwin_listener_uids(6767) is None


def test_darwin_port_nothing_listens_on_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        local_server.subprocess,
        "run",
        _fake_subprocess_run(
            {"netstat": (0, "tcp4 0 0 127.0.0.1.8080 *.* LISTEN\n"), "lsof": (1, "")}
        ),
    )
    assert local_server._darwin_listener_uids(6767) == set()


def test_darwin_without_netstat_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(argv: list[str], **_kwargs: object) -> None:
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(local_server.subprocess, "run", missing)
    assert local_server._darwin_listener_uids(6767) is None


def test_an_unknown_owner_makes_the_daemon_url_foreign(monkeypatch: pytest.MonkeyPatch) -> None:
    # The token must not go to an unidentified listener; the caller falls back to the probe check.
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    monkeypatch.setattr(local_server, "_loopback_listener_uids", lambda port: None)
    assert local_server.local_url_has_foreign_listener("http://127.0.0.1:6767")


def test_the_kill_switch_trusts_an_unknown_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, "0")
    monkeypatch.setattr(local_server, "_loopback_listener_uids", lambda port: None)
    assert not local_server.local_url_has_foreign_listener("http://127.0.0.1:6767")


def _serve_tunnel_attempts(
    monkeypatch: pytest.MonkeyPatch,
    owners: list[set[int] | None],
    server_url: str = "http://127.0.0.1:6767",
    on_owner_lookup: Callable[[], None] | None = None,
) -> list[str]:
    """Run the runner's tunnel loop against *server_url* as its listener owners change.

    :param owners: The listener uids each attempt sees, in order.
    :param on_owner_lookup: Called whenever an attempt reads the listener's owner.
    :returns: The server URLs the loop actually connected to (sent the bearer to).
    """
    remaining = list(owners)

    def lookup(port: int) -> set[int] | None:
        if on_owner_lookup is not None:
            on_owner_lookup()
        return remaining.pop(0)

    monkeypatch.setattr(local_server, "_loopback_listener_uids", lookup)
    monkeypatch.setattr(serve, "_INITIAL_RECONNECT_DELAY_S", 0.0)
    connected: list[str] = []
    shutdown = asyncio.Event()

    async def fake_serve_once(app, **kwargs):
        connected.append(kwargs["server_url"])
        if not remaining or len(connected) == len(owners):
            shutdown.set()
        raise ConnectionRefusedError("dropped")

    monkeypatch.setattr(serve, "_serve_tunnel_once", fake_serve_once)

    async def run() -> None:
        await asyncio.wait_for(
            serve.serve_tunnel(
                None,
                server_url=server_url,
                runner_id="runner_0123456789abcdef",
                runner_version="0.1.0",
                auth_token="bearer",
                tunnel_token="binding",
                shutdown_event=shutdown,
            ),
            timeout=30,
        )

    asyncio.run(run())
    return connected


_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows runners have no listener owner to check"
)


@_POSIX_ONLY
def test_runner_tunnel_reconnect_refuses_a_recorded_server_port_another_user_took(
    pidfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    pidfile(4242, 6767)
    other = os.getuid() + 1

    # Our server, then another user's listener (twice), then an unidentified one, then ours again.
    connected = _serve_tunnel_attempts(
        monkeypatch, [{os.getuid()}, {other}, {other}, None, {os.getuid()}]
    )

    assert connected == ["http://127.0.0.1:6767", "http://127.0.0.1:6767"]


@_POSIX_ONLY
def test_runner_tunnel_keeps_checking_after_the_pidfile_goes_away(
    pidfile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stopping our server removes the pidfile, which is when another user can take the port.
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    pidfile(4242, 6767)
    other = os.getuid() + 1

    connected = _serve_tunnel_attempts(
        monkeypatch,
        [{os.getuid()}, {other}, {os.getuid()}],
        on_owner_lookup=lambda: (tmp_path / "local_server.pid").unlink(missing_ok=True),
    )

    assert connected == ["http://127.0.0.1:6767", "http://127.0.0.1:6767"]


@_POSIX_ONLY
def test_runner_tunnel_to_another_users_loopback_server_connects(
    pidfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    # e.g. a Docker-published port, or a shared server under a service account.
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    pidfile(4242, 6767)

    lookups: list[None] = []

    connected = _serve_tunnel_attempts(
        monkeypatch,
        [{0}, {0}],
        server_url="http://127.0.0.1:8080",
        on_owner_lookup=lambda: lookups.append(None),
    )

    assert connected == ["http://127.0.0.1:8080", "http://127.0.0.1:8080"]
    assert lookups == []


@_POSIX_ONLY
def test_runner_tunnel_without_a_recorded_server_connects(
    pidfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)

    connected = _serve_tunnel_attempts(monkeypatch, [{0}, None])

    assert connected == ["http://127.0.0.1:6767", "http://127.0.0.1:6767"]


@_POSIX_ONLY
def test_runner_tunnel_kill_switch_from_the_host_reconnects_to_any_listener(
    pidfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The host filters a runner's env through an allowlist; the kill switch must pass it.
    with patch("omnigent.onboarding.provider_config.load_config", return_value={}):
        runner_env = _build_runner_env(
            {local_server._REUSE_OWNER_CHECK_ENV_VAR: "0"},
            server_url="http://127.0.0.1:6767",
            runner_id="runner_reuse_owner",
            binding_token="binding-token",
            workspace="/tmp/workspace",
            parent_pid=123,
        )
    assert runner_env[local_server._REUSE_OWNER_CHECK_ENV_VAR] == "0"

    monkeypatch.setenv(
        local_server._REUSE_OWNER_CHECK_ENV_VAR,
        runner_env[local_server._REUSE_OWNER_CHECK_ENV_VAR],
    )
    pidfile(4242, 6767)

    connected = _serve_tunnel_attempts(monkeypatch, [{os.getuid() + 1}, None])

    assert connected == ["http://127.0.0.1:6767", "http://127.0.0.1:6767"]


def test_runner_tunnel_to_a_remote_server_skips_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(port: int) -> set[int] | None:
        raise AssertionError("a remote server URL has no local listener to check")

    monkeypatch.setattr(local_server, "_loopback_listener_uids", unexpected)
    monkeypatch.setattr(local_server, "_read_local_server_pid_file", lambda: (4242, 8443))

    assert serve._targets_recorded_local_server("https://remote.example.com:8443") is False


@_POSIX_ONLY
def test_runner_tunnel_logs_a_refused_recorded_server_port_once(
    pidfile, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, raising=False)
    pidfile(4242, 6767)
    other = os.getuid() + 1

    with caplog.at_level(logging.WARNING, logger=serve.__name__):
        connected = _serve_tunnel_attempts(monkeypatch, [{other}, {other}, None, {os.getuid()}])

    assert connected == ["http://127.0.0.1:6767"]
    refusals = [
        r
        for r in caplog.records
        if "not verifiably this user's local Omnigent server" in r.getMessage()
    ]
    assert len(refusals) == 1
    assert "omnigent server stop" in refusals[0].getMessage()


def test_runner_tunnel_to_a_remote_server_skips_the_recorded_server_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(server_url: str) -> bool:
        raise AssertionError("a remote runner must not load the local-server check")

    monkeypatch.setattr(local_server, "local_url_is_recorded_server", unexpected)

    assert serve._targets_recorded_local_server("https://remote.example.com:8443") is False
    assert serve._targets_recorded_local_server("http://10.0.0.5:6767") is False


@pytest.mark.parametrize(
    ("url", "recorded"),
    [
        ("http://127.0.0.1:6767", True),
        ("http://localhost:6767/omnigent", True),
        ("http://[::1]:6767", True),
        ("http://127.0.0.1:6768", False),
        ("http://127.0.0.1", False),
        ("https://remote.example.com:6767", False),
        ("http://10.1.2.3:6767", False),
    ],
)
def test_recorded_server_match_is_loopback_host_and_pidfile_port(
    pidfile, url: str, recorded: bool
) -> None:
    pidfile(4242, 6767)
    assert local_server.local_url_is_recorded_server(url) is recorded


def test_no_pidfile_records_no_server(pidfile) -> None:
    assert local_server.local_url_is_recorded_server("http://127.0.0.1:6767") is False


@pytest.mark.parametrize(
    ("connections", "owners", "flagged"),
    [
        ([_listen("127.0.0.1", 6767, 5151)], {5151: "CORP\\other"}, True),
        ([_listen("127.0.0.1", 6767, 5151)], {}, True),
        (None, {}, True),
        ([_listen("127.0.0.1", 6767, 4242)], {4242: _ME}, False),
        ([], {}, False),
    ],
    ids=["another-user", "owner-unreadable", "table-unreadable", "ours", "nothing-listens"],
)
def test_windows_daemon_url_listener_owner_is_checked(
    fake_windows, connections, owners, flagged
) -> None:
    fake_windows(connections, owners)
    assert local_server.local_url_has_foreign_listener("http://127.0.0.1:6767") is flagged


def test_windows_started_server_listener_must_be_ours(
    fake_windows, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_windows([_listen("127.0.0.1", 6767, 4242)], {4242: _ME})
    assert local_server.windows_loopback_listener_is_ours(6767)
    fake_windows([_listen("127.0.0.1", 6767, 5151)], {5151: "CORP\\other"})
    assert not local_server.windows_loopback_listener_is_ours(6767)
    fake_windows([], {})
    assert not local_server.windows_loopback_listener_is_ours(6767)
    monkeypatch.setenv(local_server._REUSE_OWNER_CHECK_ENV_VAR, "0")
    assert local_server.windows_loopback_listener_is_ours(6767)


def test_windows_runner_tunnel_checks_the_recorded_server(
    pidfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Windows runner reconnecting to the recorded server's port checks who listens there.
    monkeypatch.setattr(serve.sys, "platform", "win32")
    pidfile(4242, 6767)
    assert serve._targets_recorded_local_server("http://127.0.0.1:6767") is True


@pytest.mark.parametrize("ours", [True, False])
def test_windows_wait_for_server_trusts_only_our_listener(
    monkeypatch: pytest.MonkeyPatch, ours: bool
) -> None:
    import click

    from omnigent import chat

    monkeypatch.setattr(chat.sys, "platform", "win32")
    monkeypatch.setattr(chat, "_server_get", lambda url, timeout: SimpleNamespace(status_code=200))
    monkeypatch.setattr(local_server, "windows_loopback_listener_is_ours", lambda port: ours)
    server = SimpleNamespace(proc=SimpleNamespace(poll=lambda: None), runner_id=None)
    if ours:
        chat._wait_for_server(6767, server, timeout=1.0)
    else:
        with pytest.raises(click.ClickException, match="not held by a process of yours"):
            chat._wait_for_server(6767, server, timeout=1.0)

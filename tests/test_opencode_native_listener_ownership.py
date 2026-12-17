"""The opencode-native runner releases its port before ``opencode serve`` binds it, so
no request carrying the session password may go out until the spawned process tree holds the
listening socket."""

import asyncio
import contextlib
import os
import signal
import socket
import subprocess
import sys
import threading
from collections import deque

import pytest

from omnigent.harnesses.opencode_native import app_server
from omnigent.harnesses.opencode_native.app_server import OpenCodeNativeServer

_HOST = "127.0.0.1"


def _listen() -> socket.socket:
    listener = socket.socket()
    listener.bind((_HOST, 0))
    listener.listen()
    return listener


def _child(code: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)


def test_lookup_finds_the_childs_own_listener() -> None:
    child = _child(
        "import socket,sys,time\n"
        "s=socket.socket();s.bind(('127.0.0.1',0));s.listen()\n"
        "print(s.getsockname()[1],flush=True);time.sleep(30)\n"
    )
    try:
        port = int(child.stdout.readline())
        assert app_server._process_tree_listens_on(child.pid, hostname=_HOST, port=port)
        assert not app_server._process_tree_listens_on(child.pid, hostname="0.0.0.0", port=port)
    finally:
        child.kill()
        child.wait()


def test_lookup_rejects_a_listener_someone_else_holds() -> None:
    foreign = _listen()
    child = _child("import time;time.sleep(30)")
    try:
        port = foreign.getsockname()[1]
        assert not app_server._process_tree_listens_on(child.pid, hostname=_HOST, port=port)
    finally:
        child.kill()
        child.wait()
        foreign.close()


def test_lookup_fails_closed_for_a_process_that_is_gone() -> None:
    child = _child("pass")
    child.wait()
    assert not app_server._process_tree_listens_on(child.pid, hostname=_HOST, port=1)


def _server_with(process: subprocess.Popen[bytes], port: int) -> OpenCodeNativeServer:
    server = OpenCodeNativeServer.__new__(OpenCodeNativeServer)
    server.hostname = _HOST
    server.port = port
    server.process = process
    server.auth_secret = "session-password"
    server.version = None
    server.recent_stderr = deque()
    server._stderr_reader = None
    return server


def test_readiness_probe_never_reaches_a_foreign_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    foreign = _listen()
    accepted: list[socket.socket] = []
    foreign.settimeout(0.05)
    stop = threading.Event()

    def accept_all() -> None:
        while not stop.is_set():
            try:
                connection, _ = foreign.accept()
            except OSError:
                continue
            accepted.append(connection)

    thread = threading.Thread(target=accept_all, daemon=True)
    thread.start()
    child = _child("import time;time.sleep(30)")
    monkeypatch.setattr(OpenCodeNativeServer, "_stderr_excerpt", lambda self: "")
    try:
        server = _server_with(child, foreign.getsockname()[1])
        with pytest.raises(RuntimeError, match="did not become ready"):
            asyncio.run(server._wait_until_ready(attempts=3, delay=0.01))
    finally:
        stop.set()
        thread.join()
        child.kill()
        child.wait()
        for connection in accepted:
            connection.close()
        foreign.close()
    assert accepted == [], "the runner connected to a listener its child does not own"


_HTTP_CHILD = """
import http.server, json, socket, sys
status = int(sys.argv[1])
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"version": "9.9.9"}).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
print(server.server_address[1], flush=True)
server.serve_forever()
"""


_LISTENER_CODE = (
    "import socket,time\n"
    "s=socket.socket();s.bind(('127.0.0.1',0));s.listen()\n"
    "print(s.getsockname()[1],flush=True);time.sleep(30)\n"
)


def test_lookup_walks_to_a_grandchild_listener() -> None:
    # The walk follows each parent's children list, so a listener two levels down is found.
    child = _child(
        "import subprocess,sys,time\n"
        f"g=subprocess.Popen([sys.executable,'-c',{_LISTENER_CODE!r}],stdout=subprocess.PIPE)\n"
        "print(g.stdout.readline().decode().strip(), g.pid, flush=True)\n"
        "time.sleep(30)\n"
    )
    grandchild_pid = None
    try:
        port, grandchild_pid = map(int, child.stdout.readline().split())
        assert app_server._process_tree_listens_on(child.pid, hostname=_HOST, port=port)
    finally:
        if grandchild_pid is not None:
            with contextlib.suppress(OSError):
                os.kill(grandchild_pid, signal.SIGKILL)
        child.kill()
        child.wait()


@pytest.mark.parametrize("status", [200, 401])
def test_readiness_probe_reaches_the_childs_own_server(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", _HTTP_CHILD, str(status)], stdout=subprocess.PIPE
    )
    monkeypatch.setattr(OpenCodeNativeServer, "_stderr_excerpt", lambda self: "")
    try:
        server = _server_with(child, int(child.stdout.readline()))
        if status == 200:
            asyncio.run(server._wait_until_ready(attempts=50, delay=0.05))
            assert server.version == "9.9.9"
        else:
            with pytest.raises(RuntimeError, match="rejected the per-session password"):
                asyncio.run(server._wait_until_ready(attempts=50, delay=0.05))
    finally:
        child.kill()
        child.wait()


def test_lookup_falls_back_to_psutil_without_proc_children_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A kernel without CONFIG_PROC_CHILDREN has /proc but no task/<tid>/children files.
    if not os.path.isdir("/proc"):
        pytest.skip("needs /proc")
    real_read_text = app_server.Path.read_text

    def read_text(self, *args, **kwargs):
        if self.name == "children":
            raise FileNotFoundError(str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(app_server.Path, "read_text", read_text)
    child = _child(
        "import subprocess,sys,time\n"
        f"g=subprocess.Popen([sys.executable,'-c',{_LISTENER_CODE!r}],stdout=subprocess.PIPE)\n"
        "print(g.stdout.readline().decode().strip(), g.pid, flush=True)\n"
        "time.sleep(30)\n"
    )
    grandchild_pid = None
    try:
        port, grandchild_pid = map(int, child.stdout.readline().split())
        assert app_server._process_tree_listens_on(child.pid, hostname=_HOST, port=port)
    finally:
        if grandchild_pid is not None:
            with contextlib.suppress(OSError):
                os.kill(grandchild_pid, signal.SIGKILL)
        child.kill()
        child.wait()


def test_an_uninspectable_tree_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    class _Denied:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def net_connections(self, kind: str):
            raise app_server.psutil.AccessDenied(self.pid)

        def connections(self, kind: str):
            raise app_server.psutil.AccessDenied(self.pid)

    monkeypatch.setattr(app_server, "_descendant_pids", lambda pid: [pid])
    monkeypatch.setattr(app_server.psutil, "Process", _Denied)
    app_server._UNINSPECTABLE_WARNED.discard(424242)
    with caplog.at_level(logging.WARNING, logger=app_server.__name__):
        for _ in range(3):
            assert not app_server._process_tree_listens_on(424242, hostname="127.0.0.1", port=1234)
    warnings = [
        r
        for r in caplog.records
        if "Can't inspect the opencode serve process tree" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "pid=424242" in warnings[0].getMessage() and "port=1234" in warnings[0].getMessage()

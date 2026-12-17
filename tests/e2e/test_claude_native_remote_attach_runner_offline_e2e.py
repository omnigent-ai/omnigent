"""A remote ``omnigent claude --resume`` waits calmly while the session's runner is offline.

Run on a machine other than the session's runner, for example a laptop attached to a
remote host, ``omnigent claude --resume <id>`` attaches through the server's terminal
WebSocket. When that runner goes offline, the server accepts each attach and closes it
with 1013, "session runner is not connected". The wrapper redialled every 5 s for as long
as it stayed open, printed a reconnect line each time, and while attached read the
terminal resource four times a second.

This drives a real server, a real host whose runner runs a fake Claude in a real tmux
pane, and the real wrapper in a pseudo-terminal, through an in-test front door. The door
reports the runner's tmux socket at a path that doesn't exist here, as a runner on another
machine does, so the wrapper takes its WebSocket attach. The door counts the wrapper's
attach dials and terminal reads; it changes nothing else.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pexpect
import pytest

from omnigent.testing.process_reaper import find_leaked_omnigent_processes
from tests._helpers.live_server import isolated_process_env
from tests._helpers.server_runner import server_runner

pytestmark = [
    pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is required"),
    pytest.mark.timeout(420),
]

_ATTACH_PATH = re.compile(r"^/v1/sessions/[^/]+/resources/terminals/[^/?]+/attach(?:\?|$)")
_TERMINAL_PATH = re.compile(r"^/v1/sessions/[^/]+/resources/terminals/[^/?]+/?(?:\?|$)")
# Long enough for the old 0.25 s terminal watcher and the old 5 s redial cap to show.
_HEALTHY_WINDOW_S = 20.0
_OFFLINE_WINDOW_S = 90.0
_READY_MARK = "FAKE CLAUDE READY"


def _claude_stub(path: Path) -> None:
    """A ``claude`` that answers the runner's probes and otherwise idles in its pane."""
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "2.1.296 (Claude Code)"; exit 0; fi\n'
        'case "$1" in -p|--print) exit 0 ;; -*) ;; ?*) exit 0 ;; esac\n'
        f"echo '{_READY_MARK}'\n"
        "while :; do sleep 60; done\n"
    )
    path.chmod(0o755)


# Runs the wrapper module as ``python -m omnigent.cli`` does, plus test-only diagnostics that
# change no behavior: SIGUSR1 dumps every thread's stack, SIGUSR2 dumps every asyncio task's
# stack, and the attach's WebSocket close and terminal probes are logged with monotonic times.
_WRAPPER_BOOTSTRAP = r"""
import asyncio, faulthandler, json, runpy, signal, sys, time
from pathlib import Path

diagnostics_dir = Path(sys.argv[1])
sys.argv = ["omnigent", *sys.argv[2:]]
diagnostics_dir.mkdir(parents=True, exist_ok=True)
thread_dump = (diagnostics_dir / "wrapper-threads.log").open("w", buffering=1)
faulthandler.register(signal.SIGUSR1, file=thread_dump, all_threads=True)
events = (diagnostics_dir / "wrapper-attach-events.log").open("w", buffering=1)


def _record(event, **fields):
    entry = {"monotonic": round(time.monotonic(), 3), "event": event, **fields}
    events.write(json.dumps(entry, default=str) + "\n")


def _dump_tasks(signum, frame):
    with (diagnostics_dir / "wrapper-tasks.log").open("w") as out:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            out.write("no event loop is running in the main thread\n")
        else:
            for task in asyncio.all_tasks(loop):
                out.write(f"--- task {task.get_name()} done={task.done()}\n")
                task.print_stack(file=out)
        out.write("end of task dump\n")


signal.signal(signal.SIGUSR2, _dump_tasks)

import omnigent.harnesses.claude_native.main as claude_main

_original_websocket_to_stdout = claude_main._websocket_to_stdout


async def _traced_websocket_to_stdout(ws, stdout_fd):
    _record("ws_to_stdout_started")
    try:
        await _original_websocket_to_stdout(ws, stdout_fd)
    except BaseException as exc:
        _record(
            "ws_to_stdout_raised",
            error=f"{type(exc).__name__}: {exc}",
            close_code=getattr(ws, "close_code", None),
            close_reason=getattr(ws, "close_reason", None),
        )
        raise
    _record(
        "ws_to_stdout_returned",
        close_code=getattr(ws, "close_code", None),
        close_reason=getattr(ws, "close_reason", None),
    )


claude_main._websocket_to_stdout = _traced_websocket_to_stdout

_original_terminal_gone = claude_main._is_terminal_resource_gone


async def _traced_terminal_gone(*args, **kwargs):
    gone = await _original_terminal_gone(*args, **kwargs)
    _record("terminal_probe", gone=gone)
    return gone


claude_main._is_terminal_resource_gone = _traced_terminal_gone

runpy.run_module("omnigent.cli", run_name="__main__", alter_sys=True)
"""


def _request_wrapper_stacks(child: pexpect.spawn, diagnostics_dir: Path) -> str:
    """Ask the wrapper for its thread and task stacks and return the report, or why none came."""
    tasks_file = diagnostics_dir / "wrapper-tasks.log"
    threads_file = diagnostics_dir / "wrapper-threads.log"
    if not child.isalive():
        return "the wrapper had already exited, so it has no stacks to report"
    for signum in (signal.SIGUSR1, signal.SIGUSR2):
        os.kill(child.pid, signum)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        tasks_done = tasks_file.exists() and "end of task dump" in tasks_file.read_text()
        if tasks_done and threads_file.exists() and threads_file.stat().st_size:
            break
        time.sleep(0.1)
    return (
        f"--- wrapper asyncio tasks ({tasks_file}) ---\n"
        + (tasks_file.read_text()[-6000:] if tasks_file.exists() else "(no task dump)\n")
        + f"\n--- wrapper threads ({threads_file}) ---\n"
        + (threads_file.read_text()[-4000:] if threads_file.exists() else "(no thread dump)\n")
    )


def _wrapper_events_since(diagnostics_dir: Path, since: float) -> tuple[str, dict | None]:
    """The wrapper's attach events at or after *since*, and the first WebSocket close it saw."""
    path = diagnostics_dir / "wrapper-attach-events.log"
    if not path.exists():
        return "(no wrapper attach events were logged)", None
    lines, close = [], None
    for raw in path.read_text().splitlines():
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if entry.get("monotonic", 0.0) < since:
            continue
        lines.append(raw)
        if close is None and entry.get("event") in {
            "ws_to_stdout_returned",
            "ws_to_stdout_raised",
        }:
            close = {**entry, "after_kill_s": round(entry["monotonic"] - since, 3)}
    return "\n".join(lines) or "(no wrapper attach events after the kill)", close


class _RemoteRunnerDoor:
    """Front door between the wrapper and the server.

    Plain HTTP requests are forwarded one per connection, so each can be read. A terminal
    resource's ``tmux_socket`` is reported at *hidden_socket*, a path that doesn't exist on
    this machine. Terminal attach upgrades are counted and then piped byte for byte.
    """

    def __init__(self, backend_port: int, hidden_socket: str) -> None:
        self._backend = ("127.0.0.1", backend_port)
        self._hidden_socket = hidden_socket
        self._lock = threading.Lock()
        self.dials: list[float] = []
        self.terminal_reads: list[float] = []
        self.runner_sockets: set[str] = set()
        door = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                door._handle(self.request)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @staticmethod
    def _close(sock: socket.socket) -> None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            sock.close()

    def _pipe(self, source: socket.socket, destination: socket.socket) -> None:
        try:
            while chunk := source.recv(65536):
                destination.sendall(chunk)
        except OSError:
            pass
        finally:
            self._close(source)
            self._close(destination)

    def _handle(self, client: socket.socket) -> None:
        head = b""
        client.settimeout(30.0)
        with contextlib.suppress(OSError):
            while b"\r\n\r\n" not in head and len(head) < 65536 and (chunk := client.recv(65536)):
                head += chunk
        header_block, _, rest = head.partition(b"\r\n\r\n")
        lines = header_block.decode("latin-1").split("\r\n")
        method, path, *_ = [*lines[0].split(" "), "", ""]
        upgrade = any(line.lower().startswith("upgrade:") for line in lines[1:])
        try:
            upstream = socket.create_connection(self._backend, timeout=10.0)
        except OSError:
            self._close(client)
            return
        if upgrade:
            if _ATTACH_PATH.match(path):
                with self._lock:
                    self.dials.append(time.monotonic())
            client.settimeout(None)
            upstream.settimeout(None)
            with contextlib.suppress(OSError):
                upstream.sendall(head)
                forward = threading.Thread(target=self._pipe, args=(client, upstream), daemon=True)
                forward.start()
                self._pipe(upstream, client)
                forward.join(timeout=1.0)
            return
        kept = [
            line
            for line in lines[1:]
            if line.split(":", 1)[0].strip().lower()
            not in {"connection", "keep-alive", "accept-encoding"}
        ]
        request = "\r\n".join([lines[0], *kept, "Connection: close"]).encode("latin-1")
        terminal_read = method == "GET" and _TERMINAL_PATH.match(path) is not None
        if terminal_read:
            with self._lock:
                self.terminal_reads.append(time.monotonic())
        try:
            upstream.sendall(request + b"\r\n\r\n" + rest)
            client.settimeout(None)
            upstream.settimeout(None)
            forward = threading.Thread(target=self._pipe, args=(client, upstream), daemon=True)
            forward.start()
            if not terminal_read:
                self._pipe(upstream, client)  # streams and long polls pass straight through
                return
            response = b""
            upstream.settimeout(60.0)
            while chunk := upstream.recv(65536):
                response += chunk
            client.sendall(self._report_remote_socket(response))
        except OSError:
            pass
        finally:
            self._close(client)
            self._close(upstream)

    def _report_remote_socket(self, response: bytes) -> bytes:
        """Rewrite a terminal resource's ``tmux_socket`` to the hidden path."""
        head, _, body = response.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        if lines[0].split(" ")[1:2] != ["200"]:
            return response
        if any(line.lower().startswith("transfer-encoding:") for line in lines[1:]):
            body = _dechunk(body)
        try:
            payload = json.loads(body)
        except ValueError:
            return response
        metadata = payload.get("metadata") if isinstance(payload, dict) else None
        if not isinstance(metadata, dict) or not isinstance(metadata.get("tmux_socket"), str):
            return response
        with self._lock:
            self.runner_sockets.add(metadata["tmux_socket"])
        metadata["tmux_socket"] = self._hidden_socket
        encoded = json.dumps(payload).encode()
        kept = [
            line
            for line in lines[1:]
            if line.split(":", 1)[0].strip().lower() not in {"content-length", "transfer-encoding"}
        ]
        rebuilt = "\r\n".join([lines[0], *kept, f"Content-Length: {len(encoded)}"])
        return rebuilt.encode("latin-1") + b"\r\n\r\n" + encoded

    def counts_between(self, start: float, end: float) -> tuple[int, int]:
        """Attach dials and terminal reads that arrived in ``[start, end)``."""
        with self._lock:
            dials = sum(start <= t < end for t in self.dials)
            reads = sum(start <= t < end for t in self.terminal_reads)
        return dials, reads

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


def _dechunk(body: bytes) -> bytes:
    out = b""
    while body:
        size_line, _, body = body.partition(b"\r\n")
        size = int(size_line.split(b";")[0] or b"0", 16)
        if size == 0:
            break
        out, body = out + body[:size], body[size + 2 :]
    return out


class _Screen:
    """Everything the wrapper writes to its terminal, with when it arrived."""

    def __init__(self, child: pexpect.spawn) -> None:
        self._child = child
        self._lock = threading.Lock()
        self._chunks: list[tuple[float, str]] = []
        self._thread = threading.Thread(target=self._drain, daemon=True)
        self._thread.start()

    def _drain(self) -> None:
        while True:
            try:
                data = self._child.read_nonblocking(65536, timeout=1.0)
            except pexpect.TIMEOUT:
                continue
            except (pexpect.EOF, OSError):
                return
            with self._lock:
                self._chunks.append((time.monotonic(), data))

    def text(self, since: float = 0.0) -> str:
        with self._lock:
            return "".join(data for at, data in self._chunks if at >= since)


def _wait(condition, *, timeout: float, describe) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.25)
    raise AssertionError(describe())


def test_remote_attach_waits_calmly_while_the_runner_is_offline(tmp_path: Path) -> None:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    _claude_stub(stub_bin / "claude")
    path = f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}"
    hidden_socket = str(tmp_path / "remote-machine" / "tmux.sock")
    workspace = tmp_path / "work"
    workspace.mkdir()

    with server_runner(tmp_path / "stack") as stack:
        stack.start_host(env={"PATH": path})
        client = httpx.Client(base_url=stack.base_url, trust_env=False, timeout=30.0)
        agents = client.get("/v1/agents").json()
        agents = agents.get("data", agents) if isinstance(agents, dict) else agents
        agent = next(a for a in agents if a.get("harness") == "claude-native")
        session_id = client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "initial_items": [],
                "host_id": stack.host_id,
                "workspace": str(workspace),
                "title": "remote attach while the runner is offline",
            },
        ).json()["id"]

        def terminal_running() -> bool:
            # Until the host's runner answers, the list is an error rather than a page.
            response = client.get(f"/v1/sessions/{session_id}/resources/terminals")
            rows = response.json().get("data") if response.status_code == 200 else None
            return any(
                isinstance(row, dict) and (row.get("metadata") or {}).get("running")
                for row in rows or []
            )

        _wait(
            terminal_running,
            timeout=90.0,
            describe=lambda: f"the host never started Claude's terminal\n{stack.log_tail()}",
        )

        door = _RemoteRunnerDoor(stack.port, hidden_socket)
        wrapper_home = tmp_path / "laptop-home"
        wrapper_home.mkdir()
        env = isolated_process_env(wrapper_home, {"PATH": path, "TERM": "xterm-256color"}, None)
        # Under the wrapper's own log directory, so the CI log upload picks the files up.
        diagnostics_dir = wrapper_home / ".omnigent" / "logs" / "remote-attach-diagnostics"
        child = pexpect.spawn(
            sys.executable,
            [
                "-c",
                _WRAPPER_BOOTSTRAP,
                str(diagnostics_dir),
                "claude",
                "--server",
                door.url,
                "--resume",
                session_id,
            ],
            env=env,
            cwd=str(workspace),
            dimensions=(50, 200),
            encoding="utf-8",
            codec_errors="replace",
        )
        screen = _Screen(child)
        try:
            _wait(
                lambda: _READY_MARK in screen.text() and door.dials,
                timeout=90.0,
                describe=lambda: (
                    f"the wrapper never showed Claude's pane over the WebSocket attach "
                    f"(dials {len(door.dials)})\n{screen.text()[-3000:]}\n"
                    + _request_wrapper_stacks(child, diagnostics_dir)
                ),
            )
            healthy_start = time.monotonic()
            time.sleep(_HEALTHY_WINDOW_S)
            _, healthy_reads = door.counts_between(healthy_start, time.monotonic())

            # The runner goes offline: its host and every process the host started.
            killed = find_leaked_omnigent_processes(stack.runner_home / ".omnigent")
            killed_at = time.monotonic()
            for proc in killed:
                with contextlib.suppress(Exception):
                    proc.kill()
            offline_start = time.monotonic()
            time.sleep(_OFFLINE_WINDOW_S)
            offline_end = time.monotonic()
            offline_dials, offline_reads = door.counts_between(offline_start, offline_end)
            offline_text = screen.text(offline_start)
            status_lines = len(re.findall(r"reconnect", offline_text, flags=re.IGNORECASE))
            wrapper_events, close_observed = _wrapper_events_since(diagnostics_dir, killed_at)
            stacks = _request_wrapper_stacks(child, diagnostics_dir)
            diagnostics = (
                f"--- wrapper attach events since the kill ({diagnostics_dir}) ---\n"
                f"{wrapper_events[-6000:]}\n{stacks}"
            )
            summary = {
                "healthy_terminal_reads": healthy_reads,
                "healthy_window_s": _HEALTHY_WINDOW_S,
                "killed": len(killed),
                "offline_dials": offline_dials,
                "offline_terminal_reads": offline_reads,
                "offline_status_lines": status_lines,
                "offline_window_s": _OFFLINE_WINDOW_S,
                "wrapper_alive": child.isalive(),
                "wrapper_ws_close_observed": close_observed,
            }
            print(json.dumps(summary))

            # The path really ran: a WebSocket attach to a runner that then went offline.
            assert killed, "no host or runner process was found to stop"
            assert "runner is not connected" in offline_text, (
                f"the server never refused an attach for the offline runner: {summary}\n"
                f"{offline_text[-3000:]}\n{diagnostics}"
            )
            assert child.isalive(), (
                f"the wrapper exited instead of waiting: {summary}\n{diagnostics}"
            )
            problems = []
            if healthy_reads > _HEALTHY_WINDOW_S * 0.75:
                problems.append(
                    f"while attached it read the terminal {healthy_reads} times in "
                    f"{_HEALTHY_WINDOW_S:.0f} s"
                )
            if offline_dials > 12:
                problems.append(
                    f"it redialled {offline_dials} times in {_OFFLINE_WINDOW_S:.0f} s "
                    "while the runner was offline"
                )
            if status_lines > 3:
                problems.append(f"it printed {status_lines} reconnect lines while waiting")
            assert not problems, (
                "the remote attach kept hammering an offline runner: "
                + "; ".join(problems)
                + f"\n{summary}\n{diagnostics}"
            )
        finally:
            child.terminate(force=True)
            door.close()
            client.close()
            for sock in door.runner_sockets:
                subprocess.run(
                    ["tmux", "-S", sock, "kill-server"], capture_output=True, timeout=10
                )

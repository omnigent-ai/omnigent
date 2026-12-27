"""A spawned local server is handed a listening socket, so its port is never unclaimed."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import click

from omnigent import cli
from omnigent.host import local_server
from omnigent.server_listener import inherited_server_listener


def _rebind_and_listen(port: int) -> bool:
    """Return True if another socket can take *port*."""
    other = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        other.bind(("127.0.0.1", port))
        other.listen(1)
        return True
    except OSError:
        return False
    finally:
        other.close()


class ListenerTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Linux SO_REUSEADDR semantics")
    def test_bound_but_not_listening_port_can_be_taken(self) -> None:
        # The window the handoff closes: a socket that is bound but not yet listening.
        bound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        bound.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        bound.bind(("127.0.0.1", 0))
        try:
            self.assertTrue(_rebind_and_listen(bound.getsockname()[1]))
        finally:
            bound.close()

    def test_bind_loopback_listener_listens_before_returning(self) -> None:
        listener = local_server.bind_loopback_listener(0)
        try:
            self.assertTrue(listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
            self.assertFalse(_rebind_and_listen(listener.getsockname()[1]))
        finally:
            listener.close()

    def test_server_listener_listens_right_after_bind(self) -> None:
        with cli._bind_server_listener("127.0.0.1", 0) as listener:
            self.assertTrue(listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
            self.assertFalse(_rebind_and_listen(listener.getsockname()[1]))

    def test_inherited_listener_without_so_acceptconn_listens(self) -> None:
        # macOS returns ENOPROTOOPT for SO_ACCEPTCONN; the server must still adopt the socket.
        listener = local_server.bind_loopback_listener(0)
        real_getsockopt = socket.socket.getsockopt

        def getsockopt(sock: socket.socket, level: int, option: int, *args: int) -> int:
            if option == socket.SO_ACCEPTCONN:
                raise OSError(92, "Protocol not available")
            return real_getsockopt(sock, level, option, *args)

        with mock.patch.object(socket.socket, "getsockopt", getsockopt):
            adopted = inherited_server_listener(listener.detach())
        try:
            self.assertTrue(real_getsockopt(adopted, socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
            self.assertFalse(_rebind_and_listen(adopted.getsockname()[1]))
        finally:
            adopted.close()

    def test_inherited_listener_is_not_inheritable(self) -> None:
        listener = local_server.bind_loopback_listener(0)
        listener.set_inheritable(True)
        adopted = inherited_server_listener(listener.detach())
        try:
            self.assertFalse(adopted.get_inheritable())
        finally:
            adopted.close()

    def test_inherited_listener_accepts_only_a_listening_socket(self) -> None:
        listener = local_server.bind_loopback_listener(0)
        expected = listener.getsockname()
        adopted = inherited_server_listener(listener.detach())
        try:
            self.assertEqual(adopted.getsockname(), expected)
        finally:
            adopted.close()
        not_listening = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        not_listening.bind(("127.0.0.1", 0))
        with self.assertRaisesRegex(click.UsageError, "must already be listening"):
            inherited_server_listener(not_listening.detach())

    @unittest.skipIf(sys.platform == "win32", "pass_fds is POSIX-only")
    def test_child_serves_from_the_handed_down_socket(self) -> None:
        listener = local_server.bind_loopback_listener(0)
        port = listener.getsockname()[1]
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import socket, sys\n"
                "s = socket.socket(fileno=int(sys.argv[1]))\n"
                "c, _ = s.accept()\n"
                "c.sendall(b'ours')\n"
                "c.close()\n",
                str(listener.fileno()),
            ],
            pass_fds=(listener.fileno(),),
        )
        listener.close()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
                self.assertEqual(conn.recv(4), b"ours")
            self.assertEqual(child.wait(timeout=10), 0)
        finally:
            if child.poll() is None:
                child.kill()


class SpawnTest(unittest.TestCase):
    def _spawn_with_captured_popen(self, handoff: str):
        tmp = Path(tempfile.mkdtemp(prefix="listen-fd-"))
        captured: dict = {}

        def fake_popen(argv, **kwargs):
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            if "--listen-fd" in argv:
                fd = int(argv[argv.index("--listen-fd") + 1])
                probe = socket.socket(fileno=fd)
                try:
                    captured["listening_at_spawn"] = bool(
                        probe.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
                    )
                    captured["port_at_spawn"] = probe.getsockname()[1]
                finally:
                    probe.detach()
            return mock.Mock(pid=4242)

        with (
            mock.patch.dict(os.environ, {"OMNIGENT_SERVER_LISTEN_FD_HANDOFF": handoff}),
            mock.patch.object(local_server, "_local_data_dir", return_value=tmp),
            mock.patch.object(local_server.subprocess, "Popen", side_effect=fake_popen),
        ):
            spawned = local_server._spawn_local_server(0, "")
        return spawned, captured

    @unittest.skipIf(sys.platform == "win32", "pass_fds is POSIX-only")
    def test_spawned_server_inherits_a_listening_socket(self) -> None:
        spawned, captured = self._spawn_with_captured_popen("1")
        argv = captured["argv"]
        fd = int(argv[argv.index("--listen-fd") + 1])
        self.assertIn(fd, captured["kwargs"]["pass_fds"])
        # The port was already listening in the parent when the child started.
        self.assertTrue(captured["listening_at_spawn"])
        self.assertNotEqual(spawned.port, 0)
        self.assertEqual(spawned.port, captured["port_at_spawn"])
        self.assertEqual(spawned.base_url, f"http://127.0.0.1:{spawned.port}")
        self.assertEqual(argv[argv.index("--port") + 1], str(spawned.port))

    def test_handoff_kill_switch_restores_child_side_binding(self) -> None:
        spawned, captured = self._spawn_with_captured_popen("0")
        self.assertNotIn("--listen-fd", captured["argv"])
        self.assertFalse(captured["kwargs"].get("pass_fds"))
        self.assertEqual(spawned.port, 0)


class _StopAfterSpawn(Exception):
    pass


class NativeHarnessSpawnTest(unittest.TestCase):
    """The claude, codex and antigravity native harnesses hand their server a held listener."""

    def _assert_spawns_with_listener(self, run_with_local_server, **kwargs) -> None:
        listener = mock.Mock()
        with (
            mock.patch.object(
                local_server, "reserve_local_server_port", return_value=(45678, listener)
            ),
            mock.patch("omnigent.chat._start_local_server", side_effect=_StopAfterSpawn) as start,
        ):
            with self.assertRaises(_StopAfterSpawn):
                run_with_local_server(
                    Path("spec.yaml"), session_id=None, resume_picker=False, **kwargs
                )
        start.assert_called_once()
        self.assertEqual(start.call_args.args[1], 45678)
        self.assertIs(start.call_args.kwargs["listener"], listener)
        # The child owns its copy of the listener once spawned; the parent closes its own.
        listener.close.assert_called_once()

    def test_claude_native(self) -> None:
        from omnigent.harnesses.claude_native import main

        self._assert_spawns_with_listener(
            main._run_with_local_server, claude_args=(), command="claude"
        )

    def test_codex_native(self) -> None:
        from omnigent.harnesses.codex_native import main

        self._assert_spawns_with_listener(
            main._run_with_local_server, codex_args=(), command="codex", model=None, prompt=None
        )

    def test_antigravity_native(self) -> None:
        from omnigent.harnesses.antigravity_native import main

        self._assert_spawns_with_listener(
            main._run_with_local_server, antigravity_args=(), command="agy", model=None
        )


class SdkLocalServerTest(unittest.TestCase):
    """omnigent_client.LocalServer copes with a server that listens before it serves."""

    def _server(self):
        from omnigent_client._server import LocalServer

        return LocalServer("agent", port=45679)

    def test_wait_for_ready_retries_a_read_timeout(self) -> None:
        import httpx

        ready = mock.Mock(status_code=200)
        with (
            mock.patch(
                "httpx.get", side_effect=[httpx.ReadTimeout("not serving yet"), ready]
            ) as get,
            mock.patch("time.sleep"),
        ):
            self._server()._wait_for_ready(timeout=5.0)
        self.assertEqual(get.call_count, 2)

    def test_failed_start_stops_the_child(self) -> None:
        server = self._server()
        with (
            mock.patch("subprocess.Popen") as popen,
            mock.patch.object(server, "_find_project_root", return_value=os.getcwd()),
            mock.patch.object(
                server, "_wait_for_ready", side_effect=RuntimeError("did not start")
            ),
            mock.patch.object(server, "_stop") as stop,
        ):
            with self.assertRaisesRegex(RuntimeError, "did not start"):
                server._start()
        popen.assert_called_once()
        stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()

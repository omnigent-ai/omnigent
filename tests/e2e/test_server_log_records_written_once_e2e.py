"""E2E: ``omnigent server`` writes each of its log records once, not to two files.

The CLI sets up an always-on diagnostics log (``logs/cli/cli-*.log``) before it
dispatches, and ``omnigent server`` then configures the server's own process log
(``logs/server/server-*.log``) on the same ``omnigent`` logger. If both handlers
stay attached, every server record is formatted and written twice on the event
loop, and the CLI's rotating handler adds a size check with several
GIL-releasing syscalls per record. In a busy server those syscalls wait behind
worker threads for the GIL, so the duplicate write is paid as loop stall time.

The server here is real and is started the way users start it
(``python -m omnigent server``). The test opens and closes the web sidebar's
``/v1/sessions/updates`` socket repeatedly; each one logs a "connected" and a
"disconnected" record from the server's route. Every such record must appear
exactly once across the data dir's log files, in the server log, and the CLI
diagnostics log must still hold the CLI's own start record and point at the
server log.

Run: uv run --no-sync pytest tests/e2e/test_server_log_records_written_once_e2e.py -v -s
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

from websockets.sync.client import connect

from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until

# ``python -m omnigent``: the real entry point, including its logging setup.
_PYTHON_M_OMNIGENT = (
    'import runpy\n\nrunpy.run_module("omnigent", run_name="__main__", alter_sys=True)\n'
)
_SOCKETS = 20
_CONNECTED = "session-updates stream connected"
_DISCONNECTED = "session-updates stream disconnected"


def _open_and_close_sidebar_socket(base_url: str) -> None:
    url = base_url.replace("http://", "ws://", 1)
    no_proxy = {"proxy": None} if "proxy" in inspect.signature(connect).parameters else {}
    with connect(f"{url}/v1/sessions/updates", open_timeout=30, **no_proxy) as socket:
        socket.send(json.dumps({"type": "watch", "session_ids": []}))
        while json.loads(socket.recv(timeout=30)).get("type") != "snapshot":
            pass


def _log_files(logs_dir: Path) -> list[Path]:
    # ``latest-cli.log`` is a symlink to the current CLI log; count files once.
    return sorted(p for p in logs_dir.rglob("*.log") if p.is_file() and not p.is_symlink())


def _count(path: Path, marker: str) -> int:
    return sum(marker in line for line in path.read_text(errors="replace").splitlines())


def test_server_writes_each_log_record_once(tmp_path: Path) -> None:
    logs_dir = tmp_path / "server-home" / ".omnigent" / "logs"
    with isolated_local_server(tmp_path, bootstrap=_PYTHON_M_OMNIGENT) as base_url:
        for _ in range(_SOCKETS):
            _open_and_close_sidebar_socket(base_url)

        server_logs = sorted((logs_dir / "server").glob("server-*.log"))
        assert len(server_logs) == 1, f"expected one server log, found {server_logs}"
        server_log = server_logs[0]
        poll_until(
            lambda: _count(server_log, _DISCONNECTED) >= _SOCKETS,
            timeout_s=30,
        )

        files = _log_files(logs_dir)
        cli_logs = [p for p in files if p.parent.name == "cli"]
        assert cli_logs, f"the CLI diagnostics log is missing: {files}"
        per_file = {
            str(p.relative_to(logs_dir)): (_count(p, _CONNECTED), _count(p, _DISCONNECTED))
            for p in files
        }
        print(json.dumps({"label": "records_per_file", "sockets": _SOCKETS, "files": per_file}))

        written = {
            str(p.relative_to(logs_dir)): n
            for p, n in ((p, _count(p, _CONNECTED)) for p in files)
            if n
        }
        assert written == {str(server_log.relative_to(logs_dir)): _SOCKETS}, (
            f"each of the {_SOCKETS} 'connected' records must be written once, to the server "
            f"log only; found {written}"
        )
        assert sum(_count(p, _DISCONNECTED) for p in files) == _SOCKETS, per_file

        cli_text = "\n".join(p.read_text(errors="replace") for p in cli_logs)
        assert "CLI start" in cli_text, "the CLI diagnostics log lost its start record"
        assert str(server_log) in cli_text, (
            "the CLI diagnostics log does not point at the server log"
        )

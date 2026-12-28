"""Tests for ``omnigent host attach``: run a session that has no runner on a host.

Launch retries, rate limits and replica routing are covered with the shared
helpers in ``tests/host/test_daemon_launch.py``; these cover what the command
adds: choosing the host, server and workspace, refusing what it can't attach,
and reporting the outcome.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import respx
from click.testing import CliRunner

from omnigent.cli import cli
from omnigent.host.identity import load_host_identity_if_present

_BASE = "http://localhost:6767"
_THIS_HOST = "0123456789abcdef0123456789abcdef"
_OTHER_HOST = "host_other"
_SESSION = "conv_abc123"


@dataclass
class _FakeServer:
    router: respx.MockRouter
    snapshot: respx.Route
    rebind: respx.Route

    def launch(self, host_id: str, runner_id: str, *, online: dict | None = None) -> respx.Route:
        """A launch on *host_id* whose runner then reports *online* (connected by default)."""
        self.router.get(f"{_BASE}/v1/runners/{runner_id}/status").mock(
            return_value=httpx.Response(200, json=online or {"online": True})
        )
        return self.router.post(f"{_BASE}/v1/hosts/{host_id}/runners").mock(
            return_value=httpx.Response(200, json={"runner_id": runner_id, "status": "launching"})
        )


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_FakeServer]:
    """A fake server, with this machine a host and no stored logins or local server."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    # A fixed token, so building the request auth never reads this machine's logins.
    monkeypatch.setenv("OMNIGENT_REMOTE_AUTH_TOKEN", "test-token")
    monkeypatch.setattr(
        "omnigent.host.local_server._LOCAL_SERVER_PID_PATH", tmp_path / "local_server.pid"
    )
    # The CLI conftest hides this machine's identity; use the real lookup over env inputs.
    monkeypatch.setattr(
        "omnigent.host.identity.load_host_identity_if_present", load_host_identity_if_present
    )
    monkeypatch.setenv("OMNIGENT_HOST_ID", _THIS_HOST)
    monkeypatch.setenv("OMNIGENT_HOST_NAME", "here")
    with respx.mock(assert_all_called=False) as router:
        snapshot = router.get(f"{_BASE}/v1/sessions/{_SESSION}").mock(
            return_value=httpx.Response(200, json={"id": _SESSION, "runner_id": None})
        )
        rebind = router.patch(f"{_BASE}/v1/sessions/{_SESSION}").mock(
            return_value=httpx.Response(200, json={"id": _SESSION})
        )
        yield _FakeServer(router, snapshot, rebind)


def _invoke(*args: str, server: str | None = _BASE):
    argv = ["host", "attach", *args]
    if server is not None:
        argv += ["--server", server]
    return CliRunner().invoke(cli, argv)


def _body(route: respx.Route) -> dict:
    return json.loads(route.calls.last.request.read())


def test_runs_on_this_machines_host_and_rebinds(
    server: _FakeServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By default the runner starts on this machine, in the workspace resolved here."""
    monkeypatch.chdir(tmp_path)
    launch = server.launch(_THIS_HOST, "runner_1")

    result = _invoke(_SESSION, "--workspace", ".")

    assert result.exit_code == 0, result.output
    assert result.output == f"Runner runner_1 is running session {_SESSION}.\n"
    assert _body(launch) == {"session_id": _SESSION, "workspace": str(tmp_path.resolve())}
    # Re-bound once the runner is online, which clears a stopped session's marker.
    assert _body(server.rebind) == {"runner_id": "runner_1"}


@pytest.mark.parametrize("workspace", ["/srv/proj", "C:\\work"])
def test_runs_on_a_named_host_with_its_workspace_unchanged(
    server: _FakeServer, workspace: str
) -> None:
    """--host targets that host; its absolute path (POSIX or Windows) is sent as given."""
    launch = server.launch(_OTHER_HOST, "runner_2")

    result = _invoke(_SESSION, "--workspace", workspace, "--host", _OTHER_HOST)

    assert result.exit_code == 0, result.output
    assert _body(launch)["workspace"] == workspace


@pytest.mark.parametrize("workspace", ["~/proj", "C:work"])
def test_a_named_host_needs_an_absolute_workspace(server: _FakeServer, workspace: str) -> None:
    """A path only this machine could resolve is refused, never expanded here."""
    result = _invoke(_SESSION, "--workspace", workspace, "--host", _OTHER_HOST)

    assert result.exit_code == 2
    assert "absolute path" in result.output
    assert not server.router.calls


def test_needs_a_host_when_this_machine_is_not_one(
    server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no host identity and no --host, nothing is sent and the fix is named."""
    monkeypatch.delenv("OMNIGENT_HOST_ID")
    monkeypatch.delenv("OMNIGENT_HOST_NAME")

    result = _invoke(_SESSION, "--workspace", "/srv/proj")

    assert result.exit_code == 1
    assert "not a host" in result.output
    assert "--host" in result.output
    assert not server.router.calls


def test_uses_the_configured_server(server: _FakeServer, tmp_path: Path) -> None:
    """Without --server, the server comes from config."""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.yaml").write_text(f"server: {_BASE}\n")
    server.launch(_OTHER_HOST, "runner_3")

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST, server=None)

    assert result.exit_code == 0, result.output


def test_needs_a_server_and_never_starts_one(server: _FakeServer) -> None:
    """With no server configured and none running locally, it says so and sends nothing."""
    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST, server=None)

    assert result.exit_code == 1
    assert "no local Omnigent server is reachable" in result.output
    assert not server.router.calls


def _child(server: _FakeServer, *, runner: str, parent_runner: str) -> None:
    """Make the session a host-bound sub-agent of ``conv_parent``."""
    server.snapshot.mock(
        return_value=httpx.Response(
            200,
            json={
                "id": _SESSION,
                "runner_id": runner,
                "host_id": _OTHER_HOST,
                "parent_session_id": "conv_parent",
            },
        )
    )
    server.router.get(f"{_BASE}/v1/sessions/conv_parent").mock(
        return_value=httpx.Response(200, json={"id": "conv_parent", "runner_id": parent_runner})
    )


def test_refuses_a_session_on_its_parents_runner(server: _FakeServer) -> None:
    """A sub-agent sharing its parent's runner keeps it, even with a host of its own."""
    _child(server, runner="runner_parent", parent_runner="runner_parent")
    launch = server.launch(_OTHER_HOST, "runner_4")

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert "runs on its parent's runner" in result.output
    assert "conv_parent" in result.output
    assert not launch.called
    assert not server.rebind.called


def test_attaches_a_sub_agent_with_a_runner_of_its_own(server: _FakeServer) -> None:
    """A sub-agent whose own runner went offline gets a new one like any session."""
    _child(server, runner="runner_child_old", parent_runner="runner_parent")
    server.router.get(f"{_BASE}/v1/runners/runner_child_old/status").mock(
        return_value=httpx.Response(200, json={"online": False})
    )
    launch = server.launch(_OTHER_HOST, "runner_6")

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 0, result.output
    assert launch.called
    assert _body(server.rebind) == {"runner_id": "runner_6"}


def test_leaves_a_running_session_where_it_is(server: _FakeServer) -> None:
    """A session already on a live runner is not moved, and the output says so."""
    server.snapshot.mock(
        return_value=httpx.Response(
            200, json={"id": _SESSION, "runner_id": "runner_live", "host_id": _THIS_HOST}
        )
    )
    server.router.get(f"{_BASE}/v1/runners/runner_live/status").mock(
        return_value=httpx.Response(200, json={"online": True})
    )
    launch = server.launch(_OTHER_HOST, "runner_7")

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 0, result.output
    assert "already running on runner runner_live; left it where it is" in result.output
    assert not launch.called


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (httpx.Response(404, json={"detail": "Session not found"}), "(404): Session not found"),
        (httpx.Response(200, text="<!doctype html>"), "sent an unexpected reply"),
    ],
)
def test_reports_a_session_it_cannot_read(
    server: _FakeServer, reply: httpx.Response, message: str
) -> None:
    """A missing session or a non-Omnigent reply fails plainly, before any launch."""
    server.snapshot.mock(return_value=reply)

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert message in result.output
    assert "Traceback" not in result.output


def test_reports_a_runner_that_dies_on_startup(server: _FakeServer) -> None:
    """A runner whose process exits is an error, not "running"."""
    server.launch(
        _OTHER_HOST, "runner_5", online={"online": False, "error": "exit 127: claude not found"}
    )

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert "failed to start: exit 127: claude not found" in result.output
    assert not server.rebind.called


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (httpx.ConnectError("refused"), "Couldn't reach a server"),
        (httpx.ReadTimeout("timed out"), "may already be running"),
    ],
)
def test_tells_an_unreachable_server_from_a_lost_response(
    server: _FakeServer, error: httpx.TransportError, message: str
) -> None:
    """Only a refused connection means nothing happened; a lost response may hide a launch."""
    server.router.post(f"{_BASE}/v1/hosts/{_OTHER_HOST}/runners").mock(side_effect=error)

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert message in result.output


def test_reports_an_unparseable_proxy_setting(
    server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed proxy env var is named, not shown as a traceback."""
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:not-a-port")

    result = _invoke(
        _SESSION,
        "--workspace",
        "/srv/proj",
        "--host",
        _OTHER_HOST,
        server="https://omnigent.example.com",
    )

    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert "proxy" in result.output.lower()


def test_a_lost_session_read_says_nothing_was_launched(server: _FakeServer) -> None:
    """A dropped connection before the launch is a plain retry, not "may be running"."""
    server.snapshot.mock(side_effect=httpx.ReadTimeout("timed out"))

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert "before anything was launched; try again" in result.output

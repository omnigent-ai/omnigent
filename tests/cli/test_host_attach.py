"""Tests for ``omnigent host attach``: run a hostless session on a host."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx
from click.testing import CliRunner

from omnigent.cli import cli
from omnigent.host.identity import load_host_identity_if_present as _real_identity_loader

_BASE = "http://localhost:6767"
_THIS_HOST = "0123456789abcdef0123456789abcdef"
_OTHER_HOST = "host_other"
_SESSION = "conv_abc123"


@dataclass
class _FakeServer:
    router: respx.MockRouter
    rebind: respx.Route

    def launch(self, host_id: str, response: httpx.Response) -> respx.Route:
        return self.router.post(f"{_BASE}/v1/hosts/{host_id}/runners").mock(return_value=response)

    def runner_status(self, runner_id: str, body: dict) -> respx.Route:
        return self.router.get(f"{_BASE}/v1/runners/{runner_id}/status").mock(
            return_value=httpx.Response(200, json=body)
        )

    def launched(self, host_id: str, runner_id: str) -> respx.Route:
        """A launch on *host_id* whose runner comes online."""
        self.runner_status(runner_id, {"online": True})
        return self.launch(
            host_id, httpx.Response(200, json={"runner_id": runner_id, "status": "launching"})
        )


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_FakeServer]:
    """Run against a fake server, with this machine registered as a host."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    # A fixed token, so building the request auth never reads this machine's logins.
    monkeypatch.setenv("OMNIGENT_REMOTE_AUTH_TOKEN", "test-token")
    # The CLI conftest hides this machine's identity; use the real lookup over env inputs.
    monkeypatch.setattr(
        "omnigent.host.identity.load_host_identity_if_present", _real_identity_loader
    )
    monkeypatch.setenv("OMNIGENT_HOST_ID", _THIS_HOST)
    monkeypatch.setenv("OMNIGENT_HOST_NAME", "here")
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda *a, **k: {})
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{_BASE}/v1/sessions/{_SESSION}").mock(
            return_value=httpx.Response(200, json={"id": _SESSION, "runner_id": None})
        )
        rebind = router.patch(f"{_BASE}/v1/sessions/{_SESSION}").mock(
            return_value=httpx.Response(200, json={"id": _SESSION})
        )
        yield _FakeServer(router, rebind)


def _invoke(*args: str):
    return CliRunner().invoke(cli, ["host", "attach", *args, "--server", _BASE])


def _sent_workspace(route: respx.Route) -> str:
    return json.loads(route.calls.last.request.read())["workspace"]


@pytest.mark.parametrize(("workspace", "under_home"), [(".", ""), ("~/proj", "proj")])
def test_attaches_to_this_machines_host_by_default(
    server: _FakeServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    workspace: str,
    under_home: str,
) -> None:
    """The session runs on this machine's host, in the workspace resolved here."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    launch = server.launched(_THIS_HOST, "runner_1")

    result = _invoke(_SESSION, "--workspace", workspace)

    assert result.exit_code == 0, result.output
    assert result.output == f"Runner runner_1 is running session {_SESSION}.\n"
    assert _sent_workspace(launch) == str((tmp_path / under_home).resolve())
    # The session is re-bound to the runner that came online.
    assert json.loads(server.rebind.calls.last.request.read()) == {"runner_id": "runner_1"}


@pytest.mark.parametrize("workspace", ["/srv/proj", "C:\\work"])
def test_attaches_to_a_named_host(server: _FakeServer, workspace: str) -> None:
    """--host launches on that host, with its absolute workspace sent unchanged."""
    launch = server.launched(_OTHER_HOST, "runner_2")

    result = _invoke(_SESSION, "--workspace", workspace, "--host", _OTHER_HOST)

    assert result.exit_code == 0, result.output
    assert launch.call_count == 1
    assert _sent_workspace(launch) == workspace


def test_fails_when_this_machine_is_not_a_host(
    server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without --host or a host identity, nothing is sent and the fix is named."""
    # An empty config home and no identity env vars: a machine that never ran `host`.
    monkeypatch.delenv("OMNIGENT_HOST_ID", raising=False)
    monkeypatch.delenv("OMNIGENT_HOST_NAME", raising=False)

    result = _invoke(_SESSION, "--workspace", "/srv/proj")

    assert result.exit_code != 0
    assert "not a host" in result.output
    assert "--host" in result.output
    assert not server.router.calls


@pytest.mark.parametrize("workspace", ["~/proj", "C:work"])
def test_a_named_host_needs_an_absolute_workspace(server: _FakeServer, workspace: str) -> None:
    """A path that only this machine could resolve is refused before any request."""
    result = _invoke(_SESSION, "--workspace", workspace, "--host", _OTHER_HOST)

    assert result.exit_code == 2
    assert "absolute path" in result.output
    assert not server.router.calls


def test_server_errors_are_passed_through(server: _FakeServer) -> None:
    """The server's refusal reaches the user with its status and message."""
    server.launch(
        _OTHER_HOST, httpx.Response(400, json={"detail": "Session already has a runner"})
    )

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert "(400): Session already has a runner" in result.output


def test_a_runner_that_dies_on_startup_is_reported(server: _FakeServer) -> None:
    """A launched runner whose process exits is an error, not "running"."""
    server.launch(
        _OTHER_HOST, httpx.Response(200, json={"runner_id": "runner_3", "status": "launching"})
    )
    server.runner_status("runner_3", {"online": False, "error": "exit code 127: claude not found"})

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert "failed to start: exit code 127: claude not found" in result.output
    assert "is running session" not in result.output


def test_an_offline_host_is_retried_then_reported(
    server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host that never reconnects is retried, then fails with the server's message."""
    sleeps: list[float] = []

    async def _no_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("omnigent.host.daemon_launch.asyncio", SimpleNamespace(sleep=_no_sleep))
    launch = server.launch(_OTHER_HOST, httpx.Response(409, json={"detail": "Host is offline"}))

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert "Host is offline" in result.output
    assert sleeps, "a 409 'Host is offline' should be retried"
    assert launch.call_count == len(sleeps) + 1


def test_a_lost_response_says_the_launch_may_have_happened(server: _FakeServer) -> None:
    """A timeout after the request was sent is not reported as an unreachable server."""
    server.launch(_OTHER_HOST, httpx.Response(200)).mock(
        side_effect=httpx.ReadTimeout("timed out")
    )

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert "may already be running" in result.output
    assert "Couldn't reach" not in result.output


def test_a_wrong_replica_launch_is_resent_unkeyed(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a host-sharded server, a keyed launch that misses is retried without the key."""
    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER

    mount = "https://ws.example.com/api/2.0/omnigent"
    monkeypatch.setenv("OMNIGENT_REMOTE_AUTH_TOKEN", "test-token")
    keys: list[str | None] = []

    def _launch(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get(OMNIGENT_SLICE_KEY_HEADER))
        if len(keys) == 1:
            return httpx.Response(400, json={"error": {"code": "wrong_replica"}})
        return httpx.Response(200, json={"runner_id": "runner_5", "status": "launching"})

    with respx.mock(assert_all_called=False) as router:
        router.get(f"{mount}/v1/sessions/{_SESSION}").mock(
            return_value=httpx.Response(200, json={"id": _SESSION, "runner_id": None})
        )
        router.post(f"{mount}/v1/hosts/{_OTHER_HOST}/runners").mock(side_effect=_launch)
        router.get(f"{mount}/v1/runners/runner_5/status").mock(
            return_value=httpx.Response(200, json={"online": True})
        )
        router.patch(f"{mount}/v1/sessions/{_SESSION}").mock(
            return_value=httpx.Response(200, json={"id": _SESSION})
        )
        result = CliRunner().invoke(
            cli,
            [
                "host",
                "attach",
                _SESSION,
                "--workspace",
                "/srv/proj",
                "--host",
                _OTHER_HOST,
                "--server",
                mount,
            ],
        )

    assert result.exit_code == 0, result.output
    assert "Runner runner_5 is running session" in result.output
    assert keys == [_OTHER_HOST, None]


def test_an_unreachable_server_is_reported(server: _FakeServer) -> None:
    """No answer from the server is a plain error, not a traceback."""
    server.router.get(f"{_BASE}/v1/sessions/{_SESSION}").mock(
        side_effect=httpx.ConnectError("refused")
    )

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert "Couldn't reach a server" in result.output


def test_a_remote_runner_that_never_connects_points_at_that_host(
    server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The timeout names the other host's logs, not this machine's log directory."""
    monkeypatch.setattr("omnigent.native.native_terminal.DAEMON_RUNNER_ONLINE_TIMEOUT_S", 0.0)
    server.launch(
        _OTHER_HOST, httpx.Response(200, json={"runner_id": "runner_4", "status": "launching"})
    )

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert "did not connect" in result.output
    assert "Check the runner logs on that host." in result.output

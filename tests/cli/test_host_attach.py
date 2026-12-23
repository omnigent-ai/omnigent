"""Tests for ``omnigent host attach``: run a hostless session on a host."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx
from click.testing import CliRunner

from omnigent.cli import cli

_BASE = "http://localhost:6767"
_THIS_HOST = "host_here"
_OTHER_HOST = "host_other"
_SESSION = "conv_abc123"


@dataclass
class _FakeServer:
    router: respx.MockRouter

    def snapshot(self, body: dict) -> respx.Route:
        return self.router.get(f"{_BASE}/v1/sessions/{_SESSION}").mock(
            return_value=httpx.Response(200, json=body)
        )

    def launch(self, host_id: str, response: httpx.Response) -> respx.Route:
        return self.router.post(f"{_BASE}/v1/hosts/{host_id}/runners").mock(return_value=response)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[_FakeServer]:
    """Run against a fake server, with this machine registered as a host."""
    monkeypatch.setattr("omnigent.cli._load_effective_config", dict)
    monkeypatch.setattr("omnigent.cli._resolve_host_server", lambda server: _BASE)
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda *a, **k: {})
    monkeypatch.setattr(
        "omnigent.host.identity.load_host_identity_if_present",
        lambda *a, **k: SimpleNamespace(host_id=_THIS_HOST, name="here"),
    )
    with respx.mock(assert_all_called=False) as router:
        fake = _FakeServer(router)
        fake.snapshot({"id": _SESSION, "runner_id": None, "host_id": None})
        yield fake


def _invoke(*args: str):
    return CliRunner().invoke(cli, ["host", "attach", *args])


def test_attaches_to_this_machines_host_by_default(server: _FakeServer, tmp_path: Path) -> None:
    """The session is launched on this machine's host in the resolved workspace."""
    launch = server.launch(
        _THIS_HOST, httpx.Response(200, json={"runner_id": "runner_1", "status": "launching"})
    )

    result = _invoke(_SESSION, "--workspace", str(tmp_path))

    assert result.exit_code == 0, result.output
    assert result.output == f"Runner runner_1 is running session {_SESSION}.\n"
    assert launch.calls.last.request.read() == (
        b'{"session_id":"conv_abc123","workspace":"' + str(tmp_path.resolve()).encode() + b'"}'
    )


def test_attaches_to_a_named_host(server: _FakeServer) -> None:
    """--host launches on that host, not this machine's."""
    launch = server.launch(
        _OTHER_HOST, httpx.Response(200, json={"runner_id": "runner_2", "status": "launching"})
    )

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 0, result.output
    assert launch.call_count == 1
    assert b'"workspace":"/srv/proj"' in launch.calls.last.request.read()


def test_fails_when_this_machine_is_not_a_host(
    server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without --host or a host identity, nothing is sent and the fix is named."""
    monkeypatch.setattr(
        "omnigent.host.identity.load_host_identity_if_present", lambda *a, **k: None
    )

    result = _invoke(_SESSION, "--workspace", "/srv/proj")

    assert result.exit_code != 0
    assert "not a host" in result.output
    assert "--host" in result.output
    assert not server.router.calls


def test_a_named_host_needs_an_absolute_workspace(server: _FakeServer) -> None:
    """A relative path cannot be resolved on another machine."""
    result = _invoke(_SESSION, "--workspace", "proj", "--host", _OTHER_HOST)

    assert result.exit_code == 2
    assert "absolute path" in result.output
    assert not server.router.calls


def test_workspace_is_required(server: _FakeServer) -> None:
    """The command refuses to guess a directory."""
    result = _invoke(_SESSION)

    assert result.exit_code == 2
    assert "--workspace" in result.output


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (400, "Session already has a runner"),
        (403, "You do not own this session"),
        (404, "Host not found"),
        (400, "Workspace does not exist on host"),
    ],
)
def test_server_errors_are_passed_through(server: _FakeServer, status: int, detail: str) -> None:
    """The server's refusal reaches the user with its status and message."""
    server.launch(_OTHER_HOST, httpx.Response(status, json={"detail": detail}))

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert f"({status}): {detail}" in result.output


def test_an_offline_host_is_retried_then_reported(
    server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host that never reconnects fails with the server's message."""
    sleeps: list[float] = []

    async def _no_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("omnigent.host.daemon_launch.asyncio", SimpleNamespace(sleep=_no_sleep))
    launch = server.launch(_OTHER_HOST, httpx.Response(409, json={"detail": "Host is offline"}))

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert "Host is offline" in result.output
    assert launch.call_count == len(sleeps) + 1


def test_an_unreachable_server_is_reported(server: _FakeServer) -> None:
    """No answer from the server is a plain error, not a traceback."""
    server.router.get(f"{_BASE}/v1/sessions/{_SESSION}").mock(
        side_effect=httpx.ConnectError("refused")
    )

    result = _invoke(_SESSION, "--workspace", "/srv/proj", "--host", _OTHER_HOST)

    assert result.exit_code == 1
    assert "Couldn't reach a server" in result.output

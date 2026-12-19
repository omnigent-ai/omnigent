"""Tests for ``omnigent github``: sending the user's own GitHub token to the server."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import httpx
import pytest
from click.testing import CliRunner

import omnigent.github_connect_commands as commands

_SERVER = "https://omnigent.example.com"


@dataclass
class FakeServer:
    """The GitHub connection routes answered in memory."""

    import_enabled: bool = True
    requests: list[httpx.Request] = field(default_factory=list)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> FakeServer:
    """Answer the GitHub connection routes in memory and record each request."""
    fake = FakeServer()

    def handler(request: httpx.Request) -> httpx.Response:
        fake.requests.append(request)
        assert request.headers["authorization"] == "Bearer omnigent-login"
        path = request.url.path
        if path.endswith("/token"):
            if not fake.import_enabled:
                return httpx.Response(404, json={"detail": "Not Found"})
            token = json.loads(request.content)["token"]
            if token == "gho_noscope":
                return httpx.Response(400, json={"detail": "The token needs the 'repo' scope"})
            source = "gh_cli" if token.startswith("gho_") else "pat"
            return httpx.Response(200, json={"login": "octocat", "source": source})
        if path.endswith("/status"):
            return httpx.Response(
                200, json={"connected": True, "login": "octocat", "source": "pat"}
            )
        return httpx.Response(200, json={"disconnected": True})

    async def bearer(server_url: str) -> tuple[str, str]:
        assert server_url == _SERVER
        return server_url, "omnigent-login"

    def client(base_url: str, *, bearer_token: str, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {bearer_token}"},
            transport=httpx.MockTransport(handler),
        )

    monkeypatch.setattr(commands, "server_bearer", bearer)
    monkeypatch.setattr(commands, "open_server_client", client)
    return fake


def _run(*args: str, stdin: str | None = None) -> object:
    return CliRunner().invoke(commands.github, ["--server", _SERVER, *args], input=stdin)


def test_connect_sends_gh_login(server: FakeServer, monkeypatch) -> None:
    hosts: list[str | None] = []

    def fake_gh_login(host: str) -> str:
        hosts.append(host)
        return "gho_fromgh"

    monkeypatch.setattr(commands, "_read_gh_login", fake_gh_login)
    result = _run("connect")
    assert result.exit_code == 0, result.output
    assert "Connected as octocat (GitHub CLI login)." in result.output
    assert hosts == ["github.com"]
    assert json.loads(server.requests[0].content) == {"token": "gho_fromgh"}
    assert "gho_fromgh" not in result.output


def test_connect_with_token_reads_stdin(server: FakeServer, monkeypatch) -> None:
    monkeypatch.setattr(commands, "_read_gh_login", lambda host: pytest.fail())
    result = _run("connect", "--with-token", stdin="github_pat_abc\n")
    assert result.exit_code == 0, result.output
    assert "(personal access token)" in result.output
    assert json.loads(server.requests[0].content) == {"token": "github_pat_abc"}


def test_connect_without_gh_login_explains(server: FakeServer, monkeypatch) -> None:
    monkeypatch.setattr(commands, "_read_gh_login", lambda host: None)
    result = _run("connect")
    assert result.exit_code != 0
    assert "gh auth login" in result.output
    assert server.requests == []


@pytest.mark.parametrize(
    ("import_enabled", "token", "message"),
    [
        (False, "gho_ok", "OMNIGENT_GITHUB_USER_TOKENS=1"),
        (True, "gho_noscope", "'repo' scope"),
    ],
)
def test_connect_reports_server_refusal(
    server: FakeServer, import_enabled: bool, token: str, message: str
) -> None:
    server.import_enabled = import_enabled
    result = _run("connect", "--with-token", stdin=token)
    assert result.exit_code != 0
    assert message in result.output


@pytest.mark.parametrize("args", [["connect", "--with-token"], ["status"], ["disconnect"]])
def test_server_option_after_subcommand(server: FakeServer, args: list[str]) -> None:
    result = CliRunner().invoke(commands.github, [*args, "--server", _SERVER], input="gho_ok")
    assert result.exit_code == 0, result.output
    assert len(server.requests) == 1


def test_subcommand_server_option_wins(server: FakeServer) -> None:
    result = CliRunner().invoke(
        commands.github, ["--server", "https://other.example.com", "status", "--server", _SERVER]
    )
    assert result.exit_code == 0, result.output
    assert len(server.requests) == 1


def test_status_and_disconnect(server: FakeServer) -> None:
    status = _run("status")
    assert status.exit_code == 0, status.output
    assert "Connected as octocat (personal access token)." in status.output
    disconnect = _run("disconnect")
    assert disconnect.exit_code == 0, disconnect.output
    assert "Disconnected." in disconnect.output
    assert [request.method for request in server.requests] == ["GET", "POST"]

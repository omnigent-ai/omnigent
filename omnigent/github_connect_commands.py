"""``omnigent github``: connect the signed-in user's GitHub account with their own token.

For servers where no GitHub App can be installed and the operator has set
``OMNIGENT_GITHUB_USER_TOKENS``. ``connect`` sends the user's ``gh`` CLI login,
or a personal access token read from stdin, to the server under their Omnigent
login; the server then hands it to that user's managed sandboxes. See
``docs/GITHUB_USER_TOKENS.md``.
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import click

from omnigent.cli_auth import open_server_client
from omnigent.configuration_commands import (
    ServerCommandGroup,
    selected_server_url,
    server_bearer,
)

_ROUTE = "/v1/connections/github"
# The server checks tokens against api.github.com, so only github.com logins apply.
_GITHUB_HOST = "github.com"
_SOURCE_LABELS = {
    "app": "GitHub App",
    "gh_cli": "GitHub CLI login",
    "pat": "personal access token",
}


async def _call(server: str, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    """Send one request to the GitHub connection routes as the signed-in user."""
    api_base, bearer = await server_bearer(server)
    async with open_server_client(api_base, bearer_token=bearer, timeout=30) as client:
        response = await client.request(method, f"{_ROUTE}{path}", **kwargs)
    if response.status_code == 404:
        raise ValueError(
            "This server doesn't accept GitHub tokens. Its operator can turn this on "
            "with OMNIGENT_GITHUB_USER_TOKENS=1."
        )
    if response.status_code == 400:
        raise ValueError(str(response.json().get("detail") or "GitHub refused the token"))
    response.raise_for_status()
    return response.json()


def _describe(body: dict[str, Any]) -> str:
    """One line naming the connected login and how it was connected."""
    source = _SOURCE_LABELS.get(str(body.get("source")), "GitHub")
    return f"Connected as {body.get('login')} ({source})."


def _read_gh_login(host: str) -> str | None:
    """The ``gh`` CLI's stored token for ``host``, or None when not logged in."""
    from omnigent.onboarding.copilot_auth import gh_cli_github_token

    return gh_cli_github_token(host)


def _token_from_gh() -> str:
    """The ``gh`` CLI's token for github.com, or a usage error naming the fix."""
    token = _read_gh_login(_GITHUB_HOST)
    if token is None:
        raise ValueError(
            "No GitHub CLI login found. Run `gh auth login`, or pass a personal "
            "access token with --with-token."
        )
    return token


# Accepted before or after the subcommand; the subcommand's value wins.
_server_option = click.option(
    "--server", help="Server API URL; defaults to your configured server."
)


def _target(group_server: str | None, server: str | None) -> str:
    """The server to call: the subcommand's ``--server``, else the group's, else configured."""
    return selected_server_url(server or group_server)


@click.group("github", cls=ServerCommandGroup)
@_server_option
@click.pass_context
def github(ctx: click.Context, server: str | None) -> None:
    """Connect your GitHub account to the server with your own token."""
    ctx.obj = server


@github.command("connect")
@click.option(
    "--with-token",
    is_flag=True,
    help="Read a personal access token from stdin instead of using your gh login.",
)
@_server_option
@click.pass_obj
def connect(group_server: str | None, with_token: bool, server: str | None) -> None:
    """Send your gh login (or a token on stdin) to the server as your GitHub account."""
    target = _target(group_server, server)
    token = sys.stdin.read().strip() if with_token else _token_from_gh()
    if not token:
        raise ValueError("No token on stdin.")
    body = asyncio.run(_call(target, "POST", "/token", json={"token": token}))
    click.echo(_describe(body))


@github.command("status")
@_server_option
@click.pass_obj
def status(group_server: str | None, server: str | None) -> None:
    """Show which GitHub account the server holds for you."""
    body = asyncio.run(_call(_target(group_server, server), "GET", "/status"))
    click.echo(_describe(body) if body.get("connected") else "Not connected.")


@github.command("disconnect")
@_server_option
@click.pass_obj
def disconnect(group_server: str | None, server: str | None) -> None:
    """Remove your GitHub account from the server."""
    body = asyncio.run(_call(_target(group_server, server), "POST", "/disconnect"))
    click.echo("Disconnected." if body.get("disconnected") else "Not connected.")

"""E2E: a machine client files a Factory ticket and comments on it, and reaches nothing else.

A relay that turns another system's events into Factory work authenticates with the
``client_credentials`` grant. Its token carries ``scope``, so the auth layer confines it to
the delegated allowlist plus three exact Factory intake routes.

This boots a real ``omnigent server`` in accounts mode on SQLite with the factory on and
one machine client configured. The admin creates a project, turns Factory on and shares it
with the machine principal as Editor. The relay then mints a token at ``/oauth/token`` and,
with it alone, reads the project, files a ticket and comments on it. The ticket's requester
is the machine principal. The same token gets 401 on neighbouring project routes.
"""

from __future__ import annotations

import secrets
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.server.device_grant_store import hash_secret
from tests._helpers.live_server import isolated_local_server

pytestmark = [
    pytest.mark.min_server_version("0.27.0"),
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX server process"),
]

_REPO = Path(__file__).resolve().parents[2]
_COOKIE_SECRET = "ab" * 32
_ADMIN = {"username": "admin", "password": "admin-password-1234"}
_CLIENT_ID = "intake-relay"
_MACHINE_SUB = "intake-relay-bot"


def _ok(response: httpx.Response) -> Any:
    assert response.status_code in (200, 201), (response.request.url, response.text)
    return response.json()


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[str, str]]:
    """Yield the server URL and the machine client's raw secret."""
    client_secret = secrets.token_urlsafe(32)
    with isolated_local_server(
        tmp_path / "server",
        env={
            "OMNIGENT_FEATURES": "factory",
            "OMNIGENT_AUTH_PROVIDER": "accounts",
            "OMNIGENT_LOCAL_SINGLE_USER": None,
            "OMNIGENT_ACCOUNTS_BASE_URL": "http://127.0.0.1",
            "OMNIGENT_ACCOUNTS_COOKIE_SECRET": _COOKIE_SECRET,
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME": _ADMIN["username"],
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD": _ADMIN["password"],
            "OMNIGENT_ADMIN_CREDENTIALS_PATH": str(tmp_path / "admin-creds"),
            "OMNIGENT_MACHINE_CLIENT_ID": _CLIENT_ID,
            "OMNIGENT_MACHINE_CLIENT_SECRET_HASH": hash_secret(
                client_secret, bytes.fromhex(_COOKIE_SECRET)
            ),
            "OMNIGENT_MACHINE_SUB": _MACHINE_SUB,
        },
        cwd=_REPO,
    ) as base_url:
        yield base_url, client_secret


def test_machine_token_files_and_comments_on_a_ticket_only(
    server: tuple[str, str],
) -> None:
    base_url, client_secret = server
    with httpx.Client(base_url=base_url, timeout=60, trust_env=False) as admin:
        token = _ok(admin.post("/auth/login", json=_ADMIN))["token"]
        admin.headers["Authorization"] = f"Bearer {token}"
        project_id = _ok(
            admin.post(
                "/v1/projects",
                # A managed project provisions its own workspace, so it needs no host.
                # Filing and commenting launch nothing.
                json={
                    "name": "Intake",
                    "factory_enabled": True,
                    "config": {"host_type": "managed"},
                },
            )
        )["id"]
        _ok(admin.put(f"/v1/projects/{project_id}/factory", json={"enabled": True}))
        _ok(
            admin.put(
                f"/v1/projects/{project_id}/factory/shares/{_MACHINE_SUB}",
                json={"level": "editor"},
            )
        )

    with httpx.Client(base_url=base_url, timeout=60, trust_env=False) as relay:
        minted = _ok(
            relay.post(
                "/oauth/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": _CLIENT_ID,
                    "client_secret": client_secret,
                },
            )
        )
        relay.headers["Authorization"] = f"Bearer {minted['access_token']}"

        project = f"/v1/projects/{project_id}"
        assert _ok(relay.get(project))["id"] == project_id
        ticket = _ok(
            relay.post(
                f"{project}/tickets",
                json={
                    "title": "Pipeline failed on the default branch",
                    "labels": [{"key": "source-author", "value": "alice"}],
                },
            )
        )
        assert ticket["requested_by"] == _MACHINE_SUB
        assert {"key": "source-author", "value": "alice"} in ticket["labels"]
        _ok(relay.post(f"{project}/tickets/{ticket['id']}/comments", json={"text": "Still red."}))

        # Write bodies are valid, so a refusal comes from auth and not from validation.
        for method, path, body in [
            ("GET", "/v1/projects", None),
            ("GET", f"{project}/tickets", None),
            ("GET", f"{project}/tickets/{ticket['id']}", None),
            ("PATCH", project, {"name": "Renamed by the relay"}),
            ("DELETE", project, None),
            ("GET", f"{project}/factory/shares", None),
            ("PUT", f"{project}/factory/shares/{_MACHINE_SUB}", {"level": "manager"}),
        ]:
            response = relay.request(method, path, json=body)
            assert response.status_code == 401, (method, path, response.text)

    # The relay's ticket and comment are real: the admin sees both.
    with httpx.Client(base_url=base_url, timeout=60, trust_env=False) as admin:
        admin.headers["Authorization"] = f"Bearer {token}"
        shown = _ok(admin.get(f"/v1/projects/{project_id}/tickets/{ticket['id']}"))
        assert shown["requested_by"] == _MACHINE_SUB
        events = _ok(admin.get(f"/v1/projects/{project_id}/tickets/{ticket['id']}/events"))
        assert [(event["kind"], event["user_id"]) for event in events["data"]] == [
            ("created", _MACHINE_SUB),
            ("comment", _MACHINE_SUB),
        ]
        assert events["data"][1]["payload"]["text"] == "Still red."
        assert _ok(admin.get(f"/v1/projects/{project_id}"))["name"] == "Intake"

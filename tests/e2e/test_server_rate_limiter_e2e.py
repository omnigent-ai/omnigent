"""Real HTTP device grants keep their admission ceiling and OAuth responses."""

from pathlib import Path

import httpx

from omnigent.server.routes.device_auth import _AUTHORIZE_RATE_MAX
from tests._helpers.live_server import isolated_local_server


def test_device_authorization_rate_limit_over_http(tmp_path: Path) -> None:
    with isolated_local_server(
        tmp_path / "server",
        env={
            "OMNIGENT_AUTH_PROVIDER": "accounts",
            "OMNIGENT_LOCAL_SINGLE_USER": None,
            "OMNIGENT_ACCOUNTS_BASE_URL": "http://127.0.0.1",
            "OMNIGENT_ACCOUNTS_COOKIE_SECRET": "ab" * 32,
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME": "admin",
            "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD": "test-password-only",
            "OMNIGENT_ACCOUNTS_AUTO_OPEN": "0",
            "OMNIGENT_ADMIN_CREDENTIALS_PATH": str(tmp_path / "admin-credentials"),
            "OMNIGENT_DEVICE_GRANT_ENABLED": "1",
        },
    ) as base_url:
        with httpx.Client(base_url=base_url, timeout=30, trust_env=False) as client:
            codes = set()
            for _ in range(_AUTHORIZE_RATE_MAX):
                response = client.post("/oauth/device/authorize", json={"client_id": "cli"})
                assert response.status_code == 200, response.text
                assert response.headers["cache-control"] == "no-store"
                assert response.headers["pragma"] == "no-cache"
                body = response.json()
                assert body["user_code"]
                assert "access_token" not in body
                codes.add(body["device_code"])
            assert len(codes) == _AUTHORIZE_RATE_MAX

            for _ in range(8):
                response = client.post("/oauth/device/authorize", json={"client_id": "cli"})
                assert response.status_code == 429, response.text
                assert response.json() == {"error": "slow_down"}
                assert response.headers["cache-control"] == "no-store"
                assert response.headers["pragma"] == "no-cache"

            response = client.post(
                "/oauth/token",
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": next(iter(codes)),
                    "client_id": "cli",
                },
            )
            assert response.status_code == 400, response.text
            assert response.json() == {"error": "authorization_pending"}
            assert client.get("/health").status_code == 200

"""Connection status reads metadata without fetching encrypted credentials."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
from sqlalchemy import insert

from omnigent.db.db_models import SqlConnection
from omnigent.db.utils import get_or_create_engine
from tests._helpers.live_server import isolated_local_server
from tests._helpers.otlp import OtlpTraceCollector


def test_connection_status_reads_metadata_and_preserves_disconnect(tmp_path: Path) -> None:
    server_root = tmp_path / "server"
    owner = {"X-Forwarded-Email": "owner@example.test"}
    observer = {"X-Forwarded-Email": "observer@example.test"}
    with (
        OtlpTraceCollector() as collector,
        isolated_local_server(
            server_root,
            env={
                **collector.exporter_env(),
                "OMNIGENT_CREDENTIAL_KMS_KEY_ID": "alias/test-connections",
                "OMNIGENT_GITHUB_APP_CLIENT_ID": "test-client",
                "OMNIGENT_GITHUB_APP_CLIENT_SECRET": "test-only-value",
                "OMNIGENT_GITHUB_APP_REDIRECT_URI": "https://example.test/callback",
            },
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=30) as client,
    ):
        engine = get_or_create_engine(f"sqlite:///{server_root / 'chat.db'}")
        # Status must not decrypt credentials, so no external key service is needed.
        with engine.begin() as connection:
            connection.execute(
                insert(SqlConnection),
                [
                    {
                        "workspace_id": 0,
                        "user_id": user_id,
                        "provider": "github",
                        "account_id": "",
                        "secret_enc": "synthetic-ciphertext-" * 2000,
                        "metadata_json": json.dumps(
                            {"github_login": login, "github_user_id": 123, "scopes": "repo"}
                        ),
                        "created_at": 123,
                        "updated_at": 456,
                    }
                    for user_id, login in (
                        (owner["X-Forwarded-Email"], "owner"),
                        (observer["X-Forwarded-Email"], "observer"),
                    )
                ],
            )

        response, spans = collector.traced_request(
            client,
            "GET",
            "/v1/connections/github/status",
            headers=owner,
            route_span="GET /v1/connections/github/status",
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "enabled": True,
            "connected": True,
            "connected_at": 123,
            "login": "owner",
            "scopes": "repo",
            "install_url": None,
            "app_connect": True,
            "token_import": False,
            "source": "app",
        }
        statements = [
            statement
            for span in spans
            if "FROM connections" in (statement := span["attributes"].get("db.statement", ""))
        ]
        disconnected = client.post("/v1/connections/github/disconnect", headers=owner)
        assert disconnected.status_code == 200, disconnected.text
        assert disconnected.json() == {"disconnected": True}
        owner_status = client.get("/v1/connections/github/status", headers=owner)
        assert owner_status.status_code == 200, owner_status.text
        assert owner_status.json()["connected"] is False
        observer_status = client.get("/v1/connections/github/status", headers=observer)
        assert observer_status.status_code == 200, observer_status.text
        assert observer_status.json()["login"] == "observer"
        assert observer_status.json()["connected"] is True

    assert len(statements) == 1, statements
    assert "secret_enc" not in statements[0], statements

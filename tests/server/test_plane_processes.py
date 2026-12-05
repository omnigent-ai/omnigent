"""Guard cross-process plane isolation and writes that an in-process app test cannot see."""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

import httpx
import psutil

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    _mock_llm_server_process,
    configure_mock_llm,
    poll_session_until_terminal,
    send_user_message_to_session,
)

_REPO = Path(__file__).resolve().parents[2]
_RECORD_SQL = """
import os
from pathlib import Path
from sqlalchemy import Engine
from tests._helpers.statements import recorded_statements
from omnigent.cli import main

with recorded_statements(engines=[Engine], path=Path(os.environ["PLANE_SQL_RECORD"])):
    main()
"""


def test_two_process_planes_share_data_without_sharing_routes_or_workers(
    tmp_path: Path, db_uri: str
) -> None:
    # Real processes guard cold-start caches and worker side effects hidden by injected stores.
    SqlAlchemyConversationStore(db_uri)  # Prepare schemas as a combined server would.
    sql_record = tmp_path / "project-sql.json"
    harness_root = tmp_path / "project-harnesses"
    mock_root = tmp_path / "mock"
    mock_root.mkdir()
    base_env = {key: value for key, value in os.environ.items() if key in {"PATH", "LANG"}}
    server_env = {"OMNIGENT_FEATURES": "factory", "OMNIGENT_RUNNER_ZYGOTE": "0"}
    with (
        contextmanager(_mock_llm_server_process)(mock_root) as mock_url,
        server_runner(
            tmp_path / "session",
            database_uri=db_uri,
            server_cwd=_REPO,
            server_env=server_env,
            base_env=base_env,
            server_args=["--plane", "session", "--no-open"],
        ) as session,
        httpx.Client(
            base_url=session.base_url,
            headers={
                "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
                "x-omnigent-background-session-titles": "off",
            },
            timeout=30,
            trust_env=False,
        ) as client,
    ):
        created = client.post("/v1/projects", json={"name": "Plane smoke"})
        created.raise_for_status()
        factory_path = f"/v1/projects/{created.json()['id']}/factory"
        enabled = client.put(factory_path, json={"enabled": True})
        enabled.raise_for_status()
        expected_settings = enabled.json()

        with server_runner(
            tmp_path / "project",
            database_uri=db_uri,
            server_cwd=_REPO,
            server_bootstrap=_RECORD_SQL,
            server_env={
                **server_env,
                "PLANE_SQL_RECORD": str(sql_record),
                "OMNIGENT_HARNESS_TMP_PARENT": str(harness_root),
            },
            base_env=base_env,
            server_args=["--plane", "project", "--no-open"],
        ) as project:
            assert session.server is not None and project.server is not None
            assert session.server.pid != project.server.pid
            with httpx.Client(base_url=project.base_url, timeout=30, trust_env=False) as reader:
                settings = reader.get(factory_path)
                settings.raise_for_status()
                assert settings.json() == expected_settings
                for method, path, body, status in (
                    ("GET", "/v1/sessions", None, 404),
                    ("POST", "/v1/projects", {"name": "Wrong plane"}, 404),
                    ("PUT", factory_path, {"enabled": False}, 405),
                ):
                    denied = reader.request(method, path, json=body)
                    assert denied.status_code == status, denied.text
                assert client.get(factory_path).status_code == 404

                session.start_runner(cwd=_REPO, env={"OMNIGENT_RUNNER_ZYGOTE": "0"})
                model = "plane-smoke-model"
                answer = "Both plane processes are serving their own routes."
                configure_mock_llm(mock_url, [{"text": answer}], key=model)
                bundle = bundle_files(
                    {
                        "smoke.yaml": json.dumps(
                            {
                                "name": "plane-smoke",
                                "prompt": "Reply to the user.",
                                "executor": {
                                    "harness": "openai-agents",
                                    "model": model,
                                    "auth": {
                                        "type": "api_key",
                                        "api_key": "mock-key",
                                        "base_url": f"{mock_url}/v1",
                                    },
                                },
                            }
                        ).encode()
                    }
                )
                conversation = post_session_bundle(client.post, "/v1/sessions", bundle)
                conversation.raise_for_status()
                session_id = conversation.json()["session_id"]
                bind_session_runner(client.patch, session.base_url, session_id, session.runner_id)
                response_id = send_user_message_to_session(
                    client, session_id=session_id, content="Check the session plane."
                )
                result = poll_session_until_terminal(
                    client, session_id=session_id, response_id=response_id, timeout=90
                )
                assert result["status"] == "completed", result
                assert answer in json.dumps(result["output"]), result
                assert reader.get(f"/v1/sessions/{session_id}").status_code == 404
                assert not list(harness_root.glob("ap-*"))
                assert psutil.Process(project.server.pid).children(recursive=True) == []
                assert project.server.poll() is None

        statements = [json.loads(line) for line in sql_record.read_text().splitlines()]
        assert statements, "The recorder must observe the project's real database reads"
        writes = [
            statement
            for statement in statements
            if re.match(
                r"\s*(CREATE|ALTER|DROP|INSERT|UPDATE|DELETE|REPLACE|TRUNCATE)\b",
                re.sub(r"/\*.*?\*/", "", statement, flags=re.DOTALL),
                flags=re.IGNORECASE,
            )
        ]
        assert writes == [], writes


def test_plane_selection_cannot_leak_through_the_environment() -> None:
    # A repository-wide guard catches a new read outside the CLI diff under review.
    assert all(
        "OMNIGENT_PLANE" not in path.read_text() for path in (_REPO / "omnigent").rglob("*.py")
    )

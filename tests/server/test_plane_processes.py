"""Guard cross-process plane isolation and writes that an in-process app test cannot see."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path

import httpx
import psutil
import pytest

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests._helpers.statements import is_write_statement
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


@pytest.mark.parametrize(
    "supervised",
    [False, pytest.param(True, marks=pytest.mark.posix_only)],
    ids=["explicit-planes", "supervised-pair"],
)
def test_two_process_planes_share_data_without_sharing_routes_or_workers(
    tmp_path: Path, db_uri: str, supervised: bool
) -> None:
    # Real processes guard cold-start caches and worker side effects hidden by injected stores.
    SqlAlchemyConversationStore(db_uri)  # Prepare schemas as a combined server would.
    sql_record = tmp_path / "project-sql.json"
    harness_root = tmp_path / "project-harnesses"
    mock_root = tmp_path / "mock"
    mock_root.mkdir()
    base_env = {key: value for key, value in os.environ.items() if key in {"PATH", "LANG"}}
    server_env = {"OMNIGENT_FEATURES": "factory", "OMNIGENT_RUNNER_ZYGOTE": "0"}
    from tempfile import TemporaryDirectory

    with (
        TemporaryDirectory(prefix="plane-smoke-") as pair_data,
        contextmanager(_mock_llm_server_process)(mock_root) as mock_url,
        server_runner(
            Path(pair_data) / "session",
            database_uri=db_uri,
            server_cwd=_REPO,
            server_env=server_env,
            base_env=base_env,
            server_args=(["--plane", "session"] if not supervised else ["--two-process"])
            + ["--no-open"],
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
                public_settings = client.get(factory_path)
                assert public_settings.status_code == (200 if supervised else 404)
                if supervised:
                    assert public_settings.json() == expected_settings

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
        writes = [statement for statement in statements if is_write_statement(statement)]
        assert writes == [], writes


@pytest.mark.posix_only
def test_supervised_pair_lifecycle(tmp_path: Path) -> None:
    # Only a real process journey exposes daemon reuse, stale sockets and parent death together.
    import signal
    import stat
    import subprocess
    import sys
    from tempfile import TemporaryDirectory

    from tests._helpers.polling import poll_until

    with TemporaryDirectory(prefix="plane-pair-") as directory:
        root = Path(directory)
        record_path = root / "plane-pair.json"
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(_REPO),
            "OMNIGENT_SERVER_TWO_PROCESS": "1",
            "OMNIGENT_DATA_DIR": directory,
            "OMNIGENT_CONFIG_HOME": str(root / "config"),
            "OMNIGENT_AUTH_ENABLED": "0",
            "OMNIGENT_RUNNER_ZYGOTE": "0",
            "OMNIGENT_FEATURES": "factory",
        }
        plain_command = [sys.executable, "-m", "omnigent.cli", "server", "--no-open"]
        command = [*plain_command, "--two-process"]
        parents = []
        foreground = None

        def read_record():
            try:
                value = json.loads(record_path.read_text())
                return value if value.get("ready") else None
            except (OSError, ValueError):
                return None

        def background():
            result = subprocess.run(
                [*command, "--background"],
                env=env,
                cwd=_REPO,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            poll_until(read_record, timeout_s=90, interval_s=0.1)
            return read_record()

        def gone(pid):
            try:
                return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
            except psutil.NoSuchProcess:
                return True

        try:
            for case in (
                "inherited-variable",
                "first-start",
                "background",
                "reuse",
                "crash-recovery",
            ):
                if case == "inherited-variable":
                    from tests._helpers.live_server import find_free_port

                    port = find_free_port()
                    with (tmp_path / "plain.log").open("w") as log:
                        foreground = subprocess.Popen(
                            [*plain_command, "--port", str(port)],
                            env=env,
                            cwd=_REPO,
                            stdout=log,
                            stderr=log,
                        )

                    def plain_ready(port: int = port):
                        try:
                            return (
                                httpx.get(
                                    f"http://127.0.0.1:{port}/health", timeout=1, trust_env=False
                                ).status_code
                                == 200
                            )
                        except httpx.HTTPError:
                            return False

                    poll_until(plain_ready, timeout_s=90, interval_s=0.1)
                    assert not record_path.exists()
                    assert psutil.Process(foreground.pid).children(recursive=True) == []
                    foreground.terminate()
                    foreground.wait(timeout=30)
                    continue
                if case == "first-start":
                    log = (tmp_path / "pair.log").open("w")
                    foreground = subprocess.Popen(
                        [*command, "--port", "0"], env=env, cwd=_REPO, stdout=log, stderr=log
                    )
                    log.close()
                    poll_until(read_record, timeout_s=90, interval_s=0.1)
                    record = read_record()
                elif case == "background":
                    foreground.terminate()
                    foreground.wait(timeout=30)
                    record = background()
                elif case == "reuse":
                    before = record["parent"]
                    record = background()
                    assert record["parent"] == before
                    reused = subprocess.run(
                        command, env=env, cwd=_REPO, capture_output=True, text=True, timeout=30
                    )
                    assert reused.returncode == 0 and "reusing" in reused.stdout, reused.stderr
                    adopted = subprocess.run(
                        [*plain_command, "--background"],
                        env=env,
                        cwd=_REPO,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    assert adopted.returncode == 0, adopted.stdout + adopted.stderr
                    assert read_record()["parent"] == before
                else:
                    old_parent = record["parent"]["pid"]
                    os.kill(old_parent, signal.SIGKILL)
                    poll_until(lambda pid=old_parent: gone(pid), timeout_s=10, interval_s=0.1)
                    record = background()
                    assert record["parent"]["pid"] != old_parent
                parents.append(record["parent"]["pid"])
                assert len(record["children"]) == 2
                child_envs = [psutil.Process(item["pid"]).environ() for item in record["children"]]
                for item in record["children"]:
                    assert "--two-process" not in psutil.Process(item["pid"]).cmdline()
                assert (
                    child_envs[0]["OMNIGENT_PLANE_TOKEN"] == child_envs[1]["OMNIGENT_PLANE_TOKEN"]
                )
                assert len(bytes.fromhex(child_envs[0]["OMNIGENT_PLANE_TOKEN"])) == 32
                assert (
                    child_envs[0]["OMNIGENT_RUNNER_TUNNEL_TOKEN"]
                    == child_envs[1]["OMNIGENT_RUNNER_TUNNEL_TOKEN"]
                )
                for name in ("plane-session.sock", "plane-project.sock"):
                    assert stat.S_IMODE((root / name).stat().st_mode) == 0o600
                with httpx.Client(base_url=record["url"], trust_env=False) as client:
                    assert client.get("/health").status_code == 200
                    assert (
                        client.post("/internal/v1/sessions/missing/turns", json={}).status_code
                        == 404
                    )
                transport = httpx.HTTPTransport(uds=str(root / "plane-session.sock"))
                with httpx.Client(transport=transport, base_url="http://session-plane") as client:
                    for headers in ({}, {"X-Omnigent-Plane-Token": "wrong"}):
                        assert (
                            client.post(
                                "/internal/v1/sessions/missing/turns", json={}, headers=headers
                            ).status_code
                            == 401
                        )
            project_pid, session_pid = [item["pid"] for item in record["children"]]
            with httpx.Client(base_url=record["url"], trust_env=False, timeout=10) as client:
                created = client.post("/v1/projects", json={"name": "Forwarded project"})
                created.raise_for_status()
                path = f"/v1/projects/{created.json()['id']}/factory"
                enabled = client.put(path, json={"enabled": True})
                enabled.raise_for_status()
                assert client.get(path + "?probe=raw%2Fquery").json() == enabled.json()
                with httpx.Client(
                    transport=httpx.HTTPTransport(uds=str(root / "plane-project.sock")),
                    base_url="http://project-plane",
                ) as project_client:
                    assert project_client.get("/v1/projects").status_code == 404
                    assert project_client.put(path, json={"enabled": False}).status_code == 404
                os.kill(project_pid, signal.SIGSTOP)
                try:
                    assert client.get(path).status_code == 503
                    assert client.get("/v1/projects").status_code == 200
                finally:
                    os.kill(project_pid, signal.SIGCONT)
            os.kill(project_pid, signal.SIGTERM)
            poll_until(
                lambda: gone(record["parent"]["pid"]) and gone(session_pid),
                timeout_s=30,
                interval_s=0.1,
            )
        finally:
            for pid in set(parents):
                if not gone(pid):
                    os.kill(pid, signal.SIGTERM)
            if foreground is not None and foreground.poll() is None:
                foreground.terminate()
                foreground.wait(timeout=30)

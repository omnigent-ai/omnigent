"""Guard cross-process plane isolation and writes that an in-process app test cannot see."""

from __future__ import annotations

import json
import os
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

import httpx
import psutil
import pytest
from click import ClickException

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
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP"}
    }
    server_env = {
        "OMNIGENT_FEATURES": "factory",
        "OMNIGENT_RUNNER_ZYGOTE": "0",
        "OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP": "1",
    }
    if supervised:
        observer = tmp_path / "project-observer"
        observer.mkdir()
        (observer / "sitecustomize.py").write_text("""
import os, sys
if "--plane" in sys.argv and sys.argv[sys.argv.index("--plane") + 1] == "project":
    from pathlib import Path
    from sqlalchemy import Engine
    from tests._helpers.statements import recorded_statements
    os.environ["OMNIGENT_HARNESS_TMP_PARENT"] = os.environ["PLANE_PROJECT_HARNESSES"]
    recording = recorded_statements(engines=[Engine], path=Path(os.environ["PLANE_SQL_RECORD"]))
    recording.__enter__()
""")
        server_env.update(
            PYTHONPATH=f"{observer}{os.pathsep}{_REPO}",
            PLANE_SQL_RECORD=str(sql_record),
            PLANE_PROJECT_HARNESSES=str(harness_root),
        )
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

        with ExitStack() as resources:
            assert session.server is not None
            if supervised:
                pair_root = session.server_home / ".omnigent"
                record = json.loads((pair_root / "plane-pair.json").read_text())
                project_pid = record["children"][0]["pid"]
                token = psutil.Process(project_pid).environ()["OMNIGENT_PLANE_TOKEN"]
                reader = resources.enter_context(
                    httpx.Client(
                        transport=httpx.HTTPTransport(uds=str(pair_root / "plane-project.sock")),
                        base_url="http://project-plane",
                        headers={"X-Omnigent-Plane-Token": token},
                        timeout=30,
                        trust_env=False,
                    )
                )
            else:
                project = resources.enter_context(
                    server_runner(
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
                    )
                )
                assert project.server is not None
                project_pid = project.server.pid
                reader = resources.enter_context(
                    httpx.Client(base_url=project.base_url, timeout=30, trust_env=False)
                )
            assert session.server.pid != project_pid
            settings = reader.get(factory_path)
            settings.raise_for_status()
            assert settings.json() == expected_settings
            for method, path, body, status in (
                ("GET", "/v1/sessions", None, 404),
                ("POST", "/v1/projects", {"name": "Wrong plane"}, 404),
                ("PUT", factory_path, {"enabled": False}, 404 if supervised else 405),
            ):
                denied = reader.request(method, path, json=body)
                assert denied.status_code == status, denied.text
            public_settings = client.get(factory_path)
            assert public_settings.status_code == (200 if supervised else 404)
            if supervised:
                assert public_settings.json() == expected_settings

            session.start_runner(
                cwd=_REPO,
                env={
                    "OMNIGENT_RUNNER_ZYGOTE": "0",
                    "OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP": "1",
                },
            )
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
            assert psutil.Process(project_pid).children(recursive=True) == []
            assert psutil.Process(project_pid).is_running()
            assert psutil.Process(project_pid).status() != psutil.STATUS_ZOMBIE

        statements = [json.loads(line) for line in sql_record.read_text().splitlines()]
        assert statements, "The recorder must observe the project's real database reads"
        writes = [statement for statement in statements if is_write_statement(statement)]
        assert writes == [], writes


_PAIR_LAUNCHER = """
import socket, sys
from pathlib import Path
from omnigent.host.local_server import server_config_signature
from omnigent.planes.supervisor import PairLease, run_pair

root = Path(sys.argv[1])
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    with PairLease(root, server_config_signature(two_process=True)) as lease:
        run_pair(lease, arguments=["--port", str(port)], host="127.0.0.1",
                 port=port, listener=listener, canonical=False)
"""


@pytest.mark.posix_only
@pytest.mark.parametrize(
    "case",
    [
        "session-crash",
        "project-crash",
        "session-kill",
        "project-kill",
        "session-startup",
        "project-startup",
        "supervisor-stop",
        "same-settings",
        "unrelated-settings",
        "auth-settings",
    ],
)
def test_pair_process_outcomes(tmp_path: Path, case: str) -> None:
    # Real exits guard status propagation, sibling reaping and reuse across process boundaries.
    import signal
    import subprocess
    import sys
    from tempfile import TemporaryDirectory

    from tests._helpers.live_server import terminate_process
    from tests._helpers.polling import poll_until

    # The executable boundary serves only health; the real supervisor owns every child and FD.
    with TemporaryDirectory(prefix="pair-grid-") as directory:
        root = Path(directory)
        observer = root / "observer"
        observer.mkdir()
        (observer / "sitecustomize.py").write_text("""
import json, os, signal, socket, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
if "--plane" in sys.argv:
    from omnigent.planes.supervisor import _identity
    plane = sys.argv[sys.argv.index("--plane") + 1]
    root = Path(os.environ["OMNIGENT_DATA_DIR"])
    identity_file = root / (plane + ".identity.tmp")
    identity_file.write_text(json.dumps(_identity(os.getpid())))
    identity_file.replace(root / (plane + ".identity.json"))
    def stop(*_):
        (root / (plane + ".stopped")).touch()
        os._exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGUSR1, lambda *_: os._exit(7))
    if os.environ["PAIR_GRID_CASE"] == plane + "-startup":
        os._exit(7)
    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(
                401
                if plane == "project" and not self.headers.get("X-Omnigent-Plane-Token")
                else 200
            )
            self.end_headers()
        def log_message(self, *_):
            pass
    if plane == "project":
        class UnixHTTPServer(HTTPServer):
            address_family = socket.AF_UNIX
        server = UnixHTTPServer(os.environ["OMNIGENT_PLANE_PROJECT_SOCKET"], Health)
    else:
        server = HTTPServer(("127.0.0.1", 0), Health, bind_and_activate=False)
        server.socket.close()
        server.socket = socket.socket(fileno=int(os.environ["OMNIGENT_PLANE_PUBLIC_FD"]))
    server.serve_forever(poll_interval=0.05)
""")
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": f"{observer}{os.pathsep}{_REPO}",
            "OMNIGENT_DATA_DIR": directory,
            "OMNIGENT_CONFIG_HOME": str(root / "config"),
            "OMNIGENT_AUTH_ENABLED": "0",
            "OMNIGENT_PLANE_LOCAL_PAIR": "1",
            "OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP": "1",
            "PAIR_GRID_CASE": case,
        }
        children = []
        with (tmp_path / "supervisor.log").open("w+") as log:
            parent = subprocess.Popen(
                [sys.executable, "-c", _PAIR_LAUNCHER, directory],
                cwd=_REPO,
                env=env,
                stdout=log,
                stderr=log,
            )
            try:
                record_path = root / "plane-pair.json"

                def capture_children():
                    for identity in root.glob("*.identity.json"):
                        child = json.loads(identity.read_text())
                        if child not in children:
                            children.append(child)

                def ready():
                    if record_path.exists():
                        record = json.loads(record_path.read_text())
                        children[:] = record["children"]
                        return record if record.get("ready") else None
                    return None

                if case.endswith("startup"):
                    parent.wait(timeout=20)
                    # A startup failure may remove the pair record before it can be observed.
                    capture_children()
                    assert len(children) == (1 if case == "project-startup" else 2)
                else:
                    poll_until(
                        lambda: ready() or parent.poll() is not None, timeout_s=20, interval_s=0.05
                    )
                    record = ready()
                    log.flush()
                    log.seek(0)
                    assert record, log.read()
                    if case.endswith("settings"):
                        probe = """
import json, sys
from pathlib import Path
from omnigent.host.local_server import server_config_signature
from omnigent.planes.supervisor import adoptable
print(json.dumps([server_config_signature(), adoptable(Path(sys.argv[1]))]))
"""

                        def reuse(environment):
                            result = subprocess.run(
                                [sys.executable, "-c", probe, directory],
                                cwd=_REPO,
                                env=environment,
                                capture_output=True,
                                text=True,
                                timeout=20,
                                check=True,
                            )
                            return json.loads(result.stdout)

                        original, url = reuse(env)
                        assert url == record["url"]
                        changed = dict(env)
                        if case == "unrelated-settings":
                            changed["OMNIGENT_ARTIFACT_LOCATION"] = str(root / "artifacts")
                        elif case == "auth-settings":
                            changed["OMNIGENT_AUTH_ENABLED"] = "1"
                        signature, reused_url = reuse(changed)
                        same = case != "auth-settings"
                        assert (signature == original) is same
                        assert reused_url == (url if same else None)
                        assert parent.poll() is None
                        assert json.loads(record_path.read_text())["parent"] == record["parent"]
                    if case.endswith(("crash", "kill")):
                        index = 0 if case.startswith("project") else 1
                        outcome_signal = (
                            signal.SIGKILL if case.endswith("kill") else signal.SIGUSR1
                        )
                        os.kill(children[index]["pid"], outcome_signal)
                    else:
                        parent.terminate()
                    parent.wait(timeout=20)
                log.seek(0)
                expected = (
                    -signal.SIGKILL
                    if case.endswith("kill")
                    else 7
                    if case.endswith(("crash", "startup"))
                    else 0
                )
                assert parent.returncode == expected, log.read()
                from omnigent.planes.supervisor import _process

                assert all(_process(child) is None for child in children)
                assert not record_path.exists()
                if case.endswith(("crash", "kill")):
                    sibling = "session" if case.startswith("project") else "project"
                    assert (root / (sibling + ".stopped")).exists()
                elif case == "session-startup":
                    assert (root / "project.stopped").exists()
                elif not case.endswith("startup"):
                    assert all(
                        (root / (plane + ".stopped")).exists() for plane in ("project", "session")
                    )
            finally:
                terminate_process(parent)
                from omnigent.planes.supervisor import _process

                capture_children()
                for child in children:
                    process = _process(child)
                    if process is not None:
                        process.kill()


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
        observer = root / "observer"
        observer.mkdir()
        reports = root / "environment-reports"
        reports.mkdir()
        # Observe a real subprocess from inside each plane, without changing server code.
        (observer / "sitecustomize.py").write_text("""
import os, subprocess, sys, threading, time
from pathlib import Path
if "--plane" in sys.argv:
    def capture():
        names = ("OMNIGENT_PLANE_TOKEN", "OMNIGENT_PLANE_INTERNAL_SOCKET",
                 "OMNIGENT_PLANE_PROJECT_SOCKET")
        deadline = time.monotonic() + 30
        while any(name in os.environ for name in names) and time.monotonic() < deadline:
            time.sleep(0.05)
        probe = "import json, os; print(json.dumps([k for k in os.environ if k in "
        probe += repr(names) + "]))"
        result = subprocess.run([sys.executable, "-S", "-c", probe],
            capture_output=True, text=True, check=True, timeout=10)
        report = Path(os.environ["PLANE_ENV_REPORT_DIR"]) / f"{os.getpid()}.json"
        report.write_text(result.stdout)
    threading.Thread(target=capture, name="plane-environment-probe", daemon=True).start()
""")
        record_path = root / "plane-pair.json"
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": f"{observer}{os.pathsep}{_REPO}",
            "PLANE_ENV_REPORT_DIR": str(reports),
            "OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP": os.environ.get(
                "OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP", "1"
            ),
            "OMNIGENT_SERVER_TWO_PROCESS": "1",
            "OMNIGENT_DATA_DIR": directory,
            "OMNIGENT_CONFIG_HOME": str(root / "config"),
            "OMNIGENT_AUTH_ENABLED": "0",
            "OMNIGENT_RUNNER_ZYGOTE": "0",
            "OMNIGENT_FEATURES": "factory",
        }
        plain_command = [sys.executable, "-m", "omnigent.cli", "server", "--no-open"]
        command = [*plain_command, "--two-process"]
        owned = {}
        foreground = None

        def remember_record():
            try:
                value = json.loads(record_path.read_text())
            except (OSError, ValueError):
                return
            for entry in [value.get("parent", {}), *value.get("children", [])]:
                if entry.get("started") is not None:
                    owned[(entry["pid"], entry["started"])] = entry

        def cleanup():
            from omnigent.planes.supervisor import _identity, _process

            remember_record()
            # A failed background command can detach before writing any record.
            for process in psutil.process_iter():
                try:
                    if process.environ().get("OMNIGENT_DATA_DIR") == directory:
                        entry = _identity(process.pid)
                        owned[(entry["pid"], entry["started"])] = entry
                except (psutil.Error, ClickException):
                    continue
            processes = [p for entry in owned.values() if (p := _process(entry)) is not None]
            for process in processes:
                with suppress(psutil.NoSuchProcess):
                    process.terminate()
            psutil.wait_procs(processes, timeout=20)
            for entry in owned.values():
                process = _process(entry)
                if process is not None:
                    with suppress(psutil.NoSuchProcess):
                        process.kill()
            psutil.wait_procs(processes, timeout=5)
            if foreground is not None:
                foreground.wait(timeout=5)
            assert not [entry["pid"] for entry in owned.values() if _process(entry)], (
                "owned plane process survived test cleanup"
            )

        def read_record():
            try:
                value = json.loads(record_path.read_text())
                return value if value.get("ready") else None
            except (OSError, ValueError):
                return None

        def background():
            try:
                result = subprocess.run(
                    [*command, "--background"],
                    env=env,
                    cwd=_REPO,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
            finally:
                # Take ownership even if readiness, the launcher, or a later assertion fails.
                remember_record()
            assert result.returncode == 0, result.stdout + result.stderr
            poll_until(read_record, timeout_s=90, interval_s=0.1)
            remember_record()
            return read_record()

        def gone(pid):
            try:
                return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
            except psutil.NoSuchProcess:
                return True

        def remote_runner(url):
            from websockets.sync.client import connect

            from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
            from omnigent.runner.transports.ws_tunnel.frames import HelloFrame, encode_frame

            token = "remote-token-bound-runner"
            runner_id = token_bound_runner_id(token)
            with connect(
                url.replace("http://", "ws://") + f"/v1/runners/{runner_id}/tunnel",
                origin=OMNIGENT_INTERNAL_WS_ORIGIN,
                additional_headers={
                    RUNNER_TUNNEL_TOKEN_HEADER: token,
                    "X-Forwarded-For": "10.24.0.1",
                },
            ) as tunnel:
                tunnel.send(
                    encode_frame(HelloFrame(runner_version="test", frame_protocol_version=1))
                )

                def registered():
                    assert tunnel.close_code is None, (
                        f"remote runner closed: {tunnel.close_code} {tunnel.close_reason}"
                    )
                    response = httpx.get(url + "/v1/runners", trust_env=False)
                    response.raise_for_status()
                    return any(row["runner_id"] == runner_id for row in response.json()["data"])

                poll_until(registered, timeout_s=15, interval_s=0.1)

        try:
            for case in (
                "inherited-variable",
                "inherited-transport",
                "first-start",
                "remote-runner",
                "descendant-environment",
                "inherited-listener-reuse",
                "hostname-alias",
                "background",
                "reuse",
                "crash-recovery",
            ):
                if case in {"inherited-variable", "inherited-transport"}:
                    from tests._helpers.live_server import find_free_port

                    port = find_free_port()
                    standalone_env = dict(env)
                    standalone_args = [*plain_command, "--port", str(port)]
                    if case == "inherited-transport":
                        standalone_args += ["--plane", "session"]
                        standalone_env.update(
                            {
                                "OMNIGENT_PLANE_TOKEN": "inherited-private-token",
                                "OMNIGENT_PLANE_INTERNAL_SOCKET": str(
                                    root / "unexpected-session.sock"
                                ),
                                "OMNIGENT_PLANE_PROJECT_SOCKET": str(
                                    root / "unexpected-project.sock"
                                ),
                            }
                        )
                    with (tmp_path / "plain.log").open("w") as log:
                        foreground = subprocess.Popen(
                            standalone_args,
                            env=standalone_env,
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
                    if case == "inherited-transport":
                        with httpx.Client(
                            transport=httpx.HTTPTransport(
                                uds=str(root / "unexpected-session.sock")
                            ),
                            base_url="http://session-plane",
                        ) as private:
                            with pytest.raises(httpx.ConnectError):
                                private.post(
                                    "/internal/v1/sessions/missing/turns",
                                    json={},
                                    headers={"X-Omnigent-Plane-Token": "inherited-private-token"},
                                )
                        assert not (root / "unexpected-session.sock").exists()
                        assert (
                            httpx.post(
                                f"http://127.0.0.1:{port}/internal/v1/sessions/missing/turns",
                                json={},
                                headers={"X-Omnigent-Plane-Token": "inherited-private-token"},
                                trust_env=False,
                            ).status_code
                            == 404
                        )
                    else:
                        remote_runner(f"http://127.0.0.1:{port}")
                    assert psutil.Process(foreground.pid).children(recursive=True) == []
                    foreground.terminate()
                    foreground.wait(timeout=30)
                    continue
                if case == "first-start":
                    log = (tmp_path / "pair.log").open("w")
                    foreground = subprocess.Popen(
                        [*command, "--host", "localhost"],
                        env=env,
                        cwd=_REPO,
                        stdout=log,
                        stderr=log,
                    )
                    log.close()
                    poll_until(read_record, timeout_s=90, interval_s=0.1)
                    record = read_record()
                    repeated = subprocess.run(
                        [*command, "--host", "localhost"],
                        env=env,
                        cwd=_REPO,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    assert repeated.returncode == 0 and "reusing" in repeated.stdout, (
                        repeated.stderr
                    )
                elif case == "inherited-listener-reuse":
                    import socket

                    results = []
                    with socket.socket() as other_listener:
                        other_listener.bind(("127.0.0.1", 0))
                        other_listener.listen()
                        for descriptor, inherited in (
                            (-1, ()),
                            (other_listener.fileno(), (other_listener.fileno(),)),
                        ):
                            result = subprocess.run(
                                [*command, "--listen-fd", str(descriptor)],
                                env=env,
                                cwd=_REPO,
                                pass_fds=inherited,
                                capture_output=True,
                                text=True,
                                timeout=30,
                            )
                            results.append((result.returncode, result.stdout, result.stderr))
                    assert all(code != 0 for code, _, _ in results), results
                    assert read_record()["parent"] == record["parent"]
                    continue
                elif case == "hostname-alias":
                    before = record["parent"]
                    assert record["url"].startswith("http://localhost:")
                    adopted = subprocess.run(
                        [*plain_command, "--background"],
                        env=env,
                        cwd=_REPO,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    assert adopted.returncode == 0, adopted.stdout + adopted.stderr
                    assert not gone(before["pid"]), "Hostname alias replaced a healthy pair"
                    assert read_record()["parent"] == before
                    continue
                elif case == "background":
                    foreground.terminate()
                    foreground.wait(timeout=30)
                    env["OMNIGENT_RUNNER_TUNNEL_TOKEN"] = "configured-local-runner-token"
                    record = background()
                elif case == "remote-runner":
                    assert "OMNIGENT_RUNNER_TUNNEL_TOKEN" not in env
                    remote_runner(record["url"])
                    continue
                elif case == "descendant-environment":
                    for child in record["children"]:
                        report = reports / f"{child['pid']}.json"
                        poll_until(report.exists, timeout_s=45, interval_s=0.1)
                        assert json.loads(report.read_text()) == [], (
                            "descendant inherited private plane transport"
                        )
                    continue
                elif case == "reuse":
                    before = record["parent"]
                    record = background()
                    assert record["parent"] == before
                    equivalent = subprocess.run(
                        [arg for arg in command if arg != "--no-open"],
                        env=env,
                        cwd=_REPO,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    assert equivalent.returncode == 0 and "reusing" in equivalent.stdout, (
                        equivalent.stderr
                    )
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
                    previous_children = record["children"]
                    old_parent = record["parent"]["pid"]
                    os.kill(old_parent, signal.SIGKILL)
                    poll_until(lambda pid=old_parent: gone(pid), timeout_s=10, interval_s=0.1)
                    record = background()
                    assert record["parent"]["pid"] != old_parent
                    from omnigent.planes.supervisor import _process

                    assert all(_process(child) is None for child in previous_children), (
                        "Crash recovery leaked the previous generation before cleanup"
                    )
                remember_record()
                assert len(record["children"]) == 2
                child_envs = [psutil.Process(item["pid"]).environ() for item in record["children"]]
                for item in record["children"]:
                    assert "--two-process" not in psutil.Process(item["pid"]).cmdline()
                assert (
                    child_envs[0]["OMNIGENT_PLANE_TOKEN"] == child_envs[1]["OMNIGENT_PLANE_TOKEN"]
                )
                assert len(bytes.fromhex(child_envs[0]["OMNIGENT_PLANE_TOKEN"])) == 32
                assert child_envs[0].get("OMNIGENT_RUNNER_TUNNEL_TOKEN") == child_envs[1].get(
                    "OMNIGENT_RUNNER_TUNNEL_TOKEN"
                )
                if "OMNIGENT_RUNNER_TUNNEL_TOKEN" in env:
                    assert (
                        child_envs[0]["OMNIGENT_RUNNER_TUNNEL_TOKEN"]
                        == env["OMNIGENT_RUNNER_TUNNEL_TOKEN"]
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
                assert client.get(path).json() == enabled.json()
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
                    # A live PID is insufficient: a hung project plane must prevent reuse.
                    refused = subprocess.run(
                        command, env=env, cwd=_REPO, capture_output=True, text=True, timeout=30
                    )
                    assert refused.returncode != 0 and "reusing" not in refused.stdout, (
                        refused.stdout + refused.stderr
                    )
                    adoption = subprocess.run(
                        [
                            sys.executable,
                            "-c",
                            "import sys; from pathlib import Path; "
                            "from omnigent.planes.supervisor import adoptable; "
                            "assert adoptable(Path(sys.argv[1])) is None",
                            str(root),
                        ],
                        env=env,
                        cwd=_REPO,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    assert adoption.returncode == 0, adoption.stdout + adoption.stderr
                finally:
                    os.kill(project_pid, signal.SIGCONT)
            os.kill(project_pid, signal.SIGTERM)
            poll_until(
                lambda: gone(record["parent"]["pid"]) and gone(session_pid),
                timeout_s=30,
                interval_s=0.1,
            )
            record = background()
            remember_record()
            project_pid, session_pid = [item["pid"] for item in record["children"]]
            os.kill(project_pid, signal.SIGSTOP)
            (root / "local_server.pid").unlink()
            try:
                stopped = subprocess.Popen(
                    [*plain_command, "stop"],
                    env=env,
                    cwd=_REPO,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    poll_until(
                        lambda: (
                            record_path.exists()
                            and json.loads(record_path.read_text()).get("stopping")
                        ),
                        timeout_s=10,
                        interval_s=0.1,
                    )
                    for retry in (command, [*command, "--background"]):
                        refused = subprocess.run(
                            retry, env=env, cwd=_REPO, capture_output=True, text=True, timeout=10
                        )
                        assert refused.returncode != 0 and "stopping" in refused.stderr, (
                            refused.stderr
                        )
                finally:
                    stopped_out, stopped_error = stopped.communicate(timeout=30)
                assert stopped.returncode == 0, stopped_out + stopped_error
                poll_until(
                    lambda: gone(project_pid) and gone(session_pid), timeout_s=2, interval_s=0.1
                )
            finally:
                if not gone(project_pid):
                    os.kill(project_pid, signal.SIGCONT)
                    os.kill(project_pid, signal.SIGKILL)
                if not gone(session_pid):
                    os.kill(session_pid, signal.SIGKILL)
        finally:
            cleanup()

"""The real sandbox CLI ships built wheels through the native SDK's HTTP upload."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest


@pytest.mark.databricks
def test_databricks_sandbox_create_uploads_real_wheels(tmp_path: Path) -> None:
    uploads: list[tuple[str, bytes]] = []
    authorization_headers: list[str | None] = []
    sandbox_ids: list[str] = []
    exec_commands: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def respond(self, body: dict[str, object], status: int = 200) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            if self.path.startswith("/api/2.0/sandboxes/"):
                authorization_headers.append(self.headers.get("Authorization"))
                self.respond({"status": {"state": "SANDBOX_STATE_RUNNING"}})
            elif self.path.startswith("/api/2.0/sandboxes"):
                authorization_headers.append(self.headers.get("Authorization"))
                self.respond({"sandboxes": []})
            else:
                self.respond({}, status=404)

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            authorization_headers.append(self.headers.get("Authorization"))
            parsed = urlparse(self.path)
            if parsed.path == "/api/2.0/sandboxes":
                sandbox_ids.append(parse_qs(parsed.query)["sandbox_id"][0])
                self.respond({"status": {"state": "SANDBOX_STATE_RUNNING"}})
            elif parsed.path.startswith("/api/2.0/sandbox-exec/sandboxes/"):
                exec_commands.append(body["args"][1])
                self.respond(
                    {"status": "EXECUTE_COMMAND_STATUS_COMPLETED", "exit_code": 0, "stdout": ""}
                )
            else:
                self.respond({}, status=404)

        def do_PUT(self) -> None:
            authorization_headers.append(self.headers.get("Authorization"))
            contents = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            uploads.append((self.path, contents))
            self.respond({}, status=201)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server_url = f"http://127.0.0.1:{server.server_port}"
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith("DATABRICKS_")
    }
    environment.update(
        DATABRICKS_HOST=server_url,
        DATABRICKS_TOKEN="test-token",
        DATABRICKS_AUTH_TYPE="pat",
        DATABRICKS_CONFIG_FILE=str(tmp_path / "databrickscfg"),
        OMNIGENT_DATA_DIR=str(tmp_path / "data"),
    )
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "omnigent",
                "sandbox",
                "create",
                "--provider",
                "databricks",
                "--server",
                server_url,
            ],
            cwd=Path(__file__).resolve().parents[2],
            env=environment,
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Sandbox ready." in result.stdout
    (sandbox_id,) = sandbox_ids
    ((upload_path, contents),) = uploads
    parsed_upload = urlparse(upload_path)
    assert parsed_upload.path == f"/api/2.0/sandbox-files/sandboxes/{sandbox_id}/content"
    assert parse_qs(parsed_upload.query) == {"path": ["/tmp/oa-wheels.tgz"]}
    assert authorization_headers and set(authorization_headers) == {"Bearer test-token"}
    assert any("uv tool install --force" in command for command in exec_commands)
    with tarfile.open(fileobj=io.BytesIO(contents), mode="r:gz") as archive:
        wheels = archive.getnames()
    assert len(wheels) == 3
    assert all(filename.endswith(".whl") for filename in wheels)

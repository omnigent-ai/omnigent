"""E2E: a failed Changes read must say why, in the runner's or host's error, the logs and
the server's 502 diagnostic, and that diagnostic must join its HTTP request.

``GET /v1/sessions/{id}/resources/environments/{env}/changes`` answers 502 when git can't
list the workspace. Before this, nothing said which of the observed fast failures it was:

* the runner's ``git_status_failed`` carried only a free-text message, which can name a
  repository, so it couldn't be logged or counted;
* a read served by the session's host while its runner was offline turned the host's
  failure into a 502 and logged nothing on the server;
* the server's "Runner resource read failed" row carried the embedding platform's request
  id rather than the HTTP request's, so it could not be joined to its request.

Journey, through the real product: a real ``omnigent server`` subprocess, a real host
daemon (``omnigent.host._daemon_entry``) that launches each session's real runner, and the
real debug-log sink of all three processes posting to a local endpoint that implements
the ZeroBus ingest contract. Each case builds the observed workspace on disk and reads
its Changes:

1. a non-git folder holding 33 repositories (over the 32-repository limit): ``repo_limit``;
2. a repository whose HEAD commit object is missing (``fatal: bad object HEAD``): ``bad_object``;
3. a non-git folder with more entries than repository discovery reads: ``discovery_limit``;
4. a non-git folder holding repositories, read through the host after the session's
   runner is killed with the host still connected: the host's reader can't read several
   repositories without the runner, ``runner_required``.

Every read stays a 502: this changes diagnostics only, never the status.

Deployment condition reproduced (not a fault): a managed deployment's logging filter
stamps its own request id on every log record as ``record.request_id``, which the
debug-log sink prefers over the server's. The server here runs with a log-record factory
that does the same, with a fresh UUID per record, as such a platform would.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from omnigent.process_logging import PROCESS_LOG_FILE_ENV_VAR
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.compat import (
    COMPAT_RUNNER_VERSION_ENV,
    COMPAT_SERVER_VERSION_ENV,
    compat_runner_python,
    compat_server_python,
    meets_min_runner_version,
    meets_min_server_version,
)
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bundle_files, post_session_bundle

_MIN_VERSION = "0.27.0"

pytestmark = [
    pytest.mark.min_server_version(_MIN_VERSION),
    pytest.mark.min_runner_version(_MIN_VERSION),
]

_ROW_TIMEOUT_S = 45.0
_RUNNER_TIMEOUT_S = 60.0
_HEADERS = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# The embedding platform's logging, as a managed deployment's filter does: every record
# carries the platform's own request id.
_PLATFORM_REQUEST_ID_BOOTSTRAP = """
import logging
import uuid

_make_record = logging.getLogRecordFactory()


def _platform_record(*args, **kwargs):
    record = _make_record(*args, **kwargs)
    record.request_id = str(uuid.uuid4())
    return record


logging.setLogRecordFactory(_platform_record)

from omnigent.cli import main

main()
"""

# Git for the fixtures: no user or system config or hooks.
_GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "e2e",
    "GIT_AUTHOR_EMAIL": "e2e@example.com",
    "GIT_COMMITTER_NAME": "e2e",
    "GIT_COMMITTER_EMAIL": "e2e@example.com",
}


class _ZeroBusCapture:
    """Local HTTP endpoint implementing the ZeroBus ingest contract.

    The real debug-log sink mints a token from ``<workspace_url>/oidc/v1/token`` and POSTs
    row batches to the insert URL; this records every row received.
    """

    def __init__(self) -> None:
        self._rows: list[dict[str, object]] = []
        self._lock = threading.Lock()
        rows, lock = self._rows, self._lock

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.path.endswith("/oidc/v1/token"):
                    payload = json.dumps({"access_token": "e2e-token", "expires_in": 3600})
                elif "/tables/" in self.path:
                    with lock:
                        rows.extend(json.loads(body))
                    payload = "{}"
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = payload.encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args: object) -> None:
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def insert_url(self) -> str:
        return f"{self.base_url}/zerobus/v1/tables/main.omnigent.debug_logs/insert"

    @property
    def sink_env(self) -> dict[str, str]:
        return {
            "OMNIGENT_DEBUG_LOG_CLIENT_ID": "e2e-client",
            "OMNIGENT_DEBUG_LOG_CLIENT_SECRET": "e2e-secret",
            "OMNIGENT_DEBUG_LOG_WORKSPACE_URL": self.base_url,
            "OMNIGENT_DEBUG_LOG_ENDPOINT": self.insert_url,
        }

    def rows(self) -> list[dict[str, object]]:
        with self._lock:
            return list(self._rows)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@dataclass
class _Stack:
    stack: ServerRunner
    capture: _ZeroBusCapture
    client: httpx.Client
    host_log: Path


@pytest.fixture(scope="module")
def changes_stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Stack]:
    """A real server and host daemon, each shipping its logs to the capture endpoint."""
    # The module fixture is set up before the markers' autouse skips run.
    server_version = os.environ.get(COMPAT_SERVER_VERSION_ENV) or "0"
    if compat_server_python() is not None and not meets_min_server_version(
        server_version, _MIN_VERSION
    ):
        pytest.skip(f"pinned server {server_version} predates the Changes failure reasons")
    runner_version = os.environ.get(COMPAT_RUNNER_VERSION_ENV) or "0"
    if compat_runner_python() is not None and not meets_min_runner_version(
        runner_version, _MIN_VERSION
    ):
        pytest.skip(f"pinned runner {runner_version} predates the Changes failure reasons")
    root = tmp_path_factory.mktemp("changes_reason")
    host_log = root / "host-process.log"
    with (
        contextlib.closing(_ZeroBusCapture()) as capture,
        server_runner(
            root / "stack",
            server_bootstrap=_PLATFORM_REQUEST_ID_BOOTSTRAP,
            server_env=capture.sink_env,
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=60.0) as client,
    ):
        # The host launches each session's runner, which inherits the host's sink settings.
        stack.start_host(
            env={
                **capture.sink_env,
                PROCESS_LOG_FILE_ENV_VAR: str(host_log),
                "OPENAI_API_KEY": "unused",
            }
        )
        yield _Stack(stack=stack, capture=capture, client=client, host_log=host_log)
        dump = os.environ.get("T2709_ROWS_DUMP")
        if dump:
            _dump_rows(capture.rows(), Path(dump))


_REPORTED_EVENTS = {
    "runner_resource_read_failed",
    "host_workspace_read_failed",
    "git_status_failed",
    "list_environment_filesystem_changes",
}


def _dump_rows(rows: list[dict[str, object]], path: Path) -> None:
    """Write one sample per (source, event, reason): event name, source and attributes only."""
    samples: dict[tuple[str, str, str], dict[str, object]] = {}
    for row in rows:
        event = str(row.get("event_name"))
        if event not in _REPORTED_EVENTS:
            continue
        attributes = row.get("attributes")
        attributes = attributes if isinstance(attributes, dict) else {}
        key = (str(row.get("source")), event, str(attributes.get("reason")))
        samples.setdefault(
            key,
            {
                "source": row.get("source"),
                "event_name": event,
                "level": row.get("level"),
                "message": row.get("message"),
                "attributes": attributes,
            },
        )
    path.write_text(json.dumps(list(samples.values()), indent=2, sort_keys=True) + "\n")


# ── Workspace fixtures ────────────────────────────────────────────────────────


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        env=_GIT_ENV,
        check=True,
        capture_output=True,
    )


def _repository(path: Path) -> Path:
    """Create a repository at *path* with one commit and one uncommitted change."""
    path.mkdir(parents=True)
    _git("init", "-q", cwd=path)
    (path / "tracked.txt").write_text("one\n")
    _git("add", "tracked.txt", cwd=path)
    _git("commit", "-q", "-m", "init", cwd=path)
    (path / "tracked.txt").write_text("two\n")
    return path


def _repository_without_head_object(path: Path) -> Path:
    """A repository whose HEAD commit object is gone, so ``git status`` says bad object."""
    _repository(path)
    head = (
        subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=path, env=_GIT_ENV, check=True, capture_output=True
        )
        .stdout.decode()
        .strip()
    )
    (path / ".git" / "objects" / head[:2] / head[2:]).unlink()
    return path


# ── Session helpers ───────────────────────────────────────────────────────────


def _launch_session(env: _Stack, workspace: Path, name: str) -> tuple[str, str]:
    """Create a session and have the host launch its runner in *workspace*.

    :returns: ``(session_id, runner_id)`` once the runner is online and bound.
    """
    agent = "\n".join(
        [
            f"name: {name}",
            "description: Fixture agent for the Changes failure-reason e2e.",
            "executor:",
            "  harness: openai-agents",
            "  model: gpt-5.4",
            "prompt: |",
            "  Unused.",
            "os_env:",
            "  type: caller_process",
            "  cwd: .",
            "  sandbox:",
            "    type: none",
            "",
        ]
    ).encode()
    create = post_session_bundle(
        env.client.post,
        "/v1/sessions",
        bundle_files({f"{name}.yaml": agent}),
        filename=f"{name}.tar.gz",
        headers=_HEADERS,
        timeout=30.0,
    )
    create.raise_for_status()
    session_id = str(create.json()["session_id"])
    launch = env.client.post(
        f"/v1/hosts/{env.stack.host_id}/runners",
        json={"session_id": session_id, "workspace": str(workspace)},
        timeout=_RUNNER_TIMEOUT_S,
    )
    assert launch.status_code == 200, launch.text
    runner_id = str(launch.json()["runner_id"])
    deadline = time.monotonic() + _RUNNER_TIMEOUT_S
    while time.monotonic() < deadline:
        status = env.client.get(f"/v1/runners/{runner_id}/status")
        if status.status_code == 200 and status.json().get("online"):
            break
        time.sleep(0.5)
    else:
        raise AssertionError(f"runner never came online\n{env.stack.log_tail()}")
    env.client.patch(
        f"/v1/sessions/{session_id}", json={"runner_id": runner_id}
    ).raise_for_status()
    return session_id, runner_id


def _changes(env: _Stack, session_id: str) -> httpx.Response:
    return env.client.get(
        f"/v1/sessions/{session_id}/resources/environments/default/changes",
        headers=_HEADERS,
    )


def _row(
    env: _Stack,
    event_name: str,
    session_id: str,
    *,
    source: str,
    timeout: float = _ROW_TIMEOUT_S,
) -> dict[str, object]:
    """Wait for the *source* process's *event_name* row for *session_id*."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for row in env.capture.rows():
            if (
                row.get("event_name") == event_name
                and row.get("session_id") == session_id
                and row.get("source") == source
            ):
                return row
        time.sleep(0.5)
    seen = sorted(
        {
            f"{row.get('source')}:{row.get('event_name')}"
            for row in env.capture.rows()
            if row.get("session_id") == session_id
        }
    )
    raise AssertionError(
        f"no {source} {event_name!r} row for the session within {timeout:.0f}s; "
        f"this session's rows: {seen}"
    )


def _attributes(row: dict[str, object]) -> dict[str, object]:
    attributes = row.get("attributes")
    assert isinstance(attributes, dict), row
    return attributes


def _assert_private(row: dict[str, object], *private: str) -> None:
    """The row names no workspace path or repository."""
    text = json.dumps({"message": row.get("message"), "attributes": row.get("attributes")})
    for value in private:
        assert value not in text, f"{value!r} leaked into a diagnostic row: {text}"


def _assert_runner_failure(
    env: _Stack, workspace: Path, name: str, reason: str, *private: str
) -> None:
    """Read Changes with the runner online; the 502's diagnostics name *reason*."""
    session_id, _runner_id = _launch_session(env, workspace, name)
    response = _changes(env, session_id)
    assert response.status_code == 502, response.text
    request_id = response.headers["x-request-id"]

    diagnostic = _row(env, "runner_resource_read_failed", session_id, source="server")
    attributes = _attributes(diagnostic)
    assert attributes.get("http_status") == "500", attributes
    assert attributes.get("runner_error_code") == "git_status_failed", attributes
    assert attributes.get("reason") == reason, (
        f"the server's diagnostic doesn't carry the runner's reason class: {attributes}"
    )
    assert attributes.get("request_id") == request_id, (
        f"the diagnostic's request_id {attributes.get('request_id')!r} isn't the HTTP "
        f"request's {request_id!r}"
    )
    _assert_private(diagnostic, str(workspace), *private)

    audit = [
        row
        for row in env.capture.rows()
        if row.get("event_name") == "list_environment_filesystem_changes"
        and _attributes(row).get("request_id") == request_id
    ]
    assert audit, "the request's audit row carries the same request id"
    # The deployment condition holds: other server rows carry the platform's ids.
    assert any(
        _UUID.fullmatch(str(_attributes(row).get("request_id")))
        for row in env.capture.rows()
        if row.get("source") == "server"
    ), "the server's log records don't carry the platform's request ids"

    runner_row = _row(env, "git_status_failed", session_id, source="runner")
    assert _attributes(runner_row).get("reason") == reason, runner_row
    _assert_private(runner_row, str(workspace), *private)


# ── Cases ─────────────────────────────────────────────────────────────────────


def test_over_32_repositories_reports_repo_limit(changes_stack: _Stack, tmp_path: Path) -> None:
    workspace = tmp_path / "home-with-many-repos"
    names = [f"project-{index:02d}" for index in range(33)]
    for name in names:
        _repository(workspace / name)
    _assert_runner_failure(changes_stack, workspace, "repo-limit", "repo_limit", *names)


def test_missing_head_object_reports_bad_object(changes_stack: _Stack, tmp_path: Path) -> None:
    workspace = _repository_without_head_object(tmp_path / "broken-clone")
    _assert_runner_failure(changes_stack, workspace, "bad-object", "bad_object")


def test_too_many_entries_reports_discovery_limit(changes_stack: _Stack, tmp_path: Path) -> None:
    workspace = tmp_path / "crowded-folder"
    workspace.mkdir()
    # Repository discovery reads at most 65,536 entries of the workspace.
    for index in range(65_537):
        (workspace / f"entry-{index}").touch()
    _assert_runner_failure(changes_stack, workspace, "discovery-limit", "discovery_limit")


def test_host_served_read_while_runner_offline_is_logged_with_reason(
    changes_stack: _Stack, tmp_path: Path
) -> None:
    env = changes_stack
    workspace = tmp_path / "home-offline"
    names = ["service-alpha", "service-beta"]
    for name in names:
        _repository(workspace / name)
    session_id, runner_id = _launch_session(env, workspace, "host-served")

    # Kill the runner, not the host: the read is then served from the host's disk.
    matches = re.findall(
        rf"Launched runner {re.escape(runner_id)} for workspace .*? \(pid=(\d+)\)",
        env.host_log.read_text(),
    )
    assert matches, f"no launch line for the runner in the host log\n{env.stack.log_tail()}"
    os.kill(int(matches[-1]), signal.SIGKILL)
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        status = env.client.get(f"/v1/runners/{runner_id}/status")
        if status.status_code == 200 and not status.json().get("online"):
            break
        time.sleep(0.5)
    else:
        raise AssertionError("the runner stayed online after SIGKILL")
    hosts = env.client.get("/v1/hosts").json().get("hosts", [])
    assert any(h["host_id"] == env.stack.host_id and h["status"] == "online" for h in hosts)

    response = _changes(env, session_id)
    assert response.status_code == 502, response.text
    request_id = response.headers["x-request-id"]

    host_row = _row(env, "git_status_failed", session_id, source="host")
    assert _attributes(host_row).get("reason") == "runner_required", host_row
    _assert_private(host_row, str(workspace), *names)

    diagnostic = _row(env, "host_workspace_read_failed", session_id, source="server")
    attributes = _attributes(diagnostic)
    assert attributes.get("http_status") == "500", attributes
    assert attributes.get("host_error_code") == "git_status_failed", attributes
    assert attributes.get("reason") == "runner_required", attributes
    assert attributes.get("request_id") == request_id, attributes
    _assert_private(diagnostic, str(workspace), *names)

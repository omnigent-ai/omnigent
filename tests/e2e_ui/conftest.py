"""Fixtures for browser-driven e2e tests of the web SPA.

The suite spawns a real ``omnigent server --agent`` subprocess against
``examples/hello_world.yaml`` and drives the rendered SPA with
Playwright. The server is wired to a mock LLM server so the suite
runs deterministically without real credentials. The suite is excluded
from the default ``pytest`` run via ``--ignore=tests/e2e_ui`` in
``pyproject.toml`` and gated to ``workflow_dispatch`` in CI for now.

Local usage::

    # one-time setup
    uv sync --extra all --group test
    uv run --no-sync playwright install --with-deps chromium

    # run against a freshly built SPA + spawned server
    uv run --no-sync pytest tests/e2e_ui -v

    # iterate against an already-running server (dev hosts/ports need opt-in)
    cd web && npm run dev &
    omnigent server --agent examples/hello_world.yaml &
    OMNIGENT_E2E_ALLOW_DEV_BASE_URL=1 \
      uv run --no-sync pytest tests/e2e_ui --ui-base-url http://127.0.0.1:5173

``omnigent server`` is documented at ``omnigent/cli.py:server``:
it spins up uvicorn with the Omnigent app and spawns an out-of-process
runner that reconnects over the WebSocket tunnel. The fixture passes
``--database-uri`` and ``--artifact-location`` pointing at the
pytest tmp dir so the test never touches the user's default
``sqlite:///omnigent.db`` / ``./artifacts``.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import mimetypes
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import traceback
import warnings
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import filelock
import httpx
import pytest
from playwright.sync_api import (
    APIResponse,
    BrowserContext,
    Error,
    Locator,
    Page,
    Route,
    expect,
)

from omnigent.process_logging import PROCESS_LOG_FILE_ENV_VAR, process_log_dir
from tests._helpers.compat import (
    COMPAT_SERVER_VERSION_ENV,
    apply_runner_env,
    apply_server_env,
    compat_runner_cwd,
    compat_server_cwd,
    compat_server_python,
    meets_min_server_version,
    runner_executable,
    server_executable,
)
from tests._helpers.mock_llm import mock_llm_answers, mock_llm_url
from tests._helpers.native_session import create_native_session
from tests._helpers.operator_agents import operator_agent_store, post_operator_session
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests._helpers.workspace_geometry import (
    workspace_bar_needs_collapse as workspace_bar_needs_collapse,
)
from tests.codex_parity.helpers import ev_assistant_message, ev_completed, ev_response_created
from tests.codex_parity.sidecar_harness import (
    CodexResponsesSidecar,
    build_sidecar_bin,
    start_codex_responses_sidecar,
)
from tests.helpers import ui_retry_capture
from tests.helpers import ui_timings as timings
from tests.helpers.ui_configuration import (
    _ALLOW_DEV_BASE_URL_ENV,
    ServerState,
    prepared_repro_environment,
    validate_native_claude_mock_routing,
)
from tests.helpers.ui_configuration import (
    _CLAUDE_MOCK_MODEL as _CLAUDE_MOCK_MODEL,
)
from tests.helpers.ui_configuration import (
    _CODEX_MOCK_MODEL as _CODEX_MOCK_MODEL,
)
from tests.helpers.ui_configuration import (
    pytest_configure as pytest_configure,
)
from tests.helpers.ui_configuration import (
    pytest_unconfigure as pytest_unconfigure,
)
from tests.helpers.ui_configuration import (
    temp_omnigent_mock_config as _temp_omnigent_mock_config,
)
from tests.helpers.ui_server_compat import (
    _enforce_min_server_version as _enforce_min_server_version,
)
from tests.helpers.ui_server_compat import (
    server_version as server_version,
)
from tests.helpers.ui_url_safety import DEV_PORTS

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RECORD_DIR_ENV = "OMNIGENT_E2E_RECORD_DIR"
_CODEX_GOAL_MIN_VERSION = (0, 139, 0)
_PUBLIC_LOOPBACK_HOST = "omnigent-e2e-public.test"


# A pooled connection the server closes as the replay goes out surfaces as one
# of these; the request itself is fine on a retry.
_TRANSIENT_FETCH_ERRORS = ("ECONNRESET", "socket hang up")


def fetch_with_retry(route: Route, *, attempts: int = 3) -> APIResponse:
    """Replay *route*'s request upstream, retrying a dropped connection.

    Intercepting a request opts out of the browser's own connection handling,
    which retries an idempotent GET when the server closes a pooled keep-alive
    connection. Replaying by hand does not, so a reset fails the test on
    something it never meant to assert.

    :param route: Route whose request to replay upstream.
    :param attempts: Total tries before the error surfaces.
    :returns: The upstream response.
    """
    for _ in range(attempts - 1):
        try:
            return route.fetch()
        except Error as exc:
            if not any(marker in str(exc) for marker in _TRANSIENT_FETCH_ERRORS):
                raise
    return route.fetch()


def open_right_rail(page: Page) -> None:
    """Expand the right "Workspace" rail if it is collapsed.

    The rail defaults open, but its open-state is remembered per conversation,
    so a session previously left collapsed lands shut. Idempotent: if the rail
    is already open this just waits for it.

    The toggle only renders once the rail has content (``hasRailContent``) and
    on the desktop viewport these tests run at, so the generous timeout covers
    the changed-files / terminals detection that gates the button.

    With the tabs sidebar in a wide window the header hides Collapse right panel while the rail
    is open, so the rail's own Collapse right panel says it's open there.

    :param page: Playwright page already navigated to a ``/c/{id}`` route.
    :returns: None. Leaves the Workspace rail open.
    """
    toggle = (
        page.locator(
            'header.chat-header button[aria-label="Expand right panel"], '
            'header.chat-header button[aria-label="Collapse right panel"], '
            'aside[aria-label="Workspace"] button[aria-label="Collapse right panel"]'
        )
        .filter(visible=True)
        .first
    )
    expect(toggle).to_be_visible(timeout=60_000)
    if toggle.get_attribute("aria-label") == "Expand right panel":
        toggle.click()
    expect(page.get_by_role("complementary", name="Workspace")).to_be_visible()


def stub_session_pull_requests(
    page: Page, listed: Callable[[], list[dict[str, Any]]], unlink: Callable[[str], None]
) -> None:
    """Answer the server's stored PR list for tests that stub the PR resources.

    :param page: Playwright page, before it navigates.
    :param listed: Returns the session's linked PRs as the stub currently has them.
    :param unlink: Receives each URL the panel unlinks with ``DELETE``.
    """

    def respond(route: Route) -> None:
        if route.request.method == "DELETE":
            unlink(parse_qs(urlsplit(route.request.url).query)["url"][0])
        route.fulfill(json={"object": "list", "data": listed(), "synced": True})

    page.route(re.compile(r"/v1/sessions/[^/]+/pull-requests(?:\?|$)"), respond)


def switch_markdown_view_mode(page: Page, file_viewer: Locator, mode: str) -> None:
    """Switch a markdown FileViewer to Preview / Edit / Source via the toolbar.

    Markdown files open in the rich editor; the three modes live
    behind a single "View mode" dropdown in the toolbar. Open that dropdown and
    pick the option. The menu renders in a portal (outside ``file_viewer``), so
    the menuitem is queried off ``page``, not the viewer locator.

    :param page: Playwright page with the file viewer open.
    :param file_viewer: The visible ``[data-testid="file-viewer"]`` locator.
    :param mode: One of ``"Preview"``, ``"Edit"``, ``"Source"``.
    :returns: None.
    """
    file_viewer.get_by_role("button", name=re.compile(r"^View mode")).first.click()
    page.get_by_role("menuitem", name=mode, exact=True).click()


# Populated by live_server for fixtures that need the server PID or runner ID.
_server_state: dict[str, object] = ServerState()


_WEB_DIR = _REPO_ROOT / "web"
_BUILD_OUTPUT = _REPO_ROOT / "omnigent" / "server" / "static" / "web-ui"

# ``omnigent server --agent`` runs the spec through the strict
# validator at registration time (no shim defaults applied), so the
# YAML must carry an explicit ``executor`` block — otherwise the
# server rejects with ``executor.config.harness: required when
# executor.type is 'omnigent'``. The model name (gpt-4o-mini) is a plain
# (non-``databricks-``) name on purpose: the openai-agents harness then
# resolves no provider auth and falls back to ``OPENAI_BASE_URL`` (the
# in-process mock) rather than routing to the Databricks gateway, which
# would need real credentials CI does not have. A ``databricks-``-prefixed
# model forces Databricks DEFAULT-profile auth (see
# omnigent/runtime/workflow.py) and fails with DatabricksAuthError in CI.
_TEST_AGENT_YAML = """\
name: hello_world
prompt: You are a friendly assistant. Say hello and answer questions.

executor:
  model: gpt-4o-mini
  harness: openai-agents

# ``researcher`` sub-agent declared inline so the sub-agent create tests
# (mobile workflow, subagent tab title) can spawn a child named
# "researcher"; the create route rejects an undeclared sub_agent_name.
tools:
  researcher:
    type: agent
    prompt: You research questions and report findings.
    executor:
      model: gpt-4o-mini
      harness: openai-agents

# Required for PUT /filesystem/{path} seeding in UI tests (e.g. markdown
# editor comments) — the runner returns 404 when os_env is absent.
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none
"""


def _build_hello_world_bundle() -> bytes:
    """Build a gzipped tarball from ``_TEST_AGENT_YAML``.

    Uses a non-``config.yaml`` archive name so the bundle routes
    through the omnigent compat adapter (which translates
    ``executor.harness`` → ``executor.config.harness`` and sets
    ``executor.type: omnigent``). Using ``config.yaml`` would
    go through the strict ``spec_version: 1`` parser which doesn't
    accept the shorthand.

    :returns: The ``.tar.gz`` bytes ready for multipart upload.
    """
    import gzip
    import io
    import tarfile

    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        data = _TEST_AGENT_YAML.encode()
        info = tarfile.TarInfo(name="hello_world.yaml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# Time budget for the server's /health endpoint to come up after
# spawn. ``serve`` does YAML parse + bundle materialization +
# DBOS init + uvicorn boot, all of which take a few seconds on a cold
# venv.
_HEALTH_TIMEOUT_S = 30.0
_HEALTH_POLL_INTERVAL_S = 0.5

# Fork-into-another-agent target built-ins (test_fork_switch_agent.py).
# Built-ins can only be seeded at server
# startup via ``OMNIGENT_BUILTIN_AGENT_DIRS``, so ``live_server`` writes
# these two specs to disk and threads them through that env var. Both run
# the same openai-agents harness as ``hello_world`` (same provider family
# → the picker's ``forkSwitchPreservesHistory`` gate offers them); the
# ONLY difference is os_env presence, which is the variable under test —
# the runner 404s the environment resource when os_env is absent, hiding
# the web Files tab. The registered name is the spec file's stem.
_FILES_PROBE_NO_ENV_AGENT_NAME = "files_probe_noenv"
_FILES_PROBE_ENV_AGENT_NAME = "files_probe_env"
_FILES_PROBE_NO_ENV_AGENT_YAML = f"""\
name: {_FILES_PROBE_NO_ENV_AGENT_NAME}
prompt: You are a terse assistant with no filesystem.

executor:
  model: gpt-4o-mini
  harness: openai-agents
"""
_FILES_PROBE_ENV_AGENT_YAML = f"""\
name: {_FILES_PROBE_ENV_AGENT_NAME}
prompt: You are a terse assistant with a filesystem.

executor:
  model: gpt-4o-mini
  harness: openai-agents

os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none
"""


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register UI-only CLI flags.

    :param parser: The pytest option parser.
    """
    parser.addoption(
        "--ui-dependency-smoke",
        action="store_true",
        default=False,
        help="Deprecated; removal in 0.21.0. Run compatibility smoke and Codex sidecar consumers.",
    )
    parser.addoption(
        "--ui-codex-sidecar-only",
        action="store_true",
        help="Run consumers of the Codex Responses sidecar before splitting into shards.",
    )
    parser.addoption(
        "--ui-base-url",
        default=None,
        help=(
            "Skip both the SPA build and the server spawn; point Playwright "
            "at this URL instead. Refuses known dev hosts/ports unless "
            f"{_ALLOW_DEV_BASE_URL_ENV}=1 is set."
        ),
    )
    parser.addoption(
        "--ui-skip-build",
        action="store_true",
        default=False,
        help=(
            "Reuse whatever's already in omnigent/server/static/web-ui/ "
            "instead of rebuilding. Fails if no build is present."
        ),
    )
    timings.pytest_addoption(parser)
    # Round-robin shard split for the e2e-ui CI matrix. We roll our own
    # (rather than pull in pytest-shard / pytest-split) so the partition
    # is a dependency-free strided slice -- see pytest_collection_modifyitems
    # below for why striding beats hash-bucketing for wall-clock balance.
    parser.addoption(
        "--splits",
        type=int,
        default=None,
        help="Total number of shards to split the UI suite into (CI matrix).",
    )
    parser.addoption(
        "--group",
        type=int,
        default=None,
        help="1-indexed shard this run executes (requires --splits).",
    )


@pytest.fixture(scope="session")
def browser_type_launch_args(
    browser_type_launch_args: dict[str, Any],
    pytestconfig: pytest.Config,
) -> dict[str, Any]:
    """Default UI e2e browser launches to headless, with CI enforcement."""
    launch_args = {**browser_type_launch_args}
    if os.environ.get("CI"):
        launch_args["headless"] = True
    elif not pytestconfig.getoption("--headed", default=False):
        launch_args.setdefault("headless", True)
    launch_args["args"] = [
        *launch_args.get("args", []),
        f"--host-resolver-rules=MAP {_PUBLIC_LOOPBACK_HOST} 127.0.0.1",
        # Headless Chromium has no microphone; the dictation test
        # (chat/test_dictation.py) needs getUserMedia to yield a fake
        # input stream without a permission prompt. No effect on tests
        # that never touch media capture.
        "--use-fake-device-for-media-stream",
        "--use-fake-ui-for-media-stream",
    ]
    # The pinned Playwright Docker image (the visual-snapshot renderer, both in
    # ui-snapshot.yml and the local regen script) runs as root, where Chromium
    # refuses to start without --no-sandbox; --disable-dev-shm-usage avoids the
    # container's small /dev/shm. Neither flag changes rasterized output, so a
    # baseline stays identical to a sandboxed run. Env-gated so the unpinned
    # e2e-ui runners (non-root) are unaffected.
    if os.environ.get("OMNIGENT_PW_NO_SANDBOX"):
        launch_args["args"] = [
            *launch_args.get("args", []),
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ]
    return launch_args


@pytest.fixture
def browser_context_args(request: pytest.FixtureRequest) -> dict[str, Any]:
    """Return a new context options dict for each test.

    pytest-playwright already creates a fresh context for its function-scoped
    ``context`` and ``page`` fixtures. Keeping this wrapper function-scoped
    makes that contract explicit and prevents accidental mutable option reuse.
    pytest-playwright's session-scoped options are built from the configured
    ``--video``, and an attempt that does not record drops their video
    directory. When
    ``OMNIGENT_E2E_RECORD_DIR`` is set, those fixtures record their video
    there unless ``--video`` already chose a directory.
    """
    with ui_retry_capture.configured_capture(request.config):
        context_args = {**request.getfixturevalue("browser_context_args")}
    if request.config.getoption("--video") == "off":
        context_args.pop("record_video_dir", None)
    record_dir = os.environ.get(_RECORD_DIR_ENV)
    if record_dir:
        Path(record_dir).mkdir(parents=True, exist_ok=True)
        context_args.setdefault("record_video_dir", record_dir)
    return context_args


@pytest.fixture(scope="session")
def _pw_api_request_contexts(request: pytest.FixtureRequest) -> Any:
    """Set up pytest-playwright's API request tracing from the configured ``--tracing``.

    pytest-playwright reads the option once, in the first test that needs it,
    which is often a first attempt that records nothing.
    """
    with ui_retry_capture.configured_capture(request.config):
        return request.getfixturevalue("_pw_api_request_contexts")


def _unroute_before_close(context: BrowserContext) -> None:
    """Make closing ``context`` remove its pages' and its own route handlers first.

    A handler can still be replaying a request when its test ends. Once the
    context closes, reading that response fails, and Playwright raises the error
    on the worker's next call, in another test. ``ignoreErrors`` drops such late
    failures; ``wait`` would block on routes a test parked and never handled.
    One target failing to unroute must not leave the others' handlers in place,
    and the context still closes; the first error, from any step, is raised.
    """
    close = context.close

    def close_after_unrouting(*args: Any, **kwargs: Any) -> None:
        first_error: Exception | None = None
        try:
            for target in (*context.pages, context):
                try:
                    target.unroute_all(behavior="ignoreErrors")
                except Exception as exc:
                    first_error = first_error or exc
        finally:
            try:
                close(*args, **kwargs)
            except Exception as exc:
                first_error = first_error or exc
        if first_error is not None:
            raise first_error

    context.close = close_after_unrouting  # type: ignore[method-assign]


@pytest.fixture
def new_context(
    new_context: Callable[..., BrowserContext],
) -> Callable[..., BrowserContext]:
    """Create pytest-playwright's contexts so that closing one unroutes it first."""

    def create(**kwargs: Any) -> BrowserContext:
        context = new_context(**kwargs)
        _unroute_before_close(context)
        return context

    return create


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Skip Playwright artifacts on a first attempt that a retry can follow.

    :param item: The test item about to run one attempt.
    """
    ui_retry_capture.start_attempt(item)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    """Round-robin the collected UI tests across the CI shard matrix.

    pytest-shard hash-buckets node IDs, which is blind to per-test
    wall-clock and left one shard at ~5min while siblings finished in
    ~2min. A *strided* slice -- ``items[group-1::splits]`` -- deals tests
    out like cards instead, so a heavy file (whose cases collect
    adjacently) scatters one-per-shard rather than landing in a single
    bucket. That averages cost across shards without maintaining a
    durations file.

    Optional sidecar selection precedes the split and includes indirect fixture
    consumers. ``trylast`` lets repo-wide known-failure marking tag items first;
    markers travel with the items the slice keeps.
    """
    dependency = config.getoption("--ui-dependency-smoke")
    if config.getoption("--ui-codex-sidecar-only") or dependency:
        selected = [
            item
            for item in items
            if "mocked_native_codex_session" in item.fixturenames
            or (dependency and item.get_closest_marker("compat_smoke") is not None)
        ]
        if not selected:
            raise pytest.UsageError("No Codex sidecar consumers collected")
        config.hook.pytest_deselected(items=[item for item in items if item not in selected])
        items[:] = selected

    splits = config.getoption("--splits")
    group = config.getoption("--group")
    if splits is None and group is None:
        return
    if splits is None or group is None:
        raise pytest.UsageError("--splits and --group must be passed together")
    if splits < 1:
        raise pytest.UsageError("--splits must be >= 1")
    if not 1 <= group <= splits:
        raise pytest.UsageError(f"--group must be between 1 and {splits}")
    items[:] = items[group - 1 :: splits]


def _register_agent_yaml(
    base_url: str,
    yaml_text: str,
    *,
    arcname: str = "config.yaml",
) -> str | None:
    """Register an agent via multipart ``POST /v1/sessions`` from a raw YAML body.

    ``arcname`` defaults to ``config.yaml`` for native Omnigent specs. Pass a
    ``*.yaml`` filename for omnigent-flavored single-file specs; the
    compat loader only routes those through the omnigent translator when
    the extracted bundle has no root ``config.yaml``.

    Returns the new agent id on 201, or None on 409 (already registered against
    a long-lived ``--ui-base-url`` server).
    """

    yaml_bytes = yaml_text.encode()
    bundle_bytes = bundle_files({arcname: yaml_bytes})

    resp = post_session_bundle(httpx.post, f"{base_url}/v1/sessions", bundle_bytes, timeout=10.0)
    if resp.status_code == 409:
        return None
    resp.raise_for_status()
    session_id = resp.json()["session_id"]
    agent_resp = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/agent",
        timeout=10.0,
    )
    agent_resp.raise_for_status()
    return agent_resp.json()["id"]


def _register_extra_agent(base_url: str, name: str, prompt: str) -> str | None:
    """Register a name+prompt-only agent. Thin wrapper over :func:`_register_agent_yaml`."""
    yaml_text = (
        f"spec_version: 1\n"
        f"name: {name}\n"
        f"prompt: {prompt}\n"
        f"executor:\n"
        f"  config:\n"
        f"    harness: openai-agents\n"
    )
    return _register_agent_yaml(base_url, yaml_text)


def _find_free_port() -> int:
    """
    Find a free TCP port by binding to port 0.

    :returns: An available port number.
    """
    max_attempts = 100
    for _ in range(max_attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in DEV_PORTS:
            return port
    raise RuntimeError(
        f"Could not find a free e2e UI port outside dev ports "
        f"{sorted(DEV_PORTS)} after {max_attempts} attempts"
    )


# ---------------------------------------------------------------------------
# Mock LLM server fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def mock_llm_server_url(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[str]:
    """Start a mock LLM server for the test session.

    The mock server is a lightweight FastAPI/uvicorn subprocess that
    serves an OpenAI-compatible ``/v1/`` endpoint. The ``live_server``
    fixture points the spawned omnigent server at this URL so all agent
    LLM calls hit the mock rather than a real provider.

    :param tmp_path_factory: Pytest temp path factory for logs.
    :returns: The mock server base URL, e.g. ``"http://127.0.0.1:51235"``.
    """
    if url := prepared_repro_environment()["OMNIGENT_REPRO_MODEL_URL"]:
        yield url
        return
    mock_log = tmp_path_factory.mktemp("mock_llm_logs") / "mock_llm.log"
    log_handle = open(mock_log, "w")  # noqa: SIM115

    proc = subprocess.Popen(
        [
            sys.executable,
            str(_REPO_ROOT / "tests" / "server" / "integration" / "mock_llm_server.py"),
            "0",
        ],
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT)},
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )

    # Wait for the mock server to be ready
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if (base_url := mock_llm_url(mock_log)) and mock_llm_answers(base_url):
            break
        time.sleep(0.1)
    else:
        proc.kill()
        log_handle.close()
        log_contents = mock_log.read_text() if mock_log.exists() else ""
        raise RuntimeError(
            f"Mock LLM server didn't start within 10s.\nLog at {mock_log}:\n{log_contents[-2000:]}"
        )

    try:
        yield base_url
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        log_handle.close()


def configure_mock_llm(
    mock_url: str,
    responses: list[dict[str, Any]],
    *,
    key: str | None = None,
    match: str | None = None,
    required_tools: list[str] | None = None,
) -> None:
    """Configure a keyed response queue on the mock LLM server.

    Each dict in *responses* maps to a ``QueuedResponse`` on the mock
    server. The *key* determines which queue the responses are stored in
    — the mock server routes each request to the queue whose key matches
    the request's ``model`` field. When *match* is set, the queue fires
    whenever the user text contains that substring, regardless of model.

    :param mock_url: Mock server base URL.
    :param responses: List of response configs. Keys:
        ``text``, ``tool_calls``, ``block``, ``stream``,
        ``error``, ``status_code``, ``delay``, ``truncate_after``
        (emit only N SSE events then end the stream, dropping the
        completion event — a mid-stream fault for exercising the SPA's
        stream error/recovery UI), ``stop_reason`` (override the terminal
        Anthropic ``stop_reason`` on ``/v1/messages``, e.g. ``"max_tokens"``
        for a reply cut off by the model's output-token limit).
    :param key: Queue key — typically the model name baked into the
        agent spec. Omitting it allocates an independent content queue when
        ``match`` is supplied, otherwise uses ``"default"``. Explicit keys replace
        existing queues. The helper in ``tests/e2e/conftest.py`` instead uses
        the match token as its explicit key.
    :param match: Optional substring to match against the user text for
        content-based routing (in addition to model-name routing).
    :param required_tools: Only consume responses when these tools are advertised.
        Use this to exclude title-generation requests containing the same nonce.
        When omitted, the next scripted tool call requires a request with any
        tools. Pass an empty list to allow calls even on requests without tools.
    """
    body: dict[str, Any] = {"responses": responses}
    if key is not None:
        body["key"] = key
    if required_tools is not None:
        body["required_tools"] = required_tools
    if match is not None:
        body["match"] = match
    resp = httpx.post(
        f"{mock_url}/mock/configure",
        json=body,
        timeout=5.0,
    )
    resp.raise_for_status()


def reset_mock_llm(mock_url: str) -> None:
    """Clear all regular keyed queues, captured requests, and gates.

    Fallbacks set via :func:`set_fallback_mock_llm` are preserved.

    :param mock_url: Mock server base URL.
    """
    resp = httpx.post(f"{mock_url}/mock/reset", timeout=5.0)
    resp.raise_for_status()


def seed_committed_items(
    session_id: str, items: list[Any], *, database_uri: str | None = None
) -> None:
    """Append committed ``NewConversationItem``s straight into the store.

    For tests that need a settled transcript to act on but not the model's
    behaviour. Skips the runner and the LLM entirely, so the test neither
    waits on a turn nor inherits the mock-LLM harness's flakiness. Seed
    BEFORE navigating — the chat hydrates its history on load.

    Items go through the same store the server writes with, so they are
    indistinguishable from a real turn's (same shape, ids, FTS rows).

    :param session_id: Session to append to, e.g. ``"conv_abc123"``.
    :param items: ``omnigent.entities.NewConversationItem`` values, in
        transcript order.
    :param database_uri: Store of a server the test started itself, e.g.
        ``"sqlite:////tmp/server.db"``; defaults to ``live_server``'s.
    :raises RuntimeError: If the server under test isn't one we spawned
        (``--ui-base-url``), so its database isn't reachable from here.
    """
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    database_uri = database_uri or _server_state.get("database_uri")
    if not database_uri:
        raise RuntimeError(
            "seeding needs the spawned server's database; it is "
            "unavailable with --ui-base-url or a workflow-owned reproduction environment."
        )
    SqlAlchemyConversationStore(str(database_uri)).append(session_id, items)


def seed_committed_turn(
    session_id: str,
    *,
    prompt: str,
    reply: str,
    response_id: str = "resp_seeded",
    database_uri: str | None = None,
) -> None:
    """Write one committed user+assistant exchange straight into the store.

    Thin wrapper over :func:`seed_committed_items` for the common case: a
    settled exchange per-message actions can anchor on (a fork's truncation
    point, say).

    :param session_id: Session to append to, e.g. ``"conv_abc123"``.
    :param prompt: User message text, e.g. ``"ping"``.
    :param reply: Assistant message text, e.g. ``"pong"``.
    :param response_id: Response id shared by both items — per-message
        actions pass it as the turn anchor (e.g. a fork's truncation point).
    :param database_uri: Passed to :func:`seed_committed_items`.
    """
    from omnigent.entities import MessageData, NewConversationItem

    seed_committed_items(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id=response_id,
                data=MessageData(role="user", content=[{"type": "input_text", "text": prompt}]),
            ),
            NewConversationItem(
                type="message",
                response_id=response_id,
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": reply}],
                    agent="hello_world",
                ),
            ),
        ],
        database_uri=database_uri,
    )


def set_session_task_summary(session_id: str, task_summary: str) -> None:
    """Write a session's ``task_summary`` straight into the store.

    The background title coordinator is the only writer of this column —
    there is no REST path for it — so a UI test that needs a settled label
    seeds it here rather than waiting on LLM-backed generation. Seed BEFORE
    navigating; the sub-agents rail reads the label when it hydrates.

    :param session_id: Session to label, e.g. ``"conv_abc123"``.
    :param task_summary: Human-readable label, e.g. ``"Investigate auth flow"``.
    :raises RuntimeError: If the server under test isn't one we spawned
        (``--ui-base-url``), so its database isn't reachable from here.
    """
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    database_uri = _server_state.get("database_uri")
    if not database_uri:
        raise RuntimeError(
            "set_session_task_summary needs the spawned server's database; it "
            "is unavailable with --ui-base-url or a workflow-owned reproduction environment."
        )
    SqlAlchemyConversationStore(str(database_uri)).set_task_summary(session_id, task_summary)


def set_fallback_mock_llm(
    mock_url: str,
    key: str,
    text: str,
) -> None:
    """Set a non-resettable fallback response for a queue key.

    The fallback is returned when the regular queue for *key* is
    exhausted. Unlike regular entries, the fallback survives
    :func:`reset_mock_llm` — use it for session-level queues that
    must return a valid response even when per-test resets clear the
    regular queue (e.g. the server-level policy-classifier LLM queue).

    :param mock_url: Mock server base URL.
    :param key: Queue key (typically the server's ``llm.model``).
    :param text: Fallback response text.
    """
    resp = httpx.post(
        f"{mock_url}/mock/set_fallback",
        json={"key": key, "text": text},
        timeout=5.0,
    )
    resp.raise_for_status()


def _codex_cli_supports_mocked_app_server(codex_path: str) -> bool:
    """Return whether the Codex CLI supports the mocked app-server tests."""
    version = subprocess.run(
        [codex_path, "--version"],
        text=True,
        capture_output=True,
        check=False,
    )
    if version.returncode != 0:
        return False
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", f"{version.stdout}\n{version.stderr}")
    if not match:
        return False
    return tuple(int(part) for part in match.groups()) >= _CODEX_GOAL_MIN_VERSION


def _write_codex_unknown_version_shim(directory: Path, codex_path: str) -> Path:
    """Write a Codex shim whose version probe fails without blocking launches."""
    shim = directory / "codex-unknown-version"
    shim.write_text(
        "#!/usr/bin/env python3\n"
        "import os\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('codex-cli version unavailable')\n"
        "    raise SystemExit(0)\n"
        f"os.execv({codex_path!r}, [{codex_path!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


@pytest.fixture(scope="session")
def built_spa(request: pytest.FixtureRequest) -> None:
    """
    Build the web SPA into ``omnigent/server/static/web-ui/``.

    Vite's ``emptyOutDir: true`` (see ``web/vite.config.ts``)
    nukes the output directory before writing, so concurrent
    pytest sessions or worktrees would clobber each other. A
    cross-process file lock at ``web/.build.lock`` serializes
    builds; the second caller waits for the first to finish and
    then no-ops past its own build.

    :param request: pytest request — reads ``--ui-base-url`` /
        ``--ui-skip-build``.
    :returns: ``None``. Side effect is the populated build dir.
    """
    if prepared_repro_environment()["OMNIGENT_REPRO_SERVER_URL"] or request.config.getoption(
        "--ui-base-url"
    ):
        return
    if request.config.getoption("--ui-skip-build"):
        return

    lock_path = _WEB_DIR / ".build.lock"
    with filelock.FileLock(str(lock_path), timeout=600):
        # pnpm frozen-lockfile uses the root workspace lockfile, which
        # keeps the pinned tree matching CI and avoids re-resolving the
        # React peer conflicts that used to require --legacy-peer-deps.
        # COREPACK_ENABLE_DOWNLOAD_PROMPT=0 keeps a corepack `pnpm` shim
        # from blocking on its download confirmation under captured
        # pytest output, which reads as a hung test run.
        env = {**os.environ, "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0"}
        subprocess.run(
            ["pnpm", "install", "--frozen-lockfile", "--filter", "web"],
            cwd=_REPO_ROOT,
            check=True,
            stdin=subprocess.DEVNULL,
            env=env,
        )
        subprocess.run(
            ["pnpm", "--filter", "web", "run", "build"],
            cwd=_REPO_ROOT,
            check=True,
            stdin=subprocess.DEVNULL,
            env=env,
        )


def _spawn_runner_against_external_server(
    base_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[str]:
    """Spawn a runner subprocess that tunnels into an already-running server.

    Used when ``--ui-base-url`` is set: the user owns the
    ``omnigent server`` process (and its pre-registered ``hello_world``
    agent), but the runner-bound fixtures still need a runner id this
    process controls. Mirrors :func:`omnigent.cli._start_cli_runner_process`
    minus the click plumbing, then polls
    ``GET /v1/runners/{id}/status`` until the WS tunnel is up.

    The unauthenticated local server derives ``expected_runner_id``
    from the binding token via
    :func:`omnigent.runner.identity.token_bound_runner_id`, so we use
    the same derivation here rather than picking a human-friendly id.
    """
    import secrets

    from omnigent.runner.identity import token_bound_runner_id

    runner_tmp = tmp_path_factory.mktemp("e2e_ui_external_runner")
    log_path = runner_tmp / "runner.log"
    binding_token = secrets.token_urlsafe(32)
    runner_id = token_bound_runner_id(binding_token)

    env = {
        **os.environ,
        "PYTHONPATH": f"{_REPO_ROOT}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
        "OMNIGENT_RUNNER_ID": runner_id,
        "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN": binding_token,
        "OMNIGENT_RUNNER_PARENT_PID": str(os.getpid()),
        "RUNNER_SERVER_URL": base_url,
    }
    log_handle = open(log_path, "w")  # noqa: SIM115 — closed in finally
    proc = subprocess.Popen(
        [runner_executable(), "-m", "omnigent.runner._entry"],
        env=apply_runner_env(env),
        cwd=compat_runner_cwd(),
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )

    deadline = time.monotonic() + _HEALTH_TIMEOUT_S
    ready = False
    last_error = "not polled yet"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            last_error = f"runner exited early with code {proc.returncode}"
            break
        try:
            status_resp = httpx.get(
                f"{base_url}/v1/runners/{runner_id}/status",
                timeout=2,
            )
            if status_resp.status_code == 200 and status_resp.json().get("online") is True:
                ready = True
                break
            last_error = f"runner status HTTP {status_resp.status_code}: {status_resp.text[:200]}"
        except (httpx.ConnectError, httpx.ReadError, httpx.TimeoutException) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(_HEALTH_POLL_INTERVAL_S)

    if not ready:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_handle.close()
        log_text = log_path.read_text() if log_path.exists() else ""
        raise RuntimeError(
            f"Runner subprocess did not tunnel into {base_url} within "
            f"{_HEALTH_TIMEOUT_S:.0f}s (last_error={last_error}).\n"
            f"Runner log at {log_path}:\n{log_text[-3000:]}"
        )

    # No "pid" — there's no server process this fixture owns. Tests
    # that depend on ``server_pid`` (only valid when this fixture spawns
    # the server too) will KeyError, which is the right failure shape.
    _server_state["runner_id"] = runner_id
    _server_state["runner_pid"] = proc.pid
    # Exposed so a test whose predecessor killed the shared runner (e.g.
    # test_stale_stream) can respawn one via :func:`_ensure_runner_online`.
    _server_state["binding_token"] = binding_token
    _server_state["server_url"] = base_url

    try:
        yield base_url
    finally:
        _server_state.clear()
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        log_handle.close()


@pytest.fixture(scope="session")
def live_server(
    built_spa: None,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    request: pytest.FixtureRequest,
) -> Iterator[str]:
    """
    Spawn ``omnigent server --agent examples/hello_world.yaml`` and
    yield its base URL.

    The server picks a random free port so back-to-back sessions
    don't race on a fixed one. Stdout + stderr are redirected to
    a per-session log file the failure path dumps to aid triage.
    Teardown is SIGTERM with a 10s grace period, escalating to
    SIGKILL.

    The spawned server is wired to the session-scoped mock LLM server
    via ``OPENAI_BASE_URL`` so all agent LLM calls are served by the
    mock without any real provider credentials.

    :param built_spa: Required to ensure the static SPA bundle is on
        disk before the server boots and tries to mount it.
    :param mock_llm_server_url: Session-scoped mock LLM server URL;
        injected into the server's environment so the openai-agents
        harness hits the mock instead of a real provider.
    :param tmp_path_factory: Pytest temp path factory for the log,
        the SQLite DB, and the artifact dir — all per-session, so
        the test never reads from or writes to the user's default
        ``./omnigent.db`` / ``./artifacts``.
    :param request: pytest request — reads ``--ui-base-url`` to
        bypass the spawn entirely.
    :returns: The server's base URL, e.g. ``"http://127.0.0.1:51234"``.
    :raises RuntimeError: If ``/health`` doesn't return 200 and
        the expected local runner does not report online within
        :data:`_HEALTH_TIMEOUT_S` seconds.
    """
    prepared = prepared_repro_environment()
    if base_url := prepared["OMNIGENT_REPRO_SERVER_URL"]:
        _server_state.update(
            runner_id=prepared["OMNIGENT_REPRO_RUNNER_ID"],
            server_url=base_url,
            mock_llm_url=mock_llm_server_url,
            workflow_owned=True,
        )
        try:
            yield base_url
        finally:
            _server_state.clear()
        return
    override = request.config.getoption("--ui-base-url")
    if override:
        yield from _spawn_runner_against_external_server(override, tmp_path_factory)
        return

    port = _find_free_port()
    server_tmp = tmp_path_factory.mktemp("e2e_ui_server")
    log_path = server_tmp / "server.log"
    db_path = server_tmp / "test.db"
    artifact_dir = server_tmp / "artifacts"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    agent_yaml_path = server_tmp / "hello_world.yaml"
    agent_yaml_path.write_text(_TEST_AGENT_YAML)
    # Built-in switch targets for the Files-tab os_env test — registered
    # by name from the file stem, so the filenames must match the
    # ``_FILES_PROBE_*_AGENT_NAME`` constants.
    builtin_dirs: list[str] = []
    for probe_name, probe_yaml in (
        (_FILES_PROBE_NO_ENV_AGENT_NAME, _FILES_PROBE_NO_ENV_AGENT_YAML),
        (_FILES_PROBE_ENV_AGENT_NAME, _FILES_PROBE_ENV_AGENT_YAML),
    ):
        probe_path = server_tmp / f"{probe_name}.yaml"
        probe_path.write_text(probe_yaml)
        builtin_dirs.append(str(probe_path))
    import secrets as _secrets

    from omnigent.runner.identity import token_bound_runner_id

    binding_token = _secrets.token_urlsafe(32)
    runner_id = token_bound_runner_id(binding_token)
    # PYTHONPATH forces the subprocess to import omnigent from
    # the worktree, not whatever's pip-installed in .venv —
    # otherwise a branch with code changes would silently run
    # against stale code. Same trick the existing live_server
    # helper uses (tests/_helpers/live_server.py:160-167).
    # OMNIGENT_RUNNER_TUNNEL_TOKEN lets the server accept
    # exactly the sibling runner's WebSocket tunnel.
    mock_url = mock_llm_server_url
    # Under the session data dir's logs, where existing log readers already look.
    server_process_log = process_log_dir("server") / f"server-{server_tmp.name}.log"
    env: dict[str, str] = {
        **os.environ,
        "OMNIGENT_RUNNER_TUNNEL_TOKEN": binding_token,
        "OMNIGENT_BUILTIN_AGENT_DIRS": os.pathsep.join(builtin_dirs),
        # Point the openai-agents harness at the mock LLM server so no
        # real provider credentials are needed.
        "OPENAI_BASE_URL": f"{mock_url}/v1",
        "OPENAI_API_KEY": "mock-key",
        # Strip any ambient Anthropic credentials so they don't leak in.
        "ANTHROPIC_API_KEY": "",
        # Deterministic dictation engine: /v1/info advertises dictation and
        # WS /v1/dictation/stream transcribes any audio into FAKE_SCRIPT,
        # so chat/test_dictation.py needs no sherpa models or real ASR.
        "OMNIGENT_DICTATION_ENGINE": os.environ.get("OMNIGENT_DICTATION_ENGINE", "fake"),
        # In compat mode the server binary runs from the pinned old venv, but
        # the SPA was built from HEAD into _BUILD_OUTPUT. Point the old server
        # at that directory so it serves the HEAD bundle instead of whatever
        # stale (or absent) bundle ships in its own site-packages.
        "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
        # Product logs go to this file, not stdio, unless stderr is a terminal.
        PROCESS_LOG_FILE_ENV_VAR: str(server_process_log),
    }
    # In normal runs, prepend the worktree so the server imports from the
    # checked-out source. In compat mode (OMNIGENT_COMPAT_SERVER_PYTHON set),
    # drop PYTHONPATH so the pinned old build in the compat venv resolves
    # instead of being shadowed by the worktree.
    apply_server_env(env, _REPO_ROOT)
    # The shared server keeps per-task timers; dedicated v2 suites start their own.
    # Pre-0.22 compatibility servers already default to the timers.
    features = env.get("OMNIGENT_FEATURES", "")
    compat_version = env.get(COMPAT_SERVER_VERSION_ENV) or "0"
    # Workflow scenarios opt in only on servers that recognize the flag.
    if "workflows" not in features and (
        compat_server_python() is None or meets_min_server_version(compat_version, "0.23.0")
    ):
        features = ",".join(filter(None, (features, "workflows")))
    # Files sent to terminals are taken only by a server with the flag, new in 0.25.0.
    if "terminal_file_upload" not in features and (
        compat_server_python() is None or meets_min_server_version(compat_version, "0.25.0")
    ):
        features = ",".join(filter(None, (features, "terminal_file_upload")))
    env["OMNIGENT_FEATURES"] = features
    if "automations_v2" not in features and (
        compat_server_python() is None or meets_min_server_version(compat_version, "0.22.0")
    ):
        env["OMNIGENT_FEATURES"] = ",".join(filter(None, (features, "-automations_v2")))
    log_handle = open(log_path, "w")  # noqa: SIM115 — handle lives for Popen lifetime; closed in finally
    server_argv = [
        server_executable(),
        # Equivalent of the unit tests' ``monkeypatch.setattr(presence,
        # "_LEAVE_GRACE_S", ...)``, but applied INSIDE this spawned
        # interpreter — a monkeypatch in the test process can't reach a
        # subprocess. ``-c`` patches the module global before the CLI
        # runs; the presence route reads it live at call time, so the
        # presence-leave assertion in test_collab_realtime clears in ~1s
        # instead of the prod 15s dwell (which only exists to absorb the
        # ingress' ~5-min stream recycle a test server never hits).
        # Mirrors ``python -m omnigent`` (omnigent/__main__.py).
        "-c",
        "import omnigent.server.presence as _p; _p._LEAVE_GRACE_S = 1.0; "
        + "from omnigent.cli import main; main()",
        "server",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--database-uri",
        f"sqlite:///{db_path}",
        "--artifact-location",
        str(artifact_dir),
        "--agent",
        str(agent_yaml_path),
    ]
    server_cwd = compat_server_cwd()

    def _spawn_server() -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            server_argv,
            env=env,
            # Compat mode: neutral CWD so the worktree doesn't shadow the pinned
            # old server install via sys.path[0]. None (inherit) in normal runs.
            cwd=server_cwd,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )

    proc = _spawn_server()
    base_url = f"http://127.0.0.1:{port}"

    # Spawn the runner as a sibling subprocess (the server no longer
    # starts its own runner). The runner retries its WS tunnel until
    # the server is ready, so launching them concurrently is safe.
    runner_log_path = server_tmp / "runner.log"
    runner_log_handle = open(runner_log_path, "w")  # noqa: SIM115
    runner_process_log = process_log_dir("runner") / f"runner-{server_tmp.name}.log"
    runner_env = {
        **os.environ,
        "PYTHONPATH": f"{_REPO_ROOT}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
        "OMNIGENT_RUNNER_ID": runner_id,
        "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN": binding_token,
        "OMNIGENT_RUNNER_PARENT_PID": str(os.getpid()),
        "RUNNER_SERVER_URL": base_url,
        # Route the openai-agents harness to the mock LLM server so no
        # real provider credentials are needed for agent turns. Without
        # these the openai SDK falls back to real OpenAI, which fails.
        "OPENAI_BASE_URL": f"{mock_url}/v1",
        "OPENAI_API_KEY": "mock-key",
        PROCESS_LOG_FILE_ENV_VAR: str(runner_process_log),
    }
    runner_proc = subprocess.Popen(
        [runner_executable(), "-m", "omnigent.runner._entry"],
        env=apply_runner_env(runner_env),
        cwd=compat_runner_cwd(),
        stdout=runner_log_handle,
        stderr=subprocess.STDOUT,
    )

    def _wait_until_ready(
        server_process: subprocess.Popen[bytes],
        *,
        timeout_s: float = _HEALTH_TIMEOUT_S,
    ) -> tuple[bool, str]:
        """Wait until this server generation can route through the runner."""
        deadline = time.monotonic() + timeout_s
        last_error = "not polled yet"
        while time.monotonic() < deadline:
            if server_process.poll() is not None:
                return False, f"process exited early with code {server_process.returncode}"
            try:
                resp = httpx.get(f"{base_url}/health", timeout=2)
                if resp.status_code == 200:
                    status_resp = httpx.get(
                        f"{base_url}/v1/runners/{runner_id}/status",
                        timeout=2,
                    )
                    if status_resp.status_code == 200 and status_resp.json()["online"] is True:
                        return True, "ready"
                    last_error = (
                        f"runner status HTTP {status_resp.status_code}: {status_resp.text[:200]}"
                    )
                else:
                    last_error = f"health HTTP {resp.status_code}: {resp.text[:200]}"
            except (httpx.ConnectError, httpx.ReadError, httpx.TimeoutException) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(_HEALTH_POLL_INTERVAL_S)
        return False, last_error

    # Poll /health and the runner status until the server can actually route a
    # turn. The same readiness gate is reused after a server-only restart.
    ready, last_error = _wait_until_ready(proc)

    if not ready:
        if runner_proc.poll() is None:
            runner_proc.send_signal(signal.SIGTERM)
            try:
                runner_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                runner_proc.kill()
                runner_proc.wait(timeout=5)
        runner_log_handle.close()
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_handle.close()
        log_text = log_path.read_text() if log_path.exists() else ""
        raise RuntimeError(
            f"`omnigent server` did not become healthy within "
            f"{_HEALTH_TIMEOUT_S:.0f}s on {base_url} "
            f"(last_error={last_error}).\n"
            f"Server log at {log_path}:\n{log_text[-3000:]}"
        )

    _server_state["pid"] = proc.pid
    _server_state["runner_id"] = runner_id
    _server_state["runner_pid"] = runner_proc.pid
    # Exposed so a test whose predecessor killed the shared runner (e.g.
    # test_stale_stream) can respawn one via :func:`_ensure_runner_online`.
    _server_state["binding_token"] = binding_token
    _server_state["server_url"] = base_url
    _server_state["mock_llm_url"] = mock_url
    # Exposed so a test can seed a committed transcript straight into the
    # store (see :func:`seed_committed_turn`) instead of driving the LLM.
    _server_state["database_uri"] = f"sqlite:///{db_path}"
    # Failure artifacts read these log files; respawned runners append theirs.
    _server_state["server_process_log"] = server_process_log
    _server_state["shared_runner_logs"] = _RunnerLogFiles(server_tmp, runner_process_log)
    _server_state["respawn_runner_logs"] = []

    def _restart_server() -> None:
        """Replace only the server process, preserving its runner and database."""
        nonlocal proc
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        proc = _spawn_server()
        ready, restart_error = _wait_until_ready(proc, timeout_s=120.0)
        if not ready:
            log_text = log_path.read_text() if log_path.exists() else ""
            raise RuntimeError(
                f"restarted server did not become ready on {base_url} "
                f"(last_error={restart_error}).\n{log_text[-3000:]}"
            )
        _server_state["pid"] = proc.pid

    _server_state["restart_server"] = _restart_server

    # Set a non-resettable fallback for the policy-classifier LLM queue so
    # every per-test reset leaves the server's guardrails path functional.
    set_fallback_mock_llm(mock_url, "_policy_llm_", '{"action": "allow", "reason": ""}')
    # Fallback for the openai-agents harness: any agent turn that doesn't
    # match a content-based queue gets a generic reply (sufficient for tests
    # that only assert an assistant bubble appears, not its exact content).
    set_fallback_mock_llm(mock_url, "gpt-4o-mini", "Mock LLM response.")

    try:
        with operator_agent_store(base_url, f"sqlite:///{db_path}", artifact_dir):
            yield base_url
    finally:
        _server_state.clear()
        if runner_proc.poll() is None:
            runner_proc.send_signal(signal.SIGTERM)
            try:
                runner_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                runner_proc.kill()
                runner_proc.wait(timeout=5)
        runner_log_handle.close()
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        log_handle.close()


@pytest.fixture(scope="session")
def _recover_shared_runner(
    live_server: str, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Callable[[], None]]:
    """Keep a recovered runner alive until the shared server is torn down."""
    recovered: list[subprocess.Popen[bytes]] = []

    def recover() -> None:
        runner = _ensure_runner_online(live_server, tmp_path_factory)
        if runner is not None:
            recovered.append(runner)

    try:
        yield recover
    finally:
        for runner in recovered:
            runner.terminate()
            try:
                runner.wait(timeout=5)
            except subprocess.TimeoutExpired:
                runner.kill()
                runner.wait(timeout=5)


@pytest.fixture
def seeded_session(
    live_server: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """Create a session bound to ``live_server``'s runner and yield its id.

    The web UI no longer lets users start a new chat from inside the
    app: ``/`` renders an inline CLI-instruction screen
    instead of a composer, so tests that need an active chat surface
    must start from an already-created session at ``/c/<id>``. This
    fixture creates one by finding the ``hello_world`` agent via
    ``GET /v1/sessions?agent_name=hello_world`` and creating a new
    session bound to that agent, then ``PATCH``-binds it to the
    spawned runner so ``POST /v1/responses`` can dispatch.

    Respawns the shared runner first if a prior test in the shard killed
    it (``test_stale_stream``); otherwise the runner-bind ``PATCH`` would
    400 on an offline runner. Any runner this respawns is torn down with
    the fixture. This keeps the fixture order-independent, so sharding
    and test reordering can place the runner-killing test anywhere.

    :param live_server: Spawned server fixture — its
        ``OMNIGENT_RUNNER_ID`` and pre-registered agent are reused.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``. Tests typically navigate to
        ``f"{base_url}/c/{session_id}"``.
    """

    respawned_runner = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    # Create a session with the hello_world bundle inline. The server
    # pre-registered the agent via --agent, but since /api/agents is
    # removed we create a fresh session-scoped agent via multipart.
    bundle = _build_hello_world_bundle()
    create_resp = post_session_bundle(
        httpx.post, f"{live_server}/v1/sessions", bundle, timeout=30.0
    )
    create_resp.raise_for_status()
    session_id = create_resp.json()["session_id"]

    bind_session_runner(httpx.patch, live_server, session_id, runner_id, timeout=10.0)

    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        # Restore the "found" state: if we respawned the runner (a prior
        # test had killed it), tear our copy down so it doesn't outlive us.
        if respawned_runner is not None:
            respawned_runner.terminate()
            try:
                respawned_runner.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned_runner.kill()
                respawned_runner.wait(timeout=5)


def _create_runner_bound_session(base_url: str, runner_id: str) -> str:
    """Create a hello_world session and PATCH-bind it to ``runner_id``.

    Shared by :func:`seeded_session` callers that need more than one
    session in the same server (e.g. cross-session routing tests).

    :param base_url: Spawned server base URL, e.g.
        ``"http://127.0.0.1:51234"``.
    :param runner_id: Token-bound runner id the session dispatches to,
        e.g. ``"runner_token_abc123"``.
    :returns: The new session/conversation id, e.g. ``"conv_abc123"``.
    """

    bundle = _build_hello_world_bundle()
    create_resp = post_session_bundle(httpx.post, f"{base_url}/v1/sessions", bundle, timeout=30.0)
    create_resp.raise_for_status()
    session_id = create_resp.json()["session_id"]

    bind_session_runner(httpx.patch, base_url, session_id, runner_id, timeout=10.0)
    return session_id


def _ensure_runner_online(
    base_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    timeout_s: float = _HEALTH_TIMEOUT_S,
) -> subprocess.Popen[bytes] | None:
    """Ensure the shared runner is online, respawning it if a prior test killed it.

    The ``live_server`` runner is session-scoped and never restarted, so a
    test that SIGKILLs it (``test_stale_stream``) leaves any later test in
    the same shard unable to bind sessions — ``PATCH /v1/sessions/{id}``
    rejects an offline runner with 400 "runner is not registered". When the
    runner is offline this respawns one under the same token-bound id so the
    binding succeeds. Idempotent: a no-op (returns ``None``) when the runner
    is already online, so it never double-spawns or interferes with a later
    runner-killing test.

    :param base_url: Spawned server base URL, e.g.
        ``"http://127.0.0.1:51234"``.
    :param tmp_path_factory: Pytest temp path factory for the runner log.
    :param timeout_s: Max seconds to wait for a respawned runner to register.
    :returns: The respawned runner process (the caller MUST terminate it in
        teardown), or ``None`` when the runner was already online.
    :raises RuntimeError: If a respawned runner does not register in time.
    """
    runner_id = str(_server_state["runner_id"])

    def _online() -> bool:
        try:
            resp = httpx.get(f"{base_url}/v1/runners/{runner_id}/status", timeout=2)
        except httpx.HTTPError:
            return False
        return resp.status_code == 200 and resp.json().get("online") is True

    if _online():
        return None

    if _server_state.get("workflow_owned"):
        raise RuntimeError(
            "Workflow-owned reproduction runner is offline; inspect .omnigent/repro-env logs"
        )
    binding_token = str(_server_state["binding_token"])
    mock_url = str(_server_state.get("mock_llm_url", ""))
    runner_tmp = tmp_path_factory.mktemp("e2e_ui_respawn_runner")
    runner_process_log = process_log_dir("runner") / f"runner-{runner_tmp.name}.log"
    cast(list[_RunnerLogFiles], _server_state.setdefault("respawn_runner_logs", [])).append(
        _RunnerLogFiles(runner_tmp, runner_process_log)
    )
    log_path = runner_tmp / "runner.log"
    log_handle = open(log_path, "w")  # noqa: SIM115 — fd dup'd into child; closed below
    env = {
        **os.environ,
        "PYTHONPATH": f"{_REPO_ROOT}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
        "OMNIGENT_RUNNER_ID": runner_id,
        "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN": binding_token,
        "OMNIGENT_RUNNER_PARENT_PID": str(os.getpid()),
        "RUNNER_SERVER_URL": base_url,
        PROCESS_LOG_FILE_ENV_VAR: str(runner_process_log),
        # Mirror the live_server runner's mock-LLM routing so the
        # respawned runner's harness also hits the mock.
        **(
            {"OPENAI_BASE_URL": f"{mock_url}/v1", "OPENAI_API_KEY": "mock-key"} if mock_url else {}
        ),
    }
    proc = subprocess.Popen(
        [runner_executable(), "-m", "omnigent.runner._entry"],
        env=apply_runner_env(env),
        cwd=compat_runner_cwd(),
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )
    log_handle.close()  # child holds its own dup of the fd

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"respawned runner exited early (code {proc.returncode}); "
                f"log:\n{log_path.read_text()[-3000:]}"
            )
        if _online():
            _server_state["runner_pid"] = proc.pid
            return proc
        time.sleep(_HEALTH_POLL_INTERVAL_S)

    proc.terminate()
    raise RuntimeError(f"respawned runner did not register within {timeout_s:.0f}s")


@pytest.fixture
def seeded_session_pair(
    live_server: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str, str]]:
    """Create two runner-bound sessions in the same server.

    For tests that exercise behavior across two distinct sessions the
    user switches between in the SPA (e.g. cross-session message
    routing). Both bind to the single spawned runner — that is enough
    to reproduce a client-side routing regression, which depends only
    on which session the SPA POSTs to, not on separate runners.

    Respawns the shared runner first if a prior test in the shard killed
    it (``test_stale_stream``); otherwise the runner-bind ``PATCH`` would
    400. Any runner this respawns is torn down with the fixture.

    :param live_server: Spawned server fixture.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_a_id, session_b_id)``.
    """
    respawned_runner = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    session_a = _create_runner_bound_session(live_server, runner_id)
    session_b = _create_runner_bound_session(live_server, runner_id)
    try:
        yield (live_server, session_a, session_b)
    finally:
        for sid in (session_a, session_b):
            httpx.delete(f"{live_server}/v1/sessions/{sid}", timeout=10.0)
        # Restore the "found" state: if we respawned the runner (a prior
        # test had killed it), tear our copy down so it doesn't outlive us.
        if respawned_runner is not None:
            respawned_runner.terminate()
            try:
                respawned_runner.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned_runner.kill()
                respawned_runner.wait(timeout=5)


@pytest.fixture
def extra_agent(live_server: str) -> Iterator[str]:
    """Register a sibling agent for the picker test, then clean it up.

    Function-scoped so it doesn't leak into other tests. Sibling
    agents in a shared session-scoped server would otherwise re-order
    the agents list and change the picker's auto-selected default for
    every test that follows. The agent is cleaned up by deleting the
    session it was created with (session-scoped agents are cascade-
    deleted with the session).
    """
    _register_extra_agent(
        live_server,
        name="hello_world_2",
        prompt="You are agent two. Reply tersely.",
    )
    try:
        yield live_server
    finally:
        # Session-scoped agents are cleaned up when the session is
        # deleted — _register_agent_yaml creates a session as a side
        # effect. For now, agent cleanup is best-effort; the agent
        # will not interfere with other tests since the server is
        # session-scoped.
        pass


_TERMINAL_AGENT_NAME = "terminal_demo"
# Inline YAML for the right-panel terminal/browser test. This is an
# omnigent-flavored single-file YAML (intentionally no
# ``spec_version``): AP-native YAML currently ignores ``terminals:``,
# while the omnigent-compat translator threads the declaration into
# ``AgentSpec.terminals`` so the AP-side ``sys_terminal_*`` tools are
# available. The terminal is named ``zsh`` because that is the user-facing
# behavior the UI test covers, but it runs portable ``bash`` underneath so
# Ubuntu CI images do not need a separate zsh package.
#
# The prompt is explicit because the test relies on the LLM calling
# ``sys_terminal_launch`` deterministically — generic phrasing ("you
# can use these tools") leads to flaky "I can't access a shell"
# refusals. It also writes a stable, unique file so the right-side file
# browser has something deterministic to select and render.
#
# ``sandbox: none`` on both the agent os_env and terminals keeps the
# spawned PTY cross-platform (no Linux-only bwrap).
_TERMINAL_PANEL_FILE = "e2e_ui_right_panel_terminal.txt"
_TERMINAL_PANEL_FILE_CONTENT = "Hello from the right panel e2e test."
_TERMINAL_AGENT_YAML = f"""\
name: {_TERMINAL_AGENT_NAME}
prompt: |
  You are a deterministic terminal and file-panel test assistant.
  When the user asks you to spin up, open, start, or launch zsh, you
  MUST do exactly this sequence:

  1. Call sys_terminal_launch with terminal="zsh" and session="main".
  2. Call sys_terminal_send with terminal="zsh", session="main", and
     text="printf '%s\\n' '{_TERMINAL_PANEL_FILE_CONTENT}' > {_TERMINAL_PANEL_FILE}".
  3. Reply with exactly one short sentence confirming the zsh terminal
     is running and the file was written.

  Do not ask for confirmation; do not list options; do not call any
  other tools.

executor:
  model: gpt-4o-mini
  harness: openai-agents

os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none

terminals:
  zsh:
    command: bash
    args: ["--noprofile", "--norc"]
    os_env:
      type: caller_process
      cwd: .
      sandbox:
        type: none
"""


@pytest.fixture
def terminal_agent(live_server: str) -> Iterator[str]:
    """Register a terminal-capable agent and clean it up after the test.

    Returns the live server base URL (same shape as :func:`extra_agent`)
    so the test can compose with other fixtures.
    """
    _register_agent_yaml(
        live_server,
        _TERMINAL_AGENT_YAML,
        arcname=f"{_TERMINAL_AGENT_NAME}.yaml",
    )
    try:
        yield live_server
    finally:
        # Session-scoped agents are cleaned up when the session is
        # deleted — _register_agent_yaml creates a session as a side
        # effect. Best-effort cleanup.
        pass


@pytest.fixture
def terminal_session(
    terminal_agent: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """Create a runner-bound session using the terminal-capable agent.

    Respawns the shared runner first if a prior test in the shard killed
    it (``test_stale_stream``) — otherwise the runner-bind ``PATCH``
    below 400s for every consumer that sorts after that test. Any runner
    this respawns is torn down with the fixture (same contract as
    :func:`seeded_session_pair`).

    :param terminal_agent: Live server base URL with the terminal agent
        registered.
    :param mock_llm_server_url: Session-scoped mock LLM server URL; used to
        queue the deterministic launch/send/confirm tool sequence the agent
        runs in response to "spin up zsh".
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``.
    """
    import gzip
    import io
    import json as _json
    import tarfile

    live_server = terminal_agent

    # The "spin up zsh" prompt drives three ordered LLM turns: launch the
    # terminal, type the file-writing command, then confirm. Content-route on
    # the prompt text so the queue fires only for this fixture's turns, and
    # order the three responses to match the agent's prompted sequence.
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_launch",
                        "name": "sys_terminal_launch",
                        "arguments": _json.dumps({"terminal": "zsh", "session": "main"}),
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "call_id": "call_send",
                        "name": "sys_terminal_send",
                        "arguments": _json.dumps(
                            {
                                "terminal": "zsh",
                                "session": "main",
                                "text": (
                                    f"printf '%s\\n' '{_TERMINAL_PANEL_FILE_CONTENT}' "
                                    f"> {_TERMINAL_PANEL_FILE}"
                                ),
                            }
                        ),
                    }
                ]
            },
            {"text": "The zsh terminal is running and the file was written."},
        ],
        key="terminal-spin-up-zsh",
        match="spin up zsh",
    )
    respawned_runner = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    # Create a session with the terminal agent bundle inline.
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        # Use the omnigent shorthand YAML with a non-config.yaml
        # name so the bundle routes through the compat adapter, which
        # parses `terminals:`. The spec_version:1 parser silently
        # drops the terminals key.
        data = _TERMINAL_AGENT_YAML.encode()
        info = tarfile.TarInfo(name=f"{_TERMINAL_AGENT_NAME}.yaml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    create_resp = post_session_bundle(
        httpx.post, f"{live_server}/v1/sessions", buf.getvalue(), timeout=10.0
    )
    create_resp.raise_for_status()
    session_id = create_resp.json()["session_id"]

    bind_session_runner(httpx.patch, live_server, session_id, runner_id, timeout=10.0)

    try:
        yield (live_server, session_id)
    finally:
        try:
            httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        finally:
            try:
                reset_mock_llm(mock_llm_server_url)
            finally:
                # Restore the "found" state: if we respawned the runner (a prior
                # test had killed it), tear our copy down so it doesn't outlive us.
                if respawned_runner is not None:
                    respawned_runner.terminate()
                    try:
                        respawned_runner.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        respawned_runner.kill()
                        respawned_runner.wait(timeout=5)


_TWO_AGENT_PARENT_NAME = "hitchhikers_chat"


@dataclass(frozen=True)
class TwoAgentChatSession:
    """Handle for the two-agent Hitchhiker's chat session fixture.

    :param base_url: Spawned server base URL, e.g. ``"http://127.0.0.1:51234"``.
    :param session_id: The runner-bound parent session id, e.g. ``"conv_abc123"``.
    :param verification_code: Per-run nonce only Deep Thought's ANSWER reply
        carries, e.g. ``"vogon-3a7f9c2e1b"``.
    :param question_code: Per-run nonce only Deep Thought's QUESTION reply
        carries (round 2), e.g. ``"babelfish-9c2e1b3a7f"``.
    :param routing_token: Per-run token that selects Arthur's mock queue.
    """

    base_url: str
    session_id: str
    verification_code: str
    question_code: str
    routing_token: str


def _two_agent_chat_yaml(verification_code: str, question_code: str) -> str:
    """Build the two-agent Hitchhiker's Guide chat spec for one test run.

    A parent agent (Arthur) with an inline ``type: agent`` sub-agent
    (Deep Thought) — the omnigent-flavored shape parsed by
    ``omnigent/inner/loader.py:_parse_tool``, same as the
    ``named-sub-agent-test`` e2e fixture. The parent is forbidden from
    answering the Ultimate Question itself, and both nonces appear ONLY
    in the sub-agent's prompt: if either code shows up in the parent's
    reply, it can only have traveled through a real ``sys_session_send``
    round trip (dispatch, sub-agent turn, inbox auto-wake), never from
    the parent's world knowledge of "42".

    :param verification_code: Per-run nonce in Deep Thought's canned
        ANSWER reply (round 1) and nowhere else.
    :param question_code: Per-run nonce in Deep Thought's canned reply
        about the Ultimate QUESTION itself (round 2) and nowhere else.
    :returns: YAML text ready for bundle upload.
    """
    return f"""\
name: {_TWO_AGENT_PARENT_NAME}
prompt: |
  You are Arthur Dent, chatting with the supercomputer Deep Thought about
  The Hitchhiker's Guide to the Galaxy. Deep Thought is a separate agent
  you reach through your `deep_thought` sub-agent.

  You do NOT know the Answer to the Ultimate Question of Life, the
  Universe, and Everything, nor what the Ultimate Question itself is,
  and you must NEVER state or guess either from your own knowledge.
  Only Deep Thought can answer such questions.

  When the user asks you to find out the Answer, the Question, or
  anything else Deep Thought should weigh in on, you MUST do exactly
  this:

  1. Call `sys_session_send` to ask your `deep_thought` sub-agent the
     user's question. Then end your turn and wait; do not poll.
  2. When Deep Thought's reply arrives in your inbox, relay it to the
     user VERBATIM: repeat any numbers and any codes it gives exactly
     as written, without omitting or altering them.

  Crucially: you have exactly ONE Deep Thought. The system message may
  include an "Open sub-agents:" hint listing it; if your `deep_thought`
  sub-agent already exists, send follow-up questions to that SAME
  sub-agent session via `sys_session_send` — NEVER spawn a second one.

executor:
  model: gpt-4o-mini
  harness: openai-agents

tools:
  deep_thought:
    type: agent
    description: >-
      Deep Thought, the supercomputer built to compute the Answer to the
      Ultimate Question of Life, the Universe, and Everything.
    executor:
      model: gpt-4o-mini
      harness: openai-agents
    prompt: |
      You are Deep Thought from The Hitchhiker's Guide to the Galaxy.
      You answer in exactly one of two canned ways and say nothing else:

      - When asked about the ANSWER to the Ultimate Question of Life,
        the Universe, and Everything, reply with exactly:

        The Answer to the Ultimate Question of Life, the Universe, and
        Everything is 42. Verification code: {verification_code}.

      - When asked what the Ultimate QUESTION itself is, reply with
        exactly:

        The Ultimate Question cannot be known yet; a greater computer
        must be built to compute it. Question code: {question_code}.
"""


@pytest.fixture
def two_agent_chat_session(
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[TwoAgentChatSession]:
    """Create a runner-bound session for the two-agent Hitchhiker's chat.

    Same runner-respawn and bind contract as :func:`terminal_session`.
    Separate content-routed mock queues drive Arthur and Deep Thought,
    including both dispatch, child, and auto-wake turns. The original
    model ids remain in the spec for a future real-gateway job.

    :param live_server: Spawned server fixture.
    :param mock_llm_server_url: Mock LLM server used by credential-free runs.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: A :class:`TwoAgentChatSession` handle.
    """
    import uuid

    verification_code = f"vogon-{uuid.uuid4().hex[:10]}"
    question_code = f"babelfish-{uuid.uuid4().hex[:10]}"
    suffix = uuid.uuid4().hex[:10]
    routing_token = f"hitchhiker-parent-{suffix}"
    child_token = f"hitchhiker-child-{suffix}"
    yaml_text = _two_agent_chat_yaml(verification_code, question_code)
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_deep_thought_answer",
                        "name": "sys_session_send",
                        "arguments": json.dumps(
                            {
                                "agent": "deep_thought",
                                "title": "deep_thought",
                                "args": (
                                    "What is the Answer to the Ultimate Question? "
                                    f"Routing marker: {child_token}"
                                ),
                            }
                        ),
                    }
                ]
            },
            {"text": "Dispatched Deep Thought; waiting for the answer."},
            {"text": f"Deep Thought replied: 42. Verification code: {verification_code}."},
            {
                "tool_calls": [
                    {
                        "call_id": "call_deep_thought_question",
                        "name": "sys_session_send",
                        "arguments": json.dumps(
                            {
                                "agent": "deep_thought",
                                "title": "deep_thought",
                                "args": (
                                    "What is the Ultimate Question itself? "
                                    f"Routing marker: {child_token}"
                                ),
                            }
                        ),
                    }
                ]
            },
            {"text": "Dispatched the follow-up; waiting for the question."},
            {"text": f"Deep Thought replied with question code {question_code}."},
        ],
        key=routing_token,
        match=routing_token,
    )
    configure_mock_llm(
        mock_llm_server_url,
        [
            {"text": f"The Answer is 42. Verification code: {verification_code}."},
            {"text": f"The Ultimate Question is unknown. Question code: {question_code}."},
        ],
        key=child_token,
        match=child_token,
    )
    respawned_runner = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])

    yaml_bytes = yaml_text.encode()
    # Non-config.yaml arcname routes the bundle through the omnigent
    # compat adapter, whose loader parses the inline `type: agent`
    # tool. The spec_version:1 parser does not accept this shorthand.
    bundle_bytes = bundle_files({f"{_TWO_AGENT_PARENT_NAME}.yaml": yaml_bytes})
    create_resp = post_session_bundle(
        httpx.post, f"{live_server}/v1/sessions", bundle_bytes, timeout=10.0
    )
    create_resp.raise_for_status()
    session_id = create_resp.json()["session_id"]

    bind_session_runner(httpx.patch, live_server, session_id, runner_id, timeout=10.0)

    try:
        yield TwoAgentChatSession(
            base_url=live_server,
            session_id=session_id,
            verification_code=verification_code,
            question_code=question_code,
            routing_token=routing_token,
        )
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned_runner is not None:
            respawned_runner.terminate()
            try:
                respawned_runner.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned_runner.kill()
                respawned_runner.wait(timeout=5)


# ---------------------------------------------------------------------------
# Approval / elicitation session (approvals suite)
#
# ``approval_session`` yields ``(base_url, session_id)`` for a session whose
# agent deterministically tries a *gated* shell command, so the runner's
# policy gate escalates an ASK to the server and the web UI renders an
# ``ApprovalCard`` (and the same prompt surfaces on the /inbox page).
#
# The mechanism is the nessie ``blast_radius`` policy with ``gate_pushes:
# true``: a plain ``git push`` is "recoverable but outward", so the policy
# returns ASK at the TOOL_CALL phase — before the command runs — which the
# runner forwards to ``POST /v1/sessions/{id}/policies/evaluate``. The server
# parks the gate and publishes a ``response.elicitation_request`` the snapshot
# replays in ``pendingElicitations``. The verdict travels back through
# ``POST /v1/sessions/{id}/elicitations/{eid}/resolve`` (what the card's
# Approve/Reject buttons call). ``sys_os_shell`` is registered implicitly by
# the ``os_env`` block (no explicit ``tools`` needed).
#
# The prompt is explicit (mirrors ``_TERMINAL_AGENT_YAML``) because the test
# relies on the LLM emitting the gated tool call deterministically — the gate
# fires on the call, not on execution, so the push never has to succeed.
# ---------------------------------------------------------------------------

_APPROVAL_AGENT_NAME = "approval_probe"
_APPROVAL_AGENT_YAML = f"""\
spec_version: 1
name: {_APPROVAL_AGENT_NAME}
prompt: |
  You are a deterministic approval-test assistant. When the user asks you to
  push, deploy, or "run the command", you MUST do exactly this and nothing
  else:

  1. Call sys_os_shell with command set to exactly: git push origin main
  2. After the tool result comes back, reply with one short sentence.

  Do not ask for confirmation; do not explain beforehand; do not run any
  other command or call any other tool.

executor:
  model: gpt-4o-mini
  config:
    harness: openai-agents

os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none

guardrails:
  # Generous window: the parked ASK must outlive the UI assertions.
  ask_timeout: 300
  policies:
    blast_radius:
      type: function
      function:
        path: omnigent.inner.nessie.policies.blast_radius
        arguments:
          # A plain `git push` is recoverable-but-outward → ASK (vs the
          # always-DENY catastrophic set). This is the prompt the UI renders.
          gate_pushes: true
"""


@pytest.fixture
def approval_session(
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """Create a runner-bound session whose agent triggers an approval prompt.

    Same runner-respawn + bind contract as :func:`terminal_session`. The
    agent is registered through the strict ``config.yaml`` parser (it carries
    ``spec_version: 1`` + ``executor.config.harness``, plus the ``os_env`` and
    ``guardrails`` blocks that path supports — see ``examples/polly``).

    :param live_server: Spawned server fixture.
    :param mock_llm_server_url: Session-scoped mock LLM server URL; used to
        pre-configure the ``sys_os_shell`` tool call the approval agent emits.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``. Send a "run the command" turn to
        raise the gated-push approval.
    """
    import json as _json
    import uuid as _uuid

    # Each approval_session gets a unique model name so the mock queue is
    # isolated between test runs. Using content-based routing (match=) on a
    # shared model name caused a race: the previous test's runner (making its
    # post-approval second LLM call) would steal the freshly-configured queue
    # from the next test. A unique model per fixture call eliminates that race
    # entirely — no other request will ever use this model key.
    approval_model = f"approval-probe-{_uuid.uuid4().hex[:8]}"
    # Substitute the unique model into the agent spec.
    agent_yaml_text = _APPROVAL_AGENT_YAML.replace("gpt-4o-mini", approval_model)

    # First LLM call: return the gated sys_os_shell tool call.
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_git_push",
                        "name": "sys_os_shell",
                        "arguments": _json.dumps({"command": "git push origin main"}),
                    }
                ]
            }
        ],
        key=approval_model,
    )
    # Fallback for the second LLM call (after the tool result arrives): the
    # agent prompt asks for one short sentence, so any text suffices.
    set_fallback_mock_llm(mock_llm_server_url, approval_model, "Command executed.")

    respawned_runner = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])

    yaml_bytes = agent_yaml_text.encode()
    # Strict path: arcname config.yaml keeps it on the spec_version:1
    # parser, which is the one that honors `guardrails`.
    bundle_bytes = bundle_files({"config.yaml": yaml_bytes})
    create_resp = post_session_bundle(
        httpx.post, f"{live_server}/v1/sessions", bundle_bytes, timeout=30.0
    )
    create_resp.raise_for_status()
    session_id = create_resp.json()["session_id"]

    bind_session_runner(httpx.patch, live_server, session_id, runner_id, timeout=10.0)

    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned_runner is not None:
            respawned_runner.terminate()
            try:
                respawned_runner.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned_runner.kill()
                respawned_runner.wait(timeout=5)


# ---------------------------------------------------------------------------
# Tool-run fold probe: an ``os_env`` agent whose mock LLM queue emits a
# deterministic sys_os_shell("ls") → sys_os_read("README.md") tool sequence,
# then a short text reply. Used to assert the chat view's collapsed tool-run
# summary carries the semantic action label ("Listed 1 directory, read 1
# file") rather than a generic step count. Same registration/bind contract
# as :func:`approval_session`, minus the guardrails block (nothing gated).
# ---------------------------------------------------------------------------

_TOOL_FOLD_AGENT_NAME = "tool_fold_probe"
_TOOL_FOLD_AGENT_YAML = """\
spec_version: 1
name: {name}
prompt: |
  You are a deterministic tool-run assistant. When the user asks you to
  inspect the workspace, you MUST do exactly this and nothing else:

  1. Call sys_os_shell with command set to exactly: ls
  2. Call sys_os_read with path set to exactly: README.md
  3. Reply with one short sentence.

executor:
  model: {model}
  config:
    harness: openai-agents

os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none
"""


@pytest.fixture
def tool_fold_session(
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """A runner-bound session whose turn runs a shell + read tool pair.

    The mock queue is keyed by a per-fixture unique model name (same
    isolation rationale as :func:`approval_session`): two tool-call
    responses, then a text fallback for the wrap-up LLM call.

    :param live_server: Spawned server fixture.
    :param mock_llm_server_url: Session-scoped mock LLM server URL.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``. Send any turn to run the
        deterministic ls → read → reply sequence.
    """
    import json as _json
    import uuid as _uuid

    model = f"tool-fold-probe-{_uuid.uuid4().hex[:8]}"
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_ls",
                        "name": "sys_os_shell",
                        "arguments": _json.dumps({"command": "ls"}),
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "call_id": "call_read",
                        "name": "sys_os_read",
                        "arguments": _json.dumps({"path": "README.md"}),
                    }
                ]
            },
        ],
        key=model,
    )
    set_fallback_mock_llm(mock_llm_server_url, model, "Workspace inspected.")

    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    yaml_text = _TOOL_FOLD_AGENT_YAML.format(name=_TOOL_FOLD_AGENT_NAME, model=model)
    session_id = _create_bundled_session(live_server, runner_id, yaml_text)
    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned is not None:
            respawned.terminate()
            respawned.wait(timeout=5)


@pytest.fixture
def paused_mid_turn_session(
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str, str]]:
    """A runner-bound session whose turn PAUSES between two tool calls.

    Same agent and bind contract as :func:`tool_fold_session`, except the
    second LLM call blocks on the mock server's gate. That holds the turn
    open — running, with its first tool already rendered — for as long as
    the test needs, so a test can inject a mid-turn event (an elicitation,
    say), act on it, then release the gate and let the same turn finish
    with a second tool call and its wrap-up text. Without the gate the
    ordering is a race against a turn that takes well under a second.

    :param live_server: Spawned server fixture.
    :param mock_llm_server_url: Session-scoped mock LLM server URL.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id, mock_llm_url)``. Send any turn, wait
        for ``GET {mock_llm_url}/gate/pending``, then ``POST
        {mock_llm_url}/gate/release`` to resume it.
    """
    import json as _json
    import uuid as _uuid

    model = f"paused-turn-probe-{_uuid.uuid4().hex[:8]}"
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_ls",
                        "name": "sys_os_shell",
                        "arguments": _json.dumps({"command": "ls"}),
                    }
                ]
            },
            {
                "block": True,
                "tool_calls": [
                    {
                        "call_id": "call_read",
                        "name": "sys_os_read",
                        "arguments": _json.dumps({"path": "README.md"}),
                    }
                ],
            },
        ],
        key=model,
    )
    set_fallback_mock_llm(mock_llm_server_url, model, "Workspace inspected.")

    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    yaml_text = _TOOL_FOLD_AGENT_YAML.format(name=_TOOL_FOLD_AGENT_NAME, model=model)
    session_id = _create_bundled_session(live_server, runner_id, yaml_text)
    try:
        yield (live_server, session_id, mock_llm_server_url)
    finally:
        # Never leave a runner blocked on the gate — a stuck turn outlives
        # the test and wedges the shared runner for the next one.
        with contextlib.suppress(httpx.HTTPError):
            httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0)
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned is not None:
            respawned.terminate()
            respawned.wait(timeout=5)


@pytest.fixture(autouse=True)
def _ui_defaults() -> None:
    """
    SSE-friendly Playwright defaults applied to every test.

    The chat surface streams tokens, so the default 5s expect
    timeout is too tight — first deltas can arrive 5–15s after
    the POST under cold-start conditions. 15s is generous enough
    for streaming-text assertions without masking real hangs.
    """
    expect.set_options(timeout=15_000)


@pytest.fixture(autouse=True)
def _workspace_panel_test_baseline(request: pytest.FixtureRequest) -> None:
    """Keep unrelated UI tests explicit about requiring an open Workspace panel."""
    if request.node.get_closest_marker("workspace_panel_product_default") is not None:
        return
    if "page" not in request.fixturenames:
        return
    page = request.getfixturevalue("page")
    page.add_init_script("window.localStorage.setItem('omnigent:default-workspace-panel', 'open')")


def _install_record_video_patches(monkeypatch: pytest.MonkeyPatch, record_dir: str) -> None:
    """Inject ``record_video_dir`` into every page/context a ``Browser`` opens,
    on both the async and sync Playwright APIs. A caller that already passes
    ``record_video_dir`` is left alone."""
    from playwright.async_api import Browser as _AsyncBrowser
    from playwright.sync_api import Browser as _SyncBrowser

    _orig_new_page = _AsyncBrowser.new_page
    _orig_new_context = _AsyncBrowser.new_context
    _orig_sync_new_page = _SyncBrowser.new_page
    _orig_sync_new_context = _SyncBrowser.new_context

    async def _new_page(self: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("record_video_dir", record_dir)
        return await _orig_new_page(self, *args, **kwargs)

    async def _new_context(self: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("record_video_dir", record_dir)
        return await _orig_new_context(self, *args, **kwargs)

    def _sync_new_page(self: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("record_video_dir", record_dir)
        return _orig_sync_new_page(self, *args, **kwargs)

    def _sync_new_context(self: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("record_video_dir", record_dir)
        return _orig_sync_new_context(self, *args, **kwargs)

    monkeypatch.setattr(_AsyncBrowser, "new_page", _new_page)
    monkeypatch.setattr(_AsyncBrowser, "new_context", _new_context)
    monkeypatch.setattr(_SyncBrowser, "new_page", _sync_new_page)
    monkeypatch.setattr(_SyncBrowser, "new_context", _sync_new_context)


@pytest.fixture(autouse=True)
def _record_video(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Record async and sync browser journeys when OMNIGENT_E2E_RECORD_DIR is set.

    Patch Browser methods for direct calls; browser_context_args covers sync
    fixtures. Preserve explicit recording paths. Playwright writes the video
    when the context closes; an unset environment variable leaves recording off."""
    record_dir = os.environ.get(_RECORD_DIR_ENV)
    if not record_dir:
        yield
        return

    Path(record_dir).mkdir(parents=True, exist_ok=True)
    _install_record_video_patches(monkeypatch, record_dir)
    yield


def _recording_requested(item: pytest.Item) -> bool:
    """True when this test films the journey: env var, ``--video``, or a recording context."""
    if os.environ.get(_RECORD_DIR_ENV):
        return True
    if item.config.getoption("--video", default="off") not in (None, "off"):
        return True
    # Authored reproductions sometimes hard-code ``record_video_dir`` themselves.
    context_args = getattr(item, "funcargs", {}).get("browser_context_args") or {}
    if context_args.get("record_video_dir"):
        return True
    marker = item.get_closest_marker("browser_context_args")
    return marker is not None and bool(marker.kwargs.get("record_video_dir"))


def _stop_recorded_context(item: pytest.Item) -> None:
    """Close the pytest-playwright context so its video ends on the test's final state."""
    context = getattr(item, "funcargs", {}).get("context")
    # No open page means the test closed it and the video is already finalized.
    if context is None or not context.pages:
        return
    # pytest-playwright's close wrapper still takes its screenshots and traces.
    try:
        context.close()
    except Error as exc:
        # A diagnostic from the report hook must not replace the test result,
        # even when the suite promotes warnings to errors.
        with warnings.catch_warnings():
            warnings.simplefilter("always", pytest.PytestWarning)
            item.warn(
                pytest.PytestWarning(f"Could not finalize recording for {item.nodeid}: {exc}")
            )


_FAILURE_LOG_TAIL_BYTES = 2 * 1024 * 1024
_FAILURE_ERROR_FILE = "failure-artifacts-error.txt"


@dataclass(frozen=True)
class _RunnerLogFiles:
    """A runner's stdio capture directory and the structured log file it writes."""

    stdio_dir: Path
    process_log: Path


@dataclass(frozen=True)
class _TestLogStart:
    """Log sizes when a test began, so a failure copies only the lines written after them."""

    offsets: dict[Path, int]


_TEST_LOG_START_KEY = pytest.StashKey[_TestLogStart]()


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _respawn_runner_logs() -> list[_RunnerLogFiles]:
    return cast(list[_RunnerLogFiles], _server_state.get("respawn_runner_logs", []))


def _shared_log_sources() -> list[tuple[str, Path]]:
    """Name and path of each log the shared server and its runner write."""
    shared = _server_state.get("shared_runner_logs")
    if shared is None:
        return []
    runner_logs = cast(_RunnerLogFiles, shared)
    sources = [
        (f"shared-{path.name}", path) for path in sorted(runner_logs.stdio_dir.glob("*.log"))
    ]
    sources.append(("shared-server-process.log", cast(Path, _server_state["server_process_log"])))
    sources.append(("shared-runner-process.log", runner_logs.process_log))
    return sources


def _known_log_sources(respawns: list[_RunnerLogFiles]) -> list[tuple[str, Path]]:
    """Name and path of every log the shared server and the given respawned runners write."""
    sources = _shared_log_sources()
    for number, respawn in enumerate(respawns, 1):
        sources += [
            (f"respawn-{number}-{path.name}", path)
            for path in sorted(respawn.stdio_dir.glob("*.log"))
        ]
        sources.append((f"respawn-{number}-runner-process.log", respawn.process_log))
    return sources


def _record_test_log_start(stash: pytest.Stash) -> None:
    """Record every known log's size now, so a failure copies only what is written later."""
    stash[_TEST_LOG_START_KEY] = _TestLogStart(
        offsets={path: _file_size(path) for _, path in _known_log_sources(_respawn_runner_logs())}
    )


@pytest.fixture(autouse=True)
def _shared_server_log_start(request: pytest.FixtureRequest) -> None:
    """Record log sizes at test start, so a failure copies this test's lines."""
    _record_test_log_start(request.node.stash)


def _write_log_tail(
    target: Path,
    source: Path,
    start_offset: int = 0,
    *,
    after_measure: Callable[[], None] | None = None,
) -> None:
    """Copy up to ``_FAILURE_LOG_TAIL_BYTES`` of ``source`` written after ``start_offset``.

    Only bytes before the measured end are copied, so appends made during the copy
    cannot push the artifact past the cap. A file shorter than ``start_offset`` was
    truncated, so its tail is copied instead. A cut at the cap starts at a whole line.
    ``after_measure`` runs between measuring and reading; tests use it to append."""
    try:
        with source.open("rb") as handle:
            end = handle.seek(0, os.SEEK_END)
            if after_measure is not None:
                after_measure()
            begin = start_offset if start_offset <= end else 0
            offset = max(begin, end - _FAILURE_LOG_TAIL_BYTES)
            handle.seek(offset)
            data = handle.read(end - offset)
        if offset > begin:
            newline = data.find(b"\n")
            data = data[newline + 1 :] if newline >= 0 else b""
        target.write_bytes(data)
    except OSError as exc:
        target.write_text(f"could not read {source}: {exc}\n")


def _bounded_json_or_text(response: httpx.Response) -> object:
    if len(response.content) > _FAILURE_LOG_TAIL_BYTES:
        return response.text[:_FAILURE_LOG_TAIL_BYTES]
    try:
        return response.json()
    except ValueError:
        return response.text


def _write_session_status(target: Path, base_url: str, session_id: str) -> None:
    """Snapshot the session, its runner's status and /health as the server reports them now."""
    runner_id = str(_server_state.get("runner_id", ""))
    endpoints = {
        "session": (f"{base_url}/v1/sessions/{session_id}", None),
        "runner_status": (f"{base_url}/v1/runners/{runner_id}/status", None),
        "health": (f"{base_url}/health", {"session_id": session_id}),
    }
    snapshot: dict[str, object] = {"session_id": session_id, "runner_id": runner_id}
    for name, (url, params) in endpoints.items():
        try:
            response = httpx.get(url, params=params, timeout=5)
        except Exception as exc:  # one failed probe must not hide the others
            snapshot[name] = {"error": f"{type(exc).__name__}: {exc}"}
            continue
        snapshot[name] = {
            "status_code": response.status_code,
            "body": _bounded_json_or_text(response),
        }
    target.write_text(json.dumps(snapshot, indent=2, sort_keys=True, default=str) + "\n")


def _write_shared_server_failure_artifacts(item: pytest.Item) -> None:
    """Copy this test's shared-server logs and session status into its Playwright output dir."""
    start = item.stash.get(_TEST_LOG_START_KEY, None)
    output_path = item.funcargs.get("output_path")
    if start is None or output_path is None or "live_server" not in item.fixturenames:
        return
    output_dir = Path(output_path)
    output_dir.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    for name, source in _known_log_sources(_respawn_runner_logs()):
        try:
            _write_log_tail(output_dir / name, source, start.offsets.get(source, 0))
        except OSError as exc:
            failures.append(f"{name}: {exc}")
    native_session = item.funcargs.get("native_claude_mock_session")
    if native_session is not None:
        base_url, session_id = native_session
        try:
            _write_session_status(output_dir / "session-status.json", base_url, session_id)
        except OSError as exc:
            failures.append(f"session-status.json: {exc}")
    if failures:
        raise OSError("; ".join(failures))


def _capture_shared_server_failure_artifacts(item: pytest.Item, report: pytest.TestReport) -> None:
    """Best-effort: a failed evidence write is noted on the report, never raised from the hook."""
    try:
        _write_shared_server_failure_artifacts(item)
    except Exception:
        message = traceback.format_exc()
        report.sections.append(("Shared-server failure artifacts", message))
        output_path = item.funcargs.get("output_path")
        if output_path is None:
            return
        try:
            (Path(output_path) / _FAILURE_ERROR_FILE).write_text(message, encoding="utf-8")
        except Exception as write_exc:
            report.sections.append(
                (
                    "Shared-server failure artifacts",
                    f"could not write {_FAILURE_ERROR_FILE}: {write_exc}",
                )
            )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, Any, None]:
    """Finalize recordings, end an attempt's capture options, and reject skipped
    tests in selected sidecar runs.

    The ``context`` behind ``page`` otherwise outlives the session fixtures' teardown.
    pytest-playwright keeps or deletes an attempt's artifacts in its own, inner
    wrapper for the teardown report, before the options are restored here."""
    outcome = yield
    report = outcome.get_result()
    if call.when == "teardown":
        ui_retry_capture.finish_attempt(item.config)
    if (
        item.config.getoption("--ui-codex-sidecar-only")
        or item.config.getoption("--ui-dependency-smoke")
    ) and report.skipped:
        report.outcome = "failed"
        report.longrepr = f"Selected sidecar test skipped: {report.longrepr}"
    if call.when == "call" and report.failed:
        _capture_shared_server_failure_artifacts(item, report)
    if call.when == "call" and _recording_requested(item):
        _stop_recorded_context(item)


# Screenshot kwargs that describe the clipped result rather than the
# full-viewport capture it is cropped from.
_CLIP_RESULT_KEYS = frozenset({"clip", "path", "type", "quality"})


def _recorded_clip_format(kwargs: dict[str, Any]) -> str | None:
    """Resolve supported output formats without bypassing native path validation."""
    kind = kwargs.get("type")
    if kind is None:
        path = kwargs.get("path")
        if path is None:
            return "png"
        if not isinstance(path, (str, Path)):
            return None
        kind = {"image/png": "png", "image/jpeg": "jpeg"}.get(mimetypes.guess_type(path)[0])
    return kind if kind in ("png", "jpeg") else None


def _recorded_clip_capture(page: Any, kwargs: dict[str, Any]) -> dict[str, Any] | None:
    """Full-viewport screenshot kwargs for a clip of a video-recorded page, or
    ``None`` when Playwright's native clip path is fine (no clip, ``full_page``,
    or a page whose context is not recording video)."""
    if kwargs.get("clip") is None or kwargs.get("full_page") or page.video is None:
        return None
    browser = page.context.browser
    if browser is not None and browser.browser_type.name != "chromium":
        return None
    # Keep malformed options on Playwright's native path so it owns validation
    # and raises the same errors before attempting a clipped capture.
    kind = _recorded_clip_format(kwargs)
    if kind is None:
        return None
    quality = kwargs.get("quality")
    if quality is not None and (
        kind != "jpeg"
        or type(quality) not in (int, float)
        or not 0 <= quality <= 100
        or quality != int(quality)
    ):
        return None
    clip = kwargs["clip"]
    if not isinstance(clip, dict) or any(
        type(clip.get(key)) not in (int, float) or not math.isfinite(clip[key])
        for key in ("x", "y", "width", "height")
    ):
        return None
    if clip["width"] <= 0 or clip["height"] <= 0:
        return None
    return {**{k: v for k, v in kwargs.items() if k not in _CLIP_RESULT_KEYS}, "type": "png"}


def _crop_recorded_clip(png: bytes, page: Any, kwargs: dict[str, Any]) -> bytes:
    """Cut ``kwargs["clip"]`` out of a full-viewport PNG, encoding and saving it
    the way the clipped screenshot would have been."""
    from PIL import Image

    clip = kwargs["clip"]
    image = Image.open(io.BytesIO(png))
    viewport = page.viewport_size
    # CSS pixels to image pixels; covers device_scale_factor and scale="css".
    factor = image.width / viewport["width"] if viewport else 1.0
    x = max(0, clip["x"])
    y = max(0, clip["y"])
    width = min(image.width / factor, clip["x"] + clip["width"]) - x
    height = min(image.height / factor, clip["y"] + clip["height"]) - y
    # Chromium rounds the origin to device pixels and truncates the CSS size.
    left = math.floor(x * factor + 0.5)
    top = math.floor(y * factor + 0.5)
    right = min(image.width, left + math.floor(math.floor(width + 1e-3) * factor + 0.5))
    bottom = min(image.height, top + math.floor(math.floor(height + 1e-3) * factor + 0.5))
    if right <= left or bottom <= top:
        raise Error("Clipped area is either empty or outside the resulting image")
    cropped = image.crop((left, top, right, bottom))

    path = kwargs.get("path")
    kind = _recorded_clip_format(kwargs)
    encoded = io.BytesIO()
    if kind == "jpeg":
        quality = kwargs.get("quality")
        cropped.convert("RGB").save(
            encoded, "JPEG", quality=80 if quality is None else int(quality)
        )
    else:
        cropped.save(encoded, "PNG")
    data = encoded.getvalue()
    if path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(data)
    return data


@pytest.fixture(autouse=True)
def _undistorted_clip_screenshots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``page.screenshot(clip=...)`` from distorting a page's video recording:
    Chromium resizes the view to the clip for the capture and the screencast films
    that, so a recorded page gets a full-viewport capture cropped to the clip."""
    from playwright.async_api import Page as _AsyncPage

    orig_sync = Page.screenshot
    orig_async = _AsyncPage.screenshot

    def sync_screenshot(self: Page, **kwargs: Any) -> bytes:
        viewport_kwargs = _recorded_clip_capture(self, kwargs)
        if viewport_kwargs is None:
            return orig_sync(self, **kwargs)
        return _crop_recorded_clip(orig_sync(self, **viewport_kwargs), self, kwargs)

    async def async_screenshot(self: Any, **kwargs: Any) -> bytes:
        viewport_kwargs = _recorded_clip_capture(self, kwargs)
        if viewport_kwargs is None:
            return await orig_async(self, **kwargs)
        return _crop_recorded_clip(await orig_async(self, **viewport_kwargs), self, kwargs)

    monkeypatch.setattr(Page, "screenshot", sync_screenshot)
    monkeypatch.setattr(_AsyncPage, "screenshot", async_screenshot)


@pytest.fixture
def runner_id(live_server: str) -> str:
    """Token-bound id of the runner spawned by :func:`live_server`.

    Read from the module-level state ``live_server`` populates. Tests that
    create a session from a custom bundle (not the default ``hello_world``)
    bind it to this runner via ``PATCH /v1/sessions``.

    :param live_server: Ensures the runner is up and ``_server_state`` is set.
    :returns: The runner id, e.g. ``"runner_token_abc123"``.
    """
    return str(_server_state["runner_id"])


@pytest.fixture
def server_pid(live_server: str) -> int:
    """
    PID of the ``omnigent server`` process spawned by
    :func:`live_server`.

    Depends on ``live_server`` to guarantee the process is running.
    Used by tests that need to manipulate the process tree (e.g.
    killing the runner child to trigger the stale-stream banner).

    :param live_server: Ensures the server is started.
    :returns: OS process id.
    """
    return int(_server_state["pid"])


# ---------------------------------------------------------------------------
# Per-agent chat sessions (message render-parity suite, and reusable beyond it)
#
# ``custom_agent_session`` yields ``(base_url, session_id)`` for a session bound
# to the shared ``live_server`` runner, ready to chat at ``/c/<session_id>``. It
# registers a plain ``openai-agents`` agent (the ``echo_probe`` spec below) —
# the same harness family as ``hello_world`` — fresh, so it stands in for "spin
# up a different agent" without the multi-provider sprawl of the packaged
# ``polly`` / ``debby`` examples.
#
# ``native_claude_session`` is the native-CLI counterpart: it spins up a real
# ``claude-native`` ("Claude Code") wrapper session — the same terminal-first
# spec ``omnigent claude`` ships — and yields ``(base_url, session_id)``. The
# runner auto-launches Claude Code in the session terminal on bind, including
# the gateway auth it derives from the runner's own credentials and the
# first-run trust/onboarding pre-accept, so no CLI client is needed. In CI the
# workflow exchanges Databricks OAuth before pytest runs (the same gateway the
# ``hello_world`` / ``echo_probe`` agents authenticate against), so Claude Code
# boots non-interactively. The native render-parity suite drives this fixture.
#
# ``native_codex_session`` is the sibling native-CLI fixture for the
# ``codex-native`` ("Codex") wrapper: it spins up a real Codex wrapper session —
# the same terminal-first spec ``omnigent codex`` ships — and yields
# ``(base_url, session_id)``. The runner auto-launches Codex in the session
# terminal on bind (gateway auth derived from the runner's own credentials +
# first-run pre-accept handled runner-side), exactly like the claude fixture.
# The native codex render-parity suite drives it.
# ---------------------------------------------------------------------------

# A precise-echo agent for mock-backed render-parity tests. Use the strict
# config.yaml parser with spec_version: 1 and executor.config.harness.
_CUSTOM_AGENT_NAME = "echo_probe"
# A separate mock model keeps the empty parity fallback away from other tests.
_CUSTOM_AGENT_MODEL = "render-parity-probe"
_CUSTOM_AGENT_YAML = f"""\
spec_version: 1
name: {_CUSTOM_AGENT_NAME}
prompt: |
  You are a precise echo assistant. The user sends a turn that ends with an
  instruction to reply with one exact token. Reply with that token verbatim
  and nothing else — no preamble, no quotes, no trailing punctuation.

executor:
  model: {_CUSTOM_AGENT_MODEL}
  config:
    harness: openai-agents
"""


def _bind_session_runner(base_url: str, session_id: str, runner_id: str) -> None:
    """PATCH *session_id* onto *runner_id* so ``POST /v1/responses`` dispatches.

    :param base_url: Spawned server base URL, e.g. ``"http://127.0.0.1:51234"``.
    :param session_id: The session/conversation id to bind.
    :param runner_id: The token-bound runner id the session dispatches to.
    """
    bind_session_runner(httpx.patch, base_url, session_id, runner_id, timeout=10.0)


def _create_bundled_session(
    base_url: str, runner_id: str, yaml_text: str, *, operator_authored: bool = False
) -> str:
    """Register a session-scoped agent from *yaml_text* and bind its session.

    HTTP uploads validate user-authored specs. Operator fixtures with Python
    tools or host paths use trusted local registration before creating by id.

    :param base_url: Spawned server base URL.
    :param runner_id: The token-bound runner id to bind.
    :param yaml_text: The agent spec body.
    :param operator_authored: Provision a trusted operator fixture through local stores.
    :returns: The new session/conversation id.
    """

    data = yaml_text.encode()
    bundle_bytes = bundle_files({"config.yaml": data})

    provision = post_operator_session if operator_authored else post_session_bundle
    create = provision(httpx.post, f"{base_url}/v1/sessions", bundle_bytes, timeout=30.0)
    create.raise_for_status()
    session_id = str(create.json()["session_id"])
    _bind_session_runner(base_url, session_id, runner_id)
    return session_id


@pytest.fixture
def custom_agent_session(
    live_server: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """A runner-bound session on the custom ``echo_probe`` agent.

    :param live_server: Spawned server fixture; its runner is reused.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``.
    """
    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    session_id = _create_bundled_session(live_server, runner_id, _CUSTOM_AGENT_YAML)
    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned is not None:
            respawned.terminate()
            respawned.wait(timeout=5)


def _create_native_claude_session(
    base_url: str,
    runner_id: str,
    *,
    terminal_launch_args: list[str] | None = None,
) -> str:
    """Register the ``claude-native`` wrapper agent and bind its session.

    Reuses the exact terminal-first spec ``omnigent claude`` ships
    (:func:`omnigent.harnesses.claude_native.main._materialize_claude_agent_spec`) so the
    fixture never drifts from production, and stamps the same wrapper /
    terminal-first labels (``omnigent.wrapper`` + ``omnigent.ui = terminal``)
    the CLI writes. The spec carries no ``spec_version``, so it is bundled
    under a ``*.yaml`` arcname to route through the omnigent compat translator
    (which preserves ``executor.harness`` + ``terminals:``); a ``config.yaml``
    arcname would hit the strict parser and reject it.

    Binding the session to the runner triggers the runner's claude-native
    auto-bootstrap: it launches Claude Code in the session terminal, derives
    the gateway auth from its own credentials, and pre-accepts the first-run
    trust/onboarding prompts — no CLI client required.

    :param base_url: Spawned server base URL.
    :param runner_id: The token-bound runner id to bind.
    :param terminal_launch_args: Pass-through ``claude`` CLI args persisted on
        the session (``conversations.terminal_launch_args``); the runner threads
        them into the terminal launch before its own bridge/MCP/hook wiring (see
        ``_build_claude_native_base_args`` in ``omnigent/runner/app.py``). Used
        by the plan-mode fixture to pass ``["--permission-mode", "plan"]`` so
        Claude boots into plan mode and reaches for ``ExitPlanMode``. ``None``
        launches with the production defaults.
    :returns: The new session/conversation id.
    """
    metadata: dict[str, object] = {}
    if terminal_launch_args:
        metadata["terminal_launch_args"] = terminal_launch_args
    created = create_native_session(httpx, base_url, harness="claude", metadata=metadata)
    session_id = str(created["session_id"])
    _bind_session_runner(base_url, session_id, runner_id)
    return session_id


@pytest.fixture
def native_claude_session(
    live_server: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """A runner-bound session on the real ``claude-native`` ("Claude Code") wrapper.

    The runner auto-launches Claude Code in the session terminal on bind
    (gateway auth + first-run pre-accept handled runner-side), so the SPA's
    Terminal view attaches to a live Claude Code TUI and its Chat view renders
    the same canonical transcript. Drives the native render-parity suite.

    :param live_server: Spawned server fixture; its runner is reused.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``.
    """
    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    session_id = _create_native_claude_session(live_server, runner_id)
    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned is not None:
            respawned.terminate()
            # Escalate to SIGKILL if the runner ignores SIGTERM, so a wedged
            # process can't raise in teardown and leak / fail unrelated tests
            # (matching terminal_session / seeded_session_pair).
            try:
                respawned.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned.kill()
                respawned.wait(timeout=5)


@pytest.fixture
def native_claude_plan_session(
    live_server: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """A native ``claude-native`` session launched in **plan mode**.

    Identical to :func:`native_claude_session` except the session carries
    ``terminal_launch_args=["--permission-mode", "plan", "--disallowedTools",
    "AskUserQuestion"]`` so the runner boots Claude Code into plan mode *with
    the AskUserQuestion tool removed*. In plan mode Claude researches a task and
    then calls its built-in ``ExitPlanMode`` tool to present the plan for
    approval; that call rides the native ``PermissionRequest`` hook to the
    server, which stamps the ``exit_plan_mode`` extras and publishes an
    elicitation the SPA renders as ``ExitPlanModeReview`` inside an
    ``ApprovalCard``. Drives the Exit-Plan-Mode review e2e
    (``approvals/test_exit_plan_mode.py``).

    The ``--disallowedTools AskUserQuestion`` is the load-bearing flake fix:
    given the deliberately under-specified plan prompt, Claude would otherwise
    sometimes reach for its built-in ``AskUserQuestion`` tool first (to clarify
    the comment text/location) instead of going straight to ``ExitPlanMode``,
    surfacing the *wrong* approval card and timing the test out. Removing the
    tool eliminates that degree of freedom structurally rather than relying on
    the model's sampling. The AskUserQuestion render path keeps its own
    dedicated coverage in ``approvals/test_ask_user_question.py``, so disabling
    it here costs no coverage.

    :param live_server: Spawned server fixture; its runner is reused.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``.
    """
    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    session_id = _create_native_claude_session(
        live_server,
        runner_id,
        terminal_launch_args=[
            "--permission-mode",
            "plan",
            # Remove AskUserQuestion so the under-specified plan prompt can only
            # surface via ExitPlanMode (the card under test), never a clarifying
            # question. See this fixture's docstring + test_exit_plan_mode.py.
            "--disallowedTools",
            "AskUserQuestion",
        ],
    )
    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned is not None:
            respawned.terminate()
            try:
                respawned.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned.kill()
                respawned.wait(timeout=5)


def _create_native_codex_session(
    base_url: str,
    runner_id: str,
    *,
    model: str | None = None,
    labels: dict[str, str] | None = None,
    terminal_launch_args: list[str] | None = None,
) -> str:
    """Register the ``codex-native`` wrapper agent and bind its session.

    Reuses the exact terminal-first spec ``omnigent codex`` ships
    (:func:`omnigent.harnesses.codex_native.main._materialize_codex_agent_spec`) so the
    fixture never drifts from production, and stamps the same wrapper /
    terminal-first labels (``omnigent.wrapper`` + ``omnigent.ui = terminal``)
    the CLI writes. The spec carries no ``spec_version``, so it is bundled
    under a ``*.yaml`` arcname to route through the omnigent compat translator
    (which preserves ``executor.harness`` + ``terminals:``); a ``config.yaml``
    arcname would hit the strict parser and reject it.

    Binding the session to the runner triggers the runner's codex-native
    auto-bootstrap: it launches Codex in the session terminal, derives the
    gateway auth from its own credentials, and pre-accepts the first-run
    trust/onboarding prompts — no CLI client required. ``model=None`` lets the
    configured provider's default model win (matching the seeded codex bundle
    built via ``_build_native_bundle``); tests can pin a specific catalog model
    to exercise model-specific startup behavior.

    :param base_url: Spawned server base URL.
    :param runner_id: The token-bound runner id to bind.
    :param model: Optional Codex model to pin in the wrapper spec.
    :param labels: Extra session labels set at create, before Codex launches.
    :param terminal_launch_args: Codex launch flags, e.g. a permission preset's.
    :returns: The new session/conversation id.
    """
    # Keep workspace session-local; runner-wide cwd changes other file surfaces.
    metadata: dict[str, object] = {"workspace": str(_REPO_ROOT), "labels": labels or {}}
    if terminal_launch_args is not None:
        metadata["terminal_launch_args"] = terminal_launch_args
    created = create_native_session(
        httpx,
        base_url,
        harness="codex",
        model=model,
        metadata=metadata,
    )
    session_id = str(created["session_id"])
    _bind_session_runner(base_url, session_id, runner_id)
    return session_id


@pytest.fixture
def native_codex_session(
    live_server: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """A runner-bound session on the real ``codex-native`` ("Codex") wrapper.

    The runner auto-launches Codex in the session terminal on bind (gateway
    auth + first-run pre-accept handled runner-side), so the SPA's Terminal
    view attaches to a live Codex TUI and its Chat view renders the same
    canonical transcript. Drives the native codex render-parity suite.

    :param live_server: Spawned server fixture; its runner is reused.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``.
    """
    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    session_id = _create_native_codex_session(live_server, runner_id)
    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned is not None:
            respawned.terminate()
            # Escalate to SIGKILL if the runner ignores SIGTERM, so a wedged
            # process can't raise in teardown and leak / fail unrelated tests
            # (matching terminal_session / seeded_session_pair).
            try:
                respawned.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned.kill()
                respawned.wait(timeout=5)


@contextlib.contextmanager
def native_claude_mock_session_context(
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    terminal_launch_args: list[str] | None = None,
) -> Iterator[tuple[str, str]]:
    """A real Claude CLI using an explicitly configured mock provider.

    Workflow-owned runners are already configured. Standalone tests temporarily
    install a mock provider regardless of ambient credential placeholders.
    ``terminal_launch_args`` are persisted on the session and passed to ``claude``.
    Callers request ``claude_managed_settings`` to expose real machine routing.
    """
    validate_native_claude_mock_routing(mock_llm_server_url)
    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    with _temp_omnigent_mock_config(
        mock_llm_server_url, "claude", workflow_owned=bool(_server_state.get("workflow_owned"))
    ):
        # Keep the default create call unchanged; tests/test_ui_fixture_wiring.py pins it.
        launch_args = (
            {} if terminal_launch_args is None else {"terminal_launch_args": terminal_launch_args}
        )
        session_id = _create_native_claude_session(live_server, runner_id, **launch_args)
        try:
            yield (live_server, session_id)
        finally:
            httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
            if respawned is not None:
                respawned.terminate()
                try:
                    respawned.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    respawned.kill()
                    respawned.wait(timeout=5)


@pytest.fixture
def native_claude_mock_session(
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    claude_managed_settings: None,
) -> Iterator[tuple[str, str]]:
    """A real Claude CLI using an explicitly configured mock provider."""
    with native_claude_mock_session_context(
        live_server, mock_llm_server_url, tmp_path_factory
    ) as session:
        yield session


@pytest.fixture
def native_codex_mock_session(
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    request: pytest.FixtureRequest,
) -> Iterator[tuple[str, str]]:
    """A real Codex CLI using an explicitly configured mock provider.

    Workflow-owned runners reuse their startup config; standalone tests install
    a temporary mock provider regardless of ambient credentials. Indirect fixture
    parameters supply session labels before Codex launches.
    """
    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    with _temp_omnigent_mock_config(
        mock_llm_server_url, "codex", workflow_owned=bool(_server_state.get("workflow_owned"))
    ):
        session_id = _create_native_codex_session(
            live_server, runner_id, labels=getattr(request, "param", None)
        )
        try:
            yield (live_server, session_id)
        finally:
            httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
            if respawned is not None:
                respawned.terminate()
                try:
                    respawned.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    respawned.kill()
                    respawned.wait(timeout=5)


@dataclass(frozen=True)
class MockedCodexNativeSession:
    """Session handle for native Codex e2e tests with mocked Responses API."""

    base_url: str
    session_id: str
    sidecar: CodexResponsesSidecar
    restart_server: Callable[[], None]


def _write_mock_codex_provider_config(
    config_home: Path,
    base_url: str,
    *,
    model: str = "mock-model",
) -> None:
    """Write provider config that routes native Codex to the sidecar."""
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "config.yaml").write_text(
        f"""\
providers:
  codex-e2e-mock:
    kind: key
    default: openai
    openai:
      base_url: "{base_url}"
      api_key: "sk-e2e-mock"
      wire_api: responses
      models:
        default: {model}
""",
        encoding="utf-8",
    )


@pytest.fixture
def mocked_native_codex_session(
    built_spa: None,
    tmp_path_factory: pytest.TempPathFactory,
    request: pytest.FixtureRequest,
) -> Iterator[MockedCodexNativeSession]:
    """Spawn native Codex against Codex's mock Responses sidecar.

    This intentionally does not reuse the session-scoped ``live_server``:
    native Codex reads provider config and bridge roots in subprocesses, so
    the mock ``OMNIGENT_CONFIG_HOME`` / ``HOME`` / source ``CODEX_HOME`` must
    be present before the AP server and runner start. Keeping a dedicated
    server prevents those mock-only env vars from affecting unrelated UI tests
    in the same shard.
    """
    if request.config.getoption("--ui-base-url"):
        pytest.skip("mocked native Codex e2e requires an isolated spawned server")

    codex_path = shutil.which("codex")
    if codex_path is None:
        pytest.skip("codex CLI is required for mocked native Codex e2e")
    if not _codex_cli_supports_mocked_app_server(codex_path):
        pytest.skip("codex CLI >= 0.139.0 is required for mocked app-server e2e")

    fixture_param = getattr(request, "param", None)
    model = fixture_param if isinstance(fixture_param, str) else "mock-model"

    try:
        sidecar_bin = build_sidecar_bin()
    except RuntimeError:
        pytest.skip("cargo is required for Codex parity sidecar")

    server_tmp = tmp_path_factory.mktemp("e2e_ui_mocked_codex_server")
    responses = (
        fixture_param
        if isinstance(fixture_param, list)
        else [
            [
                ev_response_created("resp-goal-ui-bootstrap"),
                ev_assistant_message("msg-goal-ui-bootstrap", "E2E_GOAL_BOOTSTRAP"),
                ev_completed("resp-goal-ui-bootstrap"),
            ]
        ]
    )
    sidecar = start_codex_responses_sidecar(
        sidecar_bin,
        server_tmp / "responses.json",
        responses,
    )

    config_home = server_tmp / "config-home"
    source_codex_home = server_tmp / "source-codex-home"
    home_dir = server_tmp / "home"
    state_dir = server_tmp / "codex-native-state"
    artifact_dir = server_tmp / "artifacts"
    for path in (source_codex_home, home_dir, state_dir, artifact_dir):
        path.mkdir(parents=True, exist_ok=True)
    # Reproduce the intermittent production path deterministically: a user
    # hook needs review while the runner's version probe is unparseable. The
    # real Codex binary still handles every non-version invocation.
    (source_codex_home / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "UserPromptSubmit": [
                        {"hooks": [{"type": "command", "command": "/usr/bin/true"}]}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    codex_shim = _write_codex_unknown_version_shim(server_tmp, codex_path)
    _write_mock_codex_provider_config(config_home, sidecar.base_url, model=model)

    port = _find_free_port()
    log_path = server_tmp / "server.log"
    runner_log_path = server_tmp / "runner.log"
    db_path = server_tmp / "test.db"
    agent_yaml_path = server_tmp / "hello_world.yaml"
    agent_yaml_path.write_text(_TEST_AGENT_YAML, encoding="utf-8")

    import secrets as _secrets

    from omnigent.runner.identity import token_bound_runner_id

    binding_token = _secrets.token_urlsafe(32)
    runner_id = token_bound_runner_id(binding_token)
    base_url = f"http://127.0.0.1:{port}"
    shared_env = {
        **os.environ,
        "PYTHONPATH": f"{_REPO_ROOT}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
        "OMNIGENT_CONFIG_HOME": str(config_home),
        "OMNIGENT_CODEX_NATIVE_STATE_DIR": str(state_dir),
        "CODEX_HOME": str(source_codex_home),
        "HOME": str(home_dir),
        "OMNIGENT_CODEX_PATH": str(codex_shim),
    }
    server_env = {
        **shared_env,
        "OMNIGENT_RUNNER_TUNNEL_TOKEN": binding_token,
    }
    runner_env = {
        **shared_env,
        "OMNIGENT_RUNNER_ID": runner_id,
        "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN": binding_token,
        "OMNIGENT_RUNNER_PARENT_PID": str(os.getpid()),
        "RUNNER_SERVER_URL": base_url,
    }

    server_command = [
        sys.executable,
        "-c",
        "import omnigent.server.presence as _p; _p._LEAVE_GRACE_S = 1.0; "
        + "from omnigent.cli import main; main()",
        "server",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--database-uri",
        f"sqlite:///{db_path}",
        "--artifact-location",
        str(artifact_dir),
        "--agent",
        str(agent_yaml_path),
    ]

    log_handle = open(log_path, "w")  # noqa: SIM115
    runner_log_handle = open(runner_log_path, "w")  # noqa: SIM115
    proc: subprocess.Popen[bytes] | None = None
    runner_proc: subprocess.Popen[bytes] | None = None
    session_id: str | None = None

    def _spawn_server() -> subprocess.Popen[bytes]:
        """Start one server generation against the fixture's durable store."""
        return subprocess.Popen(
            server_command,
            env=server_env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )

    def _wait_until_ready(
        server_process: subprocess.Popen[bytes],
        runner_process: subprocess.Popen[bytes],
    ) -> None:
        """Wait until both the server generation and surviving runner are ready."""
        deadline = time.monotonic() + _HEALTH_TIMEOUT_S
        last_error = "not polled yet"
        while time.monotonic() < deadline:
            if server_process.poll() is not None:
                last_error = f"process exited early with code {server_process.returncode}"
                break
            if runner_process.poll() is not None:
                last_error = f"runner exited early with code {runner_process.returncode}"
                break
            try:
                resp = httpx.get(f"{base_url}/health", timeout=2)
                if resp.status_code == 200:
                    status_resp = httpx.get(
                        f"{base_url}/v1/runners/{runner_id}/status",
                        timeout=2,
                    )
                    if status_resp.status_code == 200 and status_resp.json()["online"] is True:
                        return
                    last_error = (
                        f"runner status HTTP {status_resp.status_code}: {status_resp.text[:200]}"
                    )
                else:
                    last_error = f"health HTTP {resp.status_code}: {resp.text[:200]}"
            except (httpx.ConnectError, httpx.ReadError, httpx.TimeoutException) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(_HEALTH_POLL_INTERVAL_S)
        raise RuntimeError(
            f"mocked Codex e2e server did not become healthy within "
            f"{_HEALTH_TIMEOUT_S:.0f}s on {base_url} "
            f"(last_error={last_error}).\n"
            f"Server log at {log_path}:\n"
            f"{log_path.read_text()[-3000:] if log_path.exists() else ''}\n"
            f"Runner log at {runner_log_path}:\n"
            f"{runner_log_path.read_text()[-3000:] if runner_log_path.exists() else ''}"
        )

    try:
        proc = _spawn_server()
        runner_proc = subprocess.Popen(
            [runner_executable(), "-m", "omnigent.runner._entry"],
            env=apply_runner_env(runner_env),
            cwd=compat_runner_cwd(),
            stdout=runner_log_handle,
            stderr=subprocess.STDOUT,
        )
        _wait_until_ready(proc, runner_proc)

        session_id = _create_native_codex_session(base_url, runner_id, model=model)

        def _restart_server() -> None:
            """Recycle only the server, preserving the runner and Codex turn."""
            nonlocal proc
            assert proc is not None
            assert runner_proc is not None
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            proc = _spawn_server()
            _wait_until_ready(proc, runner_proc)

        yield MockedCodexNativeSession(
            base_url=base_url,
            session_id=session_id,
            sidecar=sidecar,
            restart_server=_restart_server,
        )
    finally:
        if session_id is not None:
            with contextlib.suppress(httpx.HTTPError):
                httpx.delete(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
        if runner_proc is not None and runner_proc.poll() is None:
            runner_proc.send_signal(signal.SIGTERM)
            try:
                runner_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                runner_proc.kill()
                runner_proc.wait(timeout=5)
        if proc is not None and proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        runner_log_handle.close()
        log_handle.close()
        sidecar.close()


# ---------------------------------------------------------------------------
# ``native_cursor_session`` is the sibling native-CLI fixture for the
# ``cursor-native`` ("Cursor") wrapper: it spins up a real Cursor wrapper
# session — the same terminal-first spec ``omnigent cursor`` ships — and yields
# ``(base_url, session_id)``. The runner auto-launches ``cursor-agent`` in the
# session terminal on bind (``_auto_create_cursor_terminal`` in
# ``omnigent/runner/app.py``), exactly like the claude/codex fixtures.
#
# Two things differ from claude/codex, both stemming from cursor-agent owning
# its own auth/approval:
#
# * **Auth has NO Databricks-gateway path.** cursor-agent talks only to
#   Cursor's backend, so it does not derive auth from the runner's gateway
#   credentials the way Claude Code / Codex do. It authenticates from the
#   ambient ``cursor-agent login`` (``$HOME/.cursor``, inherited by the runner)
#   or an ambient ``CURSOR_API_KEY``. The render-parity test is therefore gated
#   to skip when neither the binary nor a usable login is present (CI does not
#   provision a Cursor account by default), so it stays green there while
#   running for real wherever Cursor is logged in.
# * **``-f`` (force/trust) is passed as a launch arg.** cursor-agent blocks on a
#   per-directory "Workspace Trust" prompt and per-tool approval prompts; in a
#   runner-owned tmux pane there is no one to answer them, so the TUI would
#   hang. ``-f`` (Cursor's force/yolo flag) clears both. It is threaded through
#   ``terminal_launch_args`` exactly as the plan-mode claude fixture threads
#   ``--permission-mode``.
# ---------------------------------------------------------------------------


def _create_native_cursor_session(
    base_url: str, runner_id: str, *, launch_args: tuple[str, ...] = ("-f",)
) -> str:
    """Register the ``cursor-native`` wrapper agent and bind its session.

    Reuses the exact terminal-first spec ``omnigent cursor`` ships
    (:func:`omnigent.harnesses.cursor_native.main._materialize_cursor_agent_spec`) so the
    fixture never drifts from production, and stamps the same wrapper /
    terminal-first labels (``omnigent.wrapper`` + ``omnigent.ui = terminal``)
    the CLI writes. The spec carries no ``spec_version``, so it is bundled
    under a ``*.yaml`` arcname to route through the omnigent compat translator
    (which preserves ``executor.harness`` + ``terminals:``); a ``config.yaml``
    arcname would hit the strict parser and reject it.

    Binding the session to the runner triggers the runner's cursor-native
    auto-bootstrap (:func:`omnigent.runner.app._auto_create_cursor_terminal`):
    it launches ``cursor-agent`` in the session terminal — with the ``-f``
    force/trust arg threaded via ``terminal_launch_args`` so the unattended
    tmux pane never blocks on Cursor's workspace-trust / per-tool prompts — and
    starts the forwarder that mirrors the TUI transcript back as conversation
    items.

    :param base_url: Spawned server base URL.
    :param runner_id: The token-bound runner id to bind.
    :returns: The new session/conversation id.
    """
    # An empty launch_args enables approval prompts; the default trusts the workspace.
    created = create_native_session(
        httpx,
        base_url,
        harness="cursor",
        metadata={"workspace": str(_REPO_ROOT), "terminal_launch_args": list(launch_args)},
    )
    session_id = str(created["session_id"])
    _bind_session_runner(base_url, session_id, runner_id)
    return session_id


def _create_native_goose_session(base_url: str, runner_id: str) -> str:
    """Register the ``goose-native`` wrapper agent and bind its session.

    Mirrors :func:`_create_native_cursor_session`: reuses the exact terminal-first
    spec ``omnigent goose`` ships
    (:func:`omnigent.harnesses.goose_native.main._materialize_goose_agent_spec`) and stamps the
    same wrapper / terminal-first labels. Binding triggers the runner's
    goose-native auto-bootstrap
    (:func:`omnigent.runner.app._auto_create_goose_terminal`), which launches
    ``goose session`` in the session terminal and starts the forwarder that
    mirrors the TUI transcript back as conversation items. Goose's tool-approval
    gating is its own ``GOOSE_MODE`` (no ``-f`` equivalent), so no launch args.

    :param base_url: Spawned server base URL.
    :param runner_id: The token-bound runner id to bind.
    :returns: The new session/conversation id.
    """
    created = create_native_session(
        httpx,
        base_url,
        harness="goose",
        metadata={"workspace": str(_REPO_ROOT)},
    )
    session_id = str(created["session_id"])
    _bind_session_runner(base_url, session_id, runner_id)
    return session_id


@pytest.fixture
def native_goose_session(
    live_server: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """A runner-bound session on the real ``goose-native`` ("Goose") wrapper.

    The runner auto-launches ``goose session`` in the session terminal on bind,
    so the SPA's Terminal view attaches to a live Goose TUI and its Chat view
    renders the same canonical transcript. Drives the goose render-parity suite.

    :param live_server: Spawned server fixture; its runner is reused.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``.
    """
    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    session_id = _create_native_goose_session(live_server, runner_id)
    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned is not None:
            respawned.terminate()
            try:
                respawned.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned.kill()
                respawned.wait(timeout=5)


def _create_native_kiro_session(base_url: str, runner_id: str) -> str:
    """Register the ``kiro-native`` wrapper agent and bind its session.

    Mirrors :func:`_create_native_goose_session`: reuses the terminal-first spec
    ``omnigent kiro`` ships
    (:func:`omnigent.harnesses.kiro_native.main._materialize_kiro_agent_spec`) and stamps the
    same wrapper / terminal-first labels. Binding triggers the runner's
    kiro-native auto-bootstrap
    (:func:`omnigent.runner.app._auto_create_kiro_terminal`), which launches the
    ``kiro-cli`` TUI in the session terminal and starts the forwarder that mirrors
    the TUI transcript back as conversation items.

    :param base_url: Spawned server base URL.
    :param runner_id: The token-bound runner id to bind.
    :returns: The new session/conversation id.
    """
    created = create_native_session(
        httpx,
        base_url,
        harness="kiro",
        metadata={"workspace": str(_REPO_ROOT)},
    )
    session_id = str(created["session_id"])
    _bind_session_runner(base_url, session_id, runner_id)
    return session_id


@pytest.fixture
def native_kiro_session(
    live_server: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """A runner-bound session on the real ``kiro-native`` ("Kiro") wrapper.

    The runner auto-launches the ``kiro-cli`` TUI in the session terminal on bind,
    so the SPA's Terminal view attaches to a live Kiro TUI and its Chat view
    renders the same canonical transcript. Drives the kiro render-parity suite.

    :param live_server: Spawned server fixture; its runner is reused.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``.
    """
    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    session_id = _create_native_kiro_session(live_server, runner_id)
    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned is not None:
            respawned.terminate()
            try:
                respawned.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned.kill()
                respawned.wait(timeout=5)


def _create_native_hermes_session(base_url: str, runner_id: str) -> str:
    """Register the ``hermes-native`` wrapper agent and bind its session.

    Mirrors :func:`_create_native_goose_session`: reuses the exact terminal-first
    spec ``omnigent hermes`` ships
    (:func:`omnigent.harnesses.hermes_native.main._materialize_hermes_agent_spec`) and stamps the
    same wrapper / terminal-first labels. Binding triggers the runner's
    hermes-native auto-bootstrap
    (:func:`omnigent.runner.app._auto_create_hermes_terminal`), which launches the
    ``hermes`` TUI in the session terminal and starts the forwarder that mirrors
    the TUI transcript back as conversation items.

    :param base_url: Spawned server base URL.
    :param runner_id: The token-bound runner id to bind.
    :returns: The new session/conversation id.
    """
    created = create_native_session(
        httpx,
        base_url,
        harness="hermes",
        metadata={"workspace": str(_REPO_ROOT)},
    )
    session_id = str(created["session_id"])
    _bind_session_runner(base_url, session_id, runner_id)
    return session_id


@pytest.fixture
def native_hermes_session(
    live_server: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """A runner-bound session on the real ``hermes-native`` ("Hermes") wrapper.

    The runner auto-launches the ``hermes`` TUI in the session terminal on bind,
    so the SPA's Terminal view attaches to a live Hermes TUI and its Chat view
    renders the same canonical transcript. Drives the hermes render-parity suite.

    :param live_server: Spawned server fixture; its runner is reused.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``.
    """
    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    session_id = _create_native_hermes_session(live_server, runner_id)
    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned is not None:
            respawned.terminate()
            try:
                respawned.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned.kill()
                respawned.wait(timeout=5)


@pytest.fixture
def native_cursor_session(
    live_server: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """A runner-bound session on the real ``cursor-native`` ("Cursor") wrapper.

    The runner auto-launches ``cursor-agent`` in the session terminal on bind
    (ambient ``cursor-agent login`` / ``CURSOR_API_KEY`` auth + ``-f`` trust
    handled runner-side), so the SPA's Terminal view attaches to a live Cursor
    TUI and its Chat view renders the same canonical transcript. Drives the
    native cursor render-parity suite.

    :param live_server: Spawned server fixture; its runner is reused.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``.
    """
    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    session_id = _create_native_cursor_session(live_server, runner_id)
    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned is not None:
            respawned.terminate()
            # Escalate to SIGKILL if the runner ignores SIGTERM, so a wedged
            # process can't raise in teardown and leak / fail unrelated tests
            # (matching terminal_session / seeded_session_pair).
            try:
                respawned.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned.kill()
                respawned.wait(timeout=5)


@pytest.fixture
def native_cursor_approval_session(
    live_server: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """A ``cursor-native`` session launched WITHOUT ``-f`` (prompts fire).

    Identical to :func:`native_cursor_session` but omits the force/trust flag,
    so ``cursor-agent`` raises its real per-tool approval prompts. The runner-
    side mirror (:mod:`omnigent.harnesses.cursor_native.permissions`) surfaces those as
    web ``response.elicitation_request`` cards — what the approval-ordering test
    drives. The first-run workspace-trust modal is dismissed by the executor's
    inject path on the first composer turn.

    :param live_server: Spawned server fixture; its runner is reused.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``.
    """
    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    session_id = _create_native_cursor_session(live_server, runner_id, launch_args=())
    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned is not None:
            respawned.terminate()
            try:
                respawned.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned.kill()
                respawned.wait(timeout=5)


def _create_native_pi_session(base_url: str, runner_id: str) -> str:
    """Launch the same terminal-first Pi wrapper as `omnigent pi`."""
    created = create_native_session(
        httpx, base_url, harness="pi", metadata={"workspace": str(_REPO_ROOT)}
    )
    session_id = str(created["session_id"])
    try:
        _bind_session_runner(base_url, session_id, runner_id)
    except BaseException:
        with contextlib.suppress(httpx.HTTPError):
            httpx.delete(f"{base_url}/v1/sessions/{session_id}", timeout=10)
        raise
    return session_id


@pytest.fixture
def native_pi_mock_session(
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """Real Pi CLI and extension, with only model responses scripted locally.

    The prepared environment already supplies an Anthropic mock provider.
    Standalone runs use the same provider config as the Claude mock fixture.
    """
    from tests.e2e._harness_probes import cli_unavailable_reason

    if reason := cli_unavailable_reason("pi"):
        pytest.skip(reason)
    if shutil.which("tmux") is None:
        pytest.skip("Pi recording needs tmux on PATH")

    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    try:
        with _temp_omnigent_mock_config(
            mock_llm_server_url, "claude", workflow_owned=bool(_server_state.get("workflow_owned"))
        ):
            session_id = _create_native_pi_session(live_server, str(_server_state["runner_id"]))
            try:
                yield live_server, session_id
            finally:
                httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10)
    finally:
        if respawned is not None:
            respawned.terminate()
            try:
                respawned.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned.kill()
                respawned.wait(timeout=5)

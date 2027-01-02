"""Tests for the native Claude Code hook command."""

from __future__ import annotations

import io
import itertools
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from omnigent._platform import stable_user_id
from omnigent.harnesses.claude_native import hook as claude_native_hook
from omnigent.harnesses.claude_native.bridge import (
    OBSERVER_HOOK_STDERR_FILE,
    ClaudeNativeHookInterpreterMismatchError,
    approval_wait_is_fresh,
    approval_wait_marker_path,
    build_hook_settings,
    prepare_bridge_dir,
    read_active_session_id,
    read_transcript_path,
    record_hook_event,
    update_permission_hook_auth_headers,
    validate_claude_hook_interpreter_compatibility,
    write_active_session_id,
)
from omnigent.native import native_policy_hook, policy_allow_cache
from omnigent.native.elicitation_reattach import PRE_RESOLVED_ELICITATION_TTL_S
from omnigent.server_rejection import BAN_DETAIL
from omnigent.telemetry.request_headers import client_user_agent
from tests._helpers.child_questions import question_family
from tests.native_hook_helpers import make_failing_client, make_verdict_client

# Hook commands run with a pinned PATH export whose directories may contain
# "python" in their names; interpreter checks apply to the command body.
_PATH_EXPORT_RE = re.compile(r"PATH=(?:'[^']*'|[^;])*; export PATH; ")


def _command_without_pinned_path(command: str) -> str:
    """The hook command with its ``PATH=...; export PATH;`` prefixes removed."""
    return _PATH_EXPORT_RE.sub("", command)


@pytest.fixture(autouse=True)
def _trust_tmp_bridge_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    Treat each test's temp dir as the Claude bridge root.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp directory.
    :returns: None.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path)


def test_wsl_rejects_windows_native_claude_for_hook_interpreter() -> None:
    """WSL must fail before Windows Claude Code reaches its incompatible hook."""
    path = "/mnt/c/Users/example/AppData/Roaming/npm/claude.cmd"

    with pytest.raises(ClaudeNativeHookInterpreterMismatchError, match="WSL-native"):
        validate_claude_hook_interpreter_compatibility(path, wsl=True)

    with pytest.raises(ClaudeNativeHookInterpreterMismatchError):
        validate_claude_hook_interpreter_compatibility("/opt/claude/claude.exe", wsl=True)


@pytest.mark.parametrize(
    ("path", "wsl"),
    [
        ("/home/example/.local/bin/claude", True),
        ("/usr/local/bin/claude", False),
        ("/Applications/Claude/bin/claude", False),
        ("C:/Users/example/AppData/Roaming/npm/claude.cmd", False),
    ],
    ids=["wsl-native-claude", "linux", "macos", "windows"],
)
def test_claude_hook_interpreter_check_allows_compatible_platforms(path: str, wsl: bool) -> None:
    """Only the WSL runner plus Windows-native CLI combination is rejected."""
    validate_claude_hook_interpreter_compatibility(path, wsl=wsl)


@pytest.mark.parametrize(
    ("path", "head"),
    [
        ("/mnt/c/dev/myproject/node_modules/.bin/claude", b"\x7fELF\x02\x01\x01"),
        ("/mnt/c/dev/myproject/.venv/bin/claude", b"#!/usr/bin/env node\n"),
    ],
    ids=["elf-binary", "shebang-script"],
)
def test_wsl_allows_posix_binary_checked_out_on_a_windows_mount(path: str, head: bytes) -> None:
    """
    A real Linux binary living under /mnt/<drive> must not be rejected.

    Regression guard for a false-positive: /mnt/<drive> is also where a repo
    checked out on a Windows-mounted drive puts its own
    ``node_modules/.bin/claude`` shim or a vendored interpreter. The mount
    location alone is not a reliable Windows-native signal for an
    extensionless path -- only the file's own magic bytes (ELF header or a
    ``#!`` shebang) or a recognized Windows extension are.
    """
    validate_claude_hook_interpreter_compatibility(path, wsl=True, read_head=lambda _p: head)


@pytest.mark.parametrize(
    ("head", "case_id"),
    [
        (b"MZ\x90\x00", "pe-header"),
        (b"", "unreadable"),
    ],
    ids=["pe-header", "unreadable"],
)
def test_wsl_rejects_extensionless_windows_binary_under_a_mount(head: bytes, case_id: str) -> None:
    """
    An extensionless Windows PE binary under /mnt/<drive> is still rejected.

    Confirms the magic-byte check is a real gate rather than a blanket allow
    for every /mnt/<drive> path: a PE header ('MZ') -- or a file this check
    can't even read -- keeps the original reject-by-default behavior for
    this ambiguous, extensionless case.
    """
    del case_id
    path = "/mnt/c/Users/example/AppData/Roaming/npm/claude"

    with pytest.raises(ClaudeNativeHookInterpreterMismatchError, match="WSL-native"):
        validate_claude_hook_interpreter_compatibility(path, wsl=True, read_head=lambda _p: head)


def test_session_start_hook_records_transcript_state_without_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    SessionStart records Claude state without printing hook output.

    This fails if the ``omnigent claude`` hook reintroduces
    ``systemMessage`` output, which Claude renders with the noisy
    ``SessionStart:startup says:`` prefix.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    payload = {
        "hook_event_name": "SessionStart",
        "transcript_path": str(transcript_path),
    }
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(
        [
            "--bridge-dir",
            str(bridge_dir),
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out == ""
    assert captured.err == ""
    assert read_transcript_path(bridge_dir) == transcript_path


def test_session_start_hook_emits_conversation_url_system_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    SessionStart emits Claude hook output when a conversation URL exists.

    This fails if ``omnigent claude`` stops routing the web URL
    through Claude's hook output path, leaving users with no startup
    pointer back to the Omnigent conversation.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_abc",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    transcript_path = tmp_path / "session.jsonl"
    build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:8787")
    payload = {
        "hook_event_name": "SessionStart",
        "transcript_path": str(transcript_path),
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(
        [
            "--bridge-dir",
            str(bridge_dir),
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert json.loads(captured.out) == {
        "systemMessage": "Open this session in Omnigent: http://127.0.0.1:8787/c/conv_abc"
    }
    assert captured.err == ""
    assert read_transcript_path(bridge_dir) == transcript_path


def test_session_start_hook_maps_workspace_hosted_server_to_ui_mount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    SessionStart links to the SPA mount for workspace-hosted servers.

    ``ap_server_url`` is the API proxy base (``/api/2.0/omnigent``);
    pointing the "Open this session" message there returns JSON, not
    the web UI. The message must land on the ``/omnigent`` SPA mount
    with the ``?o=<org>`` selector — matching the CLI's ``Web UI:``
    line and the tmux status bar.
    """
    from omnigent.cli_auth import store_databricks_auth

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        "omnigent.cli_auth._token_file_path",
        lambda: tmp_path / "auth_tokens.json",
    )
    server = "https://example.databricks.com/api/2.0/omnigent"
    store_databricks_auth(
        server,
        "https://example.databricks.com",
        org_id="2850744067564480",
    )
    bridge_dir = prepare_bridge_dir(
        "conv_abc",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    build_hook_settings(bridge_dir, ap_server_url=server)
    payload = {
        "hook_event_name": "SessionStart",
        "transcript_path": str(tmp_path / "session.jsonl"),
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert json.loads(captured.out) == {
        "systemMessage": (
            "Open this session in Omnigent: "
            "https://example.databricks.com/omnigent/c/conv_abc?o=2850744067564480"
        )
    }


@pytest.mark.parametrize("as_role", [False, True], ids=["ordinary", "role"])
def test_clear_session_start_hook_rotates_before_printing_conversation_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    as_role: bool,
) -> None:
    """
    ``/clear`` SessionStart prints the URL for the replacement Omnigent session.

    Claude renders hook stdout immediately, before the background
    forwarder can poll the hook log. This test fails if the banner
    regresses to the launch conversation URL after ``/clear``, or if the
    replacement loses the old session's title or project.
    """
    role_labels = (
        {
            "omnigent.project_identity_id": "identity_role",
            "omnigent.role_approval_required": "1",
            "omnigent.role_continuation_source": "conv_old",
        }
        if as_role
        else {}
    )
    requests: list[tuple[str, str, dict[str, object] | None]] = []

    class _FakeHttpxClient:
        """
        Minimal sync HTTP client stub for clear-session rotation.

        :param headers: Headers passed to :class:`httpx.Client`.
        :param timeout: Timeout passed to :class:`httpx.Client`.
        """

        captured_timeouts: list[object] = []
        captured_trust_env: list[object] = []

        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            """
            Capture constructor inputs.

            :param headers: HTTP headers for AP.
            :param timeout: HTTP timeout object.
            :returns: None.
            """
            del headers
            self.captured_timeouts.append(timeout)
            self.captured_trust_env.append(_kwargs.get("trust_env"))

        def __enter__(self) -> _FakeHttpxClient:
            """
            Enter the context manager.

            :returns: This fake client.
            """
            return self

        def __exit__(self, *args: object) -> None:
            """
            Exit the context manager.

            :param args: Exception details.
            :returns: None.
            """
            del args

        def get(self, url: str) -> object:
            """
            Return the old session snapshot.

            :param url: Target Omnigent URL.
            :returns: HTTP response object.
            """
            import httpx

            requests.append(("GET", url, None))
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "labels": {
                        "omnigent.claude_native.bridge_id": "bridge_shared",
                        **role_labels,
                    },
                    "title": "Fix login flow",
                    "project_id": "proj_alpha",
                },
                request=httpx.Request("GET", url),
            )

        def post(self, url: str, *, json: dict[str, object]) -> object:
            """
            Create the replacement session or transfer the terminal.

            :param url: Target Omnigent URL.
            :param json: Request JSON body.
            :returns: HTTP response object.
            """
            import httpx

            requests.append(("POST", url, json))
            if url == "http://127.0.0.1:8787/v1/sessions":
                return httpx.Response(
                    201,
                    json={"id": "conv_new"},
                    request=httpx.Request("POST", url),
                )
            return httpx.Response(
                200,
                json={"id": "terminal_claude_main"},
                request=httpx.Request("POST", url),
            )

        def patch(self, url: str, *, json: dict[str, object]) -> object:
            """
            Bind the new session or clear the old runner binding.

            :param url: Target Omnigent URL.
            :param json: Request JSON body.
            :returns: HTTP response object.
            """
            import httpx

            requests.append(("PATCH", url, json))
            return httpx.Response(
                200,
                json={"id": "patched"},
                request=httpx.Request("PATCH", url),
            )

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(native_policy_hook.httpx, "Client", _FakeHttpxClient)
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": "Bearer xyz"},
    )
    payload = {
        "hook_event_name": "SessionStart",
        "source": "clear",
        "transcript_path": str(tmp_path / "session.jsonl"),
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert json.loads(captured.out) == {
        "systemMessage": "Open this session in Omnigent: http://127.0.0.1:8787/c/conv_new"
    }
    assert captured.err == ""
    assert requests == [
        ("GET", "http://127.0.0.1:8787/v1/sessions/conv_old", None),
        (
            "POST",
            "http://127.0.0.1:8787/v1/sessions",
            {
                "agent_id": "ag_claude",
                "labels": {
                    "omnigent.claude_native.bridge_id": "bridge_shared",
                    **role_labels,
                },
                "title": "Fix login flow",
                "project_id": "proj_alpha",
                "workspace": None,
                "git": None,
            },
        ),
        ("PATCH", "http://127.0.0.1:8787/v1/sessions/conv_new", {"runner_id": "runner_one"}),
        (
            "POST",
            (
                "http://127.0.0.1:8787/v1/sessions/conv_old/resources/"
                "terminals/terminal_claude_main/transfer"
            ),
            {"target_session_id": "conv_new"},
        ),
        (
            "PATCH",
            "http://127.0.0.1:8787/v1/sessions/conv_old",
            {
                "runner_id": "",
                "labels": {"omnigent.claude_native.bridge_id": "conv_old-cleared"},
            },
        ),
    ]
    recorded = (bridge_dir / "hooks.jsonl").read_text(encoding="utf-8")
    assert '"omnigent_clear_rotated_to":"conv_new"' in recorded
    # Loopback rotations must bypass ambient proxies, or they fail closed.
    assert _FakeHttpxClient.captured_trust_env == [False]
    # The /clear rotation gates Claude's welcome banner and must fail
    # fast — it uses _SESSION_ROTATION_TIMEOUT_S, NOT the day-long
    # permission long-poll budget. If this regresses to
    # _PERMISSION_TIMEOUT_S (86400) an unresponsive Omnigent server would hang
    # the banner for a full day instead of returning None so the
    # background forwarder can rotate.
    rotation_timeout = _FakeHttpxClient.captured_timeouts[0]
    assert isinstance(rotation_timeout, httpx.Timeout)
    assert rotation_timeout.read == claude_native_hook._SESSION_ROTATION_TIMEOUT_S


def test_clear_session_start_hook_stops_when_the_unfiled_retry_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A rejected unfiled retry leaves the pane on its old session.

    The hook returns ``None`` so the background forwarder can rotate later; it
    must not transfer the terminal or repoint the bridge after the failure.
    """
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Mock rotation endpoints whose creates are all rejected.

        :param request: Incoming request.
        :returns: Canned Omnigent response.
        """
        requests.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "title": "Fix login flow",
                    "project_id": "proj_foreign",
                },
            )
        if request.method == "POST" and request.url.path == "/v1/sessions":
            body = json.loads(request.content)
            status = 404 if "project_id" in body else 503
            return httpx.Response(status, json={"error": {"message": "rejected"}})
        return httpx.Response(200, json={"id": "ok"})

    real_client = httpx.Client
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(transport=transport, **kwargs)
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_old", bridge_id="bridge_shared", workspace=tmp_path)
    build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:8787")

    assert claude_native_hook._rotate_session_on_clear(bridge_dir) is None

    assert requests == [
        ("GET", "/v1/sessions/conv_old"),
        ("POST", "/v1/sessions"),
        ("POST", "/v1/sessions"),
    ]
    assert read_active_session_id(bridge_dir) == "conv_old"
    assert "Omnigent rotation failed" in capsys.readouterr().err


def test_fork_session_start_hook_forks_before_printing_conversation_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    Claude ``/fork`` SessionStart prints the URL for the forked Omnigent session.

    Claude reports ``/fork``/``/branch`` as ``SessionStart`` with
    ``source=resume``. This test fails if the hook no longer detects
    the branch marker, forks AP, transfers the terminal, and points the
    welcome banner at the forked session.
    """
    requests: list[tuple[str, str, dict[str, object] | None]] = []

    class _FakeHttpxClient:
        """
        Minimal sync HTTP client stub for fork-session rotation.

        :param headers: Headers passed to :class:`httpx.Client`.
        :param timeout: Timeout passed to :class:`httpx.Client`.
        """

        captured_timeouts: list[object] = []
        captured_trust_env: list[object] = []

        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            """
            Capture constructor inputs.

            :param headers: HTTP headers for AP.
            :param timeout: HTTP timeout object.
            :returns: None.
            """
            del headers
            self.captured_timeouts.append(timeout)
            self.captured_trust_env.append(_kwargs.get("trust_env"))

        def __enter__(self) -> _FakeHttpxClient:
            """
            Enter the context manager.

            :returns: This fake client.
            """
            return self

        def __exit__(self, *args: object) -> None:
            """
            Exit the context manager.

            :param args: Exception details.
            :returns: None.
            """
            del args

        def get(self, url: str) -> object:
            """
            Return the old session snapshot.

            :param url: Target Omnigent URL.
            :returns: HTTP response object.
            """
            import httpx

            requests.append(("GET", url, None))
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "labels": {"omnigent.claude_native.bridge_id": "bridge_shared"},
                },
                request=httpx.Request("GET", url),
            )

        def post(self, url: str, *, json: dict[str, object]) -> object:
            """
            Fork the Omnigent session or transfer the terminal.

            :param url: Target Omnigent URL.
            :param json: Request JSON body.
            :returns: HTTP response object.
            """
            import httpx

            requests.append(("POST", url, json))
            if url == "http://127.0.0.1:8787/v1/sessions/conv_old/fork":
                return httpx.Response(
                    201,
                    json={"id": "conv_fork"},
                    request=httpx.Request("POST", url),
                )
            return httpx.Response(
                200,
                json={"id": "terminal_claude_main"},
                request=httpx.Request("POST", url),
            )

        def patch(self, url: str, *, json: dict[str, object]) -> object:
            """
            Bind the forked session or clear the old runner binding.

            :param url: Target Omnigent URL.
            :param json: Request JSON body.
            :returns: HTTP response object.
            """
            import httpx

            requests.append(("PATCH", url, json))
            return httpx.Response(
                200,
                json={"id": "patched"},
                request=httpx.Request("PATCH", url),
            )

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(native_policy_hook.httpx, "Client", _FakeHttpxClient)
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": "Bearer xyz"},
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude_old",
        },
    )
    transcript_path = tmp_path / "fork.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "attachment",
                "timestamp": "2026-05-27T22:53:13.245Z",
                "sessionId": "claude_fork",
                "forkedFrom": {"sessionId": "claude_old"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(claude_native_hook.time, "time", lambda: 1779922393.245)
    payload = {
        "hook_event_name": "SessionStart",
        "source": "resume",
        "session_id": "claude_fork",
        "session_title": "hello",
        "transcript_path": str(transcript_path),
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert json.loads(captured.out) == {
        "systemMessage": "Open this session in Omnigent: http://127.0.0.1:8787/c/conv_fork"
    }
    assert captured.err == ""
    assert requests == [
        ("GET", "http://127.0.0.1:8787/v1/sessions/conv_old", None),
        ("POST", "http://127.0.0.1:8787/v1/sessions/conv_old/fork", {}),
        (
            "PATCH",
            "http://127.0.0.1:8787/v1/sessions/conv_fork",
            {"labels": {"omnigent.claude_native.bridge_id": "bridge_shared"}},
        ),
        ("PATCH", "http://127.0.0.1:8787/v1/sessions/conv_fork", {"runner_id": "runner_one"}),
        (
            "POST",
            (
                "http://127.0.0.1:8787/v1/sessions/conv_old/resources/"
                "terminals/terminal_claude_main/transfer"
            ),
            {"target_session_id": "conv_fork"},
        ),
        ("PATCH", "http://127.0.0.1:8787/v1/sessions/conv_old", {"runner_id": ""}),
    ]
    recorded = (bridge_dir / "hooks.jsonl").read_text(encoding="utf-8")
    assert '"omnigent_previous_claude_session_id":"claude_old"' in recorded
    assert '"omnigent_claude_session_was_seen":false' in recorded
    assert '"omnigent_fork_detected":true' in recorded
    assert '"omnigent_fork_rotated_to":"conv_fork"' in recorded
    # Loopback rotations must bypass ambient proxies, or they fail closed.
    assert _FakeHttpxClient.captured_trust_env == [False]
    # The /fork rotation gates Claude's welcome banner and must fail
    # fast — it uses _SESSION_ROTATION_TIMEOUT_S, NOT the day-long
    # permission long-poll budget. If this regresses to
    # _PERMISSION_TIMEOUT_S (86400) an unresponsive Omnigent server would hang
    # the banner for a full day instead of returning None so the
    # background forwarder can fork.
    rotation_timeout = _FakeHttpxClient.captured_timeouts[0]
    assert isinstance(rotation_timeout, httpx.Timeout)
    assert rotation_timeout.read == claude_native_hook._SESSION_ROTATION_TIMEOUT_S


@pytest.mark.parametrize("mode", ["clear", "fork"])
def test_session_rotation_honours_ambient_proxy_for_a_remote_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """A remote-server rotation callback keeps honouring the ambient proxy.

    The loopback branch is covered by the clear/fork rotation tests above; this
    guards the other branch so an unconditional ``trust_env=False`` at either
    rotation call site would fail.
    """
    captured_trust_env: list[object] = []

    class _Client:
        def __init__(self, *, headers: dict[str, str], timeout: object, trust_env: object) -> None:
            del headers, timeout
            captured_trust_env.append(trust_env)

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def get(self, url: str) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "labels": {},
                },
                request=httpx.Request("GET", url),
            )

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            return httpx.Response(200, json={"id": "conv_new"}, request=httpx.Request("POST", url))

        def patch(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            return httpx.Response(200, json={"id": "patched"}, request=httpx.Request("PATCH", url))

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(native_policy_hook.httpx, "Client", _Client)
    bridge_dir = prepare_bridge_dir("conv_old", bridge_id="bridge_shared", workspace=tmp_path)
    build_hook_settings(
        bridge_dir,
        ap_server_url="https://omnigent.example.com",
        ap_auth_headers={"Authorization": "Bearer xyz"},
    )
    write_active_session_id(bridge_dir, "conv_old")

    rotate = {
        "clear": claude_native_hook._rotate_session_on_clear,
        "fork": claude_native_hook._rotate_session_on_fork,
    }[mode]
    assert rotate(bridge_dir) == "conv_new"
    assert captured_trust_env == [True]


def test_resume_session_start_without_branch_marker_does_not_fork(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    Ordinary Claude resumes do not create Omnigent forks.

    This fails if every ``SessionStart source=resume`` starts forking
    Omnigent sessions, which would break normal Claude resume flows.
    """

    class _FailingHttpxClient:
        """
        HTTP client stub that fails if fork detection makes Omnigent calls.

        :param headers: Headers passed to :class:`httpx.Client`.
        :param timeout: Timeout passed to :class:`httpx.Client`.
        """

        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            """
            Capture constructor inputs.

            :param headers: HTTP headers for AP.
            :param timeout: HTTP timeout object.
            :returns: None.
            """
            del headers, timeout

        def __enter__(self) -> _FailingHttpxClient:
            """
            Enter the context manager.

            :returns: This fake client.
            """
            raise AssertionError("ordinary resume should not call AP")

        def __exit__(self, *args: object) -> None:
            """
            Exit the context manager.

            :param args: Exception details.
            :returns: None.
            """
            del args

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(native_policy_hook.httpx, "Client", _FailingHttpxClient)
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:8787")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude_old",
        },
    )
    payload = {
        "hook_event_name": "SessionStart",
        "source": "resume",
        "session_id": "claude_other",
        "transcript_path": str(tmp_path / "resume.jsonl"),
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert json.loads(captured.out) == {
        "systemMessage": "Open this session in Omnigent: http://127.0.0.1:8787/c/conv_old"
    }
    recorded = (bridge_dir / "hooks.jsonl").read_text(encoding="utf-8")
    assert "omnigent_fork_detected" not in recorded
    assert "omnigent_fork_rotated_to" not in recorded


def test_non_session_start_hook_does_not_emit_conversation_url_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    Non-startup hooks remain observational and do not write Claude output.

    This fails if Stop/UserPromptSubmit hooks start producing stdout,
    which Claude could interpret as hook output for events that are only
    supposed to update Omnigent bridge state.
    """
    bridge_dir = tmp_path / "bridge"
    payload = {"hook_event_name": "Stop"}
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(
        [
            "--bridge-dir",
            str(bridge_dir),
            "--conversation-url",
            "http://127.0.0.1:8787/c/conv_abc",
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out == ""
    assert captured.err == ""


@pytest.mark.parametrize(
    "persisted_headers",
    [
        {"Authorization": "Bearer xyz"},
        # The launching CLI's httpx snapshot lowercases its User-Agent.
        {"Authorization": "Bearer xyz", "user-agent": "omnigent-cli/0.22.0 python-httpx/0.28.1"},
    ],
    ids=["title-case-only", "persisted-lowercase-user-agent"],
)
def test_permission_request_hook_posts_to_active_session_from_bridge_config(
    persisted_headers: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    Permission command hook routes to the current active Omnigent session.

    This fails if the hook bakes in the launch conversation id: after
    Claude ``/clear`` rotates the bridge to a new Omnigent session, approval
    requests would still appear on the old conversation.
    """
    posted: dict[str, object] = {}

    class _FakeHttpxClient:
        """
        Minimal sync HTTP client stub for the permission hook.

        :param headers: Headers passed to :class:`httpx.Client`.
        :param timeout: Timeout passed to :class:`httpx.Client`.
        """

        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            """
            Capture constructor inputs.

            :param headers: HTTP headers for AP.
            :param timeout: HTTP timeout object.
            :returns: None.
            """
            posted["headers"] = headers
            posted["timeout"] = timeout

        def __enter__(self) -> _FakeHttpxClient:
            """
            Enter the context manager.

            :returns: This fake client.
            """
            return self

        def __exit__(self, *args: object) -> None:
            """
            Exit the context manager.

            :param args: Exception details.
            :returns: None.
            """
            del args

        def post(self, url: str, *, json: dict[str, object]) -> object:
            """
            Record the outgoing Omnigent request.

            :param url: Target Omnigent URL.
            :param json: Request JSON body.
            :returns: HTTP response object.
            """
            import httpx

            posted["url"] = url
            posted["json"] = json
            return httpx.Response(
                200,
                text='{"hookSpecificOutput":{"hookEventName":"PermissionRequest","permissionDecision":"allow"}}',
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(native_policy_hook.httpx, "Client", _FakeHttpxClient)
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    write_active_session_id(bridge_dir, "conv_new")
    build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers=persisted_headers,
    )
    payload = {"hook_event_name": "PermissionRequest", "tool_name": "Bash"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(
        [
            "permission-request",
            "--bridge-dir",
            str(bridge_dir),
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert posted["url"] == ("http://127.0.0.1:8787/v1/sessions/conv_new/hooks/permission-request")
    sent = posted["json"]
    assert isinstance(sent, dict)
    # The hook payload is forwarded verbatim, plus the minted re-attach
    # id the server uses to re-park the prompt across severed polls.
    assert {k: v for k, v in sent.items() if k != "_omnigent_elicitation_id"} == payload
    assert re.fullmatch(r"elicit_claude_[0-9a-f]{32}", sent["_omnigent_elicitation_id"]), (
        f"re-attach id outside the claude-hook namespace: {sent.get('_omnigent_elicitation_id')!r}"
    )
    # Exactly one User-Agent, the hook process's own, whatever casing was persisted.
    assert posted["headers"] == {"Authorization": "Bearer xyz", "User-Agent": client_user_agent()}
    assert json.loads(captured.out)["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert captured.err == ""


@pytest.mark.parametrize(
    ("url", "expected_trust_env"),
    [
        ("http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request", False),
        (
            "https://omnigents.example.databricksapps.com/v1/sessions/conv_x/hooks/permission-request",
            True,
        ),
    ],
)
def test_post_hook_with_reattach_bypasses_proxy_only_for_loopback(
    monkeypatch: pytest.MonkeyPatch, url: str, expected_trust_env: bool
) -> None:
    """A loopback permission callback bypasses the ambient proxy; a remote one keeps it."""
    captured_trust_env: list[object] = []

    class _Client:
        def __init__(self, **kwargs: object) -> None:
            captured_trust_env.append(kwargs.get("trust_env"))

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def post(self, request_url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            return httpx.Response(
                200,
                text='{"hookSpecificOutput":{"permissionDecision":"allow"}}',
                request=httpx.Request("POST", request_url),
            )

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _Client)

    resp = claude_native_hook._post_hook_with_reattach(url, {}, {}, "claude permission")
    assert resp is not None
    assert resp.status_code == 200
    assert captured_trust_env == [expected_trust_env]


def _prepare_permission_bridge(tmp_path: Path, session_id: str) -> Path:
    """
    Stand up a bridge dir wired for the permission-request hook.

    :param tmp_path: Test-scoped temp directory (already patched as the
        trusted bridge parent by the caller).
    :param session_id: Active Omnigent session id, e.g. ``"conv_x"``.
    :returns: The prepared bridge directory.
    """
    bridge_dir = prepare_bridge_dir(
        session_id,
        bridge_id="bridge_retry",
        workspace=tmp_path,
    )
    build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": "Bearer xyz"},
    )
    return bridge_dir


def test_permission_request_hook_retries_transport_cut_with_same_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A severed long-poll is re-POSTed with the SAME re-attach id.

    This is the proxy-cut path that used to fail-ask into an invisible
    terminal prompt for headless sub-agents: one transport error ended
    the hook. The retry must reuse the minted
    ``_omnigent_elicitation_id`` — a fresh id per attempt would park a
    NEW elicitation and orphan the card the server kept alive through
    the re-park grace.
    """
    attempts: list[dict[str, object]] = []

    class _FlakyHttpxClient:
        """
        Client stub: first POST raises a transport error, second succeeds.

        :param headers: Headers passed to :class:`httpx.Client`.
        :param timeout: Timeout passed to :class:`httpx.Client`.
        """

        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            """
            Accept and discard constructor inputs.

            :param headers: HTTP headers for AP.
            :param timeout: HTTP timeout object.
            :returns: None.
            """
            del headers, timeout

        def __enter__(self) -> _FlakyHttpxClient:
            """
            Enter the context manager.

            :returns: This fake client.
            """
            return self

        def __exit__(self, *args: object) -> None:
            """
            Exit the context manager.

            :param args: Exception details.
            :returns: None.
            """
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            """
            Fail the first attempt at the transport layer, then succeed.

            :param url: Target Omnigent URL.
            :param json: Request JSON body.
            :returns: HTTP 200 with a decision on the second attempt.
            :raises httpx.ReadError: On the first attempt.
            """
            attempts.append(dict(json))
            if len(attempts) == 1:
                raise httpx.ReadError(
                    "proxy severed the long-poll",
                    request=httpx.Request("POST", url),
                )
            return httpx.Response(
                200,
                text=(
                    '{"hookSpecificOutput":{"hookEventName":"PermissionRequest",'
                    '"decision":{"behavior":"allow"}}}'
                ),
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(native_policy_hook.httpx, "Client", _FlakyHttpxClient)
    # Zero backoff keeps the retry loop instant in tests; production
    # waits between attempts.
    monkeypatch.setattr(claude_native_hook, "_PERMISSION_RETRY_INITIAL_BACKOFF_S", 0.0)
    bridge_dir = _prepare_permission_bridge(tmp_path, "conv_retry")
    payload = {"hook_event_name": "PermissionRequest", "tool_name": "Bash"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["permission-request", "--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    assert exit_code == 0
    # 2 = one severed attempt + one successful retry. 1 would mean the
    # transport error fail-asked without retrying (the production bug);
    # 3+ would mean a success was retried.
    assert len(attempts) == 2, f"expected 2 attempts, got {len(attempts)}"
    first_id = attempts[0]["_omnigent_elicitation_id"]
    assert re.fullmatch(r"elicit_claude_[0-9a-f]{32}", str(first_id))
    # Same id on the retry is the whole re-attach contract — a new id
    # would orphan the elicitation the server kept pending.
    assert attempts[1]["_omnigent_elicitation_id"] == first_id
    # The verdict from the successful retry reaches Claude on stdout.
    decision = json.loads(captured.out)["hookSpecificOutput"]["decision"]
    assert decision == {"behavior": "allow"}


def test_permission_request_hook_does_not_retry_rejections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A 4xx from the Omnigent server is a deliberate answer — no retry.

    Retrying a rejection (bad payload, foreign elicitation id) would
    hammer the server with a request it already refused; the hook must
    fail-ask immediately instead.
    """
    attempts: list[str] = []

    class _RejectingHttpxClient:
        """
        Client stub that always returns HTTP 400.

        :param headers: Headers passed to :class:`httpx.Client`.
        :param timeout: Timeout passed to :class:`httpx.Client`.
        """

        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            """
            Accept and discard constructor inputs.

            :param headers: HTTP headers for AP.
            :param timeout: HTTP timeout object.
            :returns: None.
            """
            del headers, timeout

        def __enter__(self) -> _RejectingHttpxClient:
            """
            Enter the context manager.

            :returns: This fake client.
            """
            return self

        def __exit__(self, *args: object) -> None:
            """
            Exit the context manager.

            :param args: Exception details.
            :returns: None.
            """
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            """
            Reject every attempt with HTTP 400.

            :param url: Target Omnigent URL.
            :param json: Request JSON body.
            :returns: HTTP 400 response.
            """
            del json
            attempts.append(url)
            return httpx.Response(
                400,
                text='{"error": "bad payload"}',
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(native_policy_hook.httpx, "Client", _RejectingHttpxClient)
    monkeypatch.setattr(claude_native_hook, "_PERMISSION_RETRY_INITIAL_BACKOFF_S", 0.0)
    bridge_dir = _prepare_permission_bridge(tmp_path, "conv_reject")
    payload = {"hook_event_name": "PermissionRequest", "tool_name": "Bash"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["permission-request", "--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    # Fail-ask contract: exit 0 with no stdout so Claude falls back to
    # its TUI prompt.
    assert exit_code == 0
    assert captured.out == ""
    # 1 = the 4xx was treated as final. 2+ means rejections are being
    # retried, hammering the server with refused requests.
    assert len(attempts) == 1, f"expected a single attempt, got {len(attempts)}"
    assert "rejected" in captured.err


@pytest.mark.parametrize("empty_response", [False, True], ids=["transport-failed", "timed-out"])
def test_permission_request_hook_moves_unforwarded_question_to_chat_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    empty_response: bool,
) -> None:
    """
    An AskUserQuestion the hook can't forward is denied with a chat-text hint.

    Without a decision, Claude leaves the question in its terminal picker
    and the web UI shows only a spinning tool call nobody can answer.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    windows: list[object] = []

    def _no_verdict(*_args: object, **kwargs: object) -> httpx.Response | None:
        windows.append(kwargs.get("answer_window_s"))
        return httpx.Response(200) if empty_response else None

    monkeypatch.setattr(claude_native_hook, "_post_hook_with_reattach", _no_verdict)
    bridge_dir = _prepare_permission_bridge(tmp_path, "conv_ask_lost")
    payload = {
        "hook_event_name": "PermissionRequest",
        "tool_name": "AskUserQuestion",
        "tool_input": {"questions": [{"question": "Which fix?", "options": []}]},
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["permission-request", "--bridge-dir", str(bridge_dir)])

    assert exit_code == 0
    output = json.loads(capsys.readouterr().out)
    assert output["hookSpecificOutput"]["hookEventName"] == "PermissionRequest"
    decision = output["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "deny"
    assert "normal chat message" in decision["message"]
    assert windows == [
        PRE_RESOLVED_ELICITATION_TTL_S - claude_native_hook._QUESTION_ANSWER_WINDOW_MARGIN_S
    ], "a lost question poll keeps retrying only while the server holds its answer"


def test_permission_request_hook_leaves_a_question_settled_in_the_terminal_to_claude(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    An empty 200 flagged as resolved elsewhere means the terminal answered first.

    Claude has already moved past that question, so the hook gives no decision
    instead of the "could not show this question" denial a timeout gets.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")

    def _settled_in_terminal(*_args: object, **_kwargs: object) -> httpx.Response:
        return httpx.Response(200, headers={"X-Omnigent-Elicitation-Resolved-Elsewhere": "1"})

    monkeypatch.setattr(claude_native_hook, "_post_hook_with_reattach", _settled_in_terminal)
    bridge_dir = _prepare_permission_bridge(tmp_path, "conv_ask_terminal")
    payload = {
        "hook_event_name": "PermissionRequest",
        "tool_name": "AskUserQuestion",
        "tool_input": {"questions": [{"question": "Which fix?", "options": []}]},
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["permission-request", "--bridge-dir", str(bridge_dir)])

    assert exit_code == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("empty_response", [False, True], ids=["transport-failed", "timed-out"])
def test_permission_request_hook_leaves_other_unforwarded_tools_to_the_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    empty_response: bool,
) -> None:
    """
    Other tools the hook can't forward still fall back to Claude's own prompt.

    Denying them would block an edit or command the terminal user could
    still approve.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    windows: list[object] = []

    def _no_verdict(*_args: object, **kwargs: object) -> httpx.Response | None:
        windows.append(kwargs.get("answer_window_s"))
        return httpx.Response(200) if empty_response else None

    monkeypatch.setattr(claude_native_hook, "_post_hook_with_reattach", _no_verdict)
    bridge_dir = _prepare_permission_bridge(tmp_path, "conv_bash_lost")
    payload = {"hook_event_name": "PermissionRequest", "tool_name": "Bash"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["permission-request", "--bridge-dir", str(bridge_dir)])

    assert exit_code == 0
    assert capsys.readouterr().out == ""
    assert windows == [None], "other tools keep the bounded retry and terminal fallback"


def test_question_answered_during_silently_dead_poll_reaches_claude(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    An answer submitted as the poll's socket silently dies is still claimed.

    The worst case submits at the poll's start; the hook only re-POSTs when
    its read timeout fires, which must land before the server drops the answer.
    """
    client = _run_scripted_permission_hook(
        tmp_path,
        monkeypatch,
        tool_name="AskUserQuestion",
        script=[("silent", 0.0), ("ok", 0.0)],
    )

    assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert len(client.calls) == 2
    assert client.calls[-1] < PRE_RESOLVED_ELICITATION_TTL_S


def _run_scripted_permission_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tool_name: str,
    script: list[tuple[str, float]],
) -> type:
    """
    Run the permission-request hook for one tool call against a scripted server.

    Backoff sleeps advance the fake clock, so elapsed times match production.

    :param tmp_path: Test-scoped temp directory.
    :param monkeypatch: Patches the bridge root, clock and HTTP client.
    :param tool_name: Claude tool being gated, e.g. ``"AskUserQuestion"``.
    :param script: Per-attempt plan for :func:`_scripted_client`.
    :returns: The scripted client class, whose ``.calls`` holds attempt times.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = _prepare_permission_bridge(tmp_path, "conv_outage")
    payload = {"hook_event_name": "PermissionRequest", "tool_name": tool_name, "tool_input": {}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    client = _scripted_client(script=script, monkeypatch=monkeypatch, sleep_advances_clock=True)
    monkeypatch.setattr(native_policy_hook.httpx, "Client", client)

    exit_code = claude_native_hook.main(["permission-request", "--bridge-dir", str(bridge_dir)])

    assert exit_code == 0
    return client


def test_parked_permission_prompt_takes_the_runner_refreshed_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A prompt parked past its token's lifetime re-parks with the runner's new token.

    The hook cannot mint a token of its own, and resending the expired bearer
    would lose the approval answer.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = _prepare_permission_bridge(tmp_path, "conv_lapse")
    payload = {"hook_event_name": "PermissionRequest", "tool_name": "Read", "tool_input": {}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(native_policy_hook, "policy_hook_reauth", lambda *_args: lambda: None)
    clock = {"t": 0.0}
    monkeypatch.setattr(claude_native_hook.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(
        claude_native_hook.time, "sleep", lambda seconds: clock.update(t=clock["t"] + seconds)
    )
    bearers: list[str] = []

    class _ExpiringTokenClient:
        def __init__(self, *, headers: dict[str, str], **_kwargs: object) -> None:
            self._bearer = headers.get("Authorization", "")

        def __enter__(self) -> _ExpiringTokenClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            bearers.append(self._bearer)
            request = httpx.Request("POST", url)
            if len(bearers) == 1:
                # The poll is held while the token expires and the runner refreshes it.
                clock["t"] += 300.0
                update_permission_hook_auth_headers(bridge_dir, {"Authorization": "Bearer fresh"})
                raise httpx.RemoteProtocolError("gateway cut the held poll", request=request)
            if self._bearer != "Bearer fresh":
                return httpx.Response(403, text="Invalid Token", request=request)
            return httpx.Response(200, json={"ok": True}, request=request)

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _ExpiringTokenClient)

    exit_code = claude_native_hook.main(["permission-request", "--bridge-dir", str(bridge_dir)])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert bearers == ["Bearer xyz", "Bearer xyz", "Bearer fresh"]


def test_parked_permission_prompt_without_a_runner_refresh_mints_its_own_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A parked prompt whose token lapses, with no newer runner snapshot, still mints one.

    A hook launched outside the runner (``omnigent claude``) never sees its
    header snapshot refreshed, so it must keep renewing the way it always has.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = _prepare_permission_bridge(tmp_path, "conv_cli_lapse")
    payload = {"hook_event_name": "PermissionRequest", "tool_name": "Read", "tool_input": {}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    mints: list[int] = []

    def _reauth_factory(
        _server_url: str, headers: dict[str, str]
    ) -> Callable[[], dict[str, str] | None]:
        def _reauth() -> dict[str, str] | None:
            mints.append(1)
            return {**headers, "Authorization": "Bearer minted"}

        return _reauth

    monkeypatch.setattr(native_policy_hook, "policy_hook_reauth", _reauth_factory)
    clock = {"t": 0.0}
    monkeypatch.setattr(claude_native_hook.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(
        claude_native_hook.time, "sleep", lambda seconds: clock.update(t=clock["t"] + seconds)
    )
    bearers: list[str] = []

    class _ExpiringTokenClient:
        def __init__(self, *, headers: dict[str, str], **_kwargs: object) -> None:
            self._bearer = headers.get("Authorization", "")

        def __enter__(self) -> _ExpiringTokenClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            bearers.append(self._bearer)
            request = httpx.Request("POST", url)
            if len(bearers) == 1:
                # The poll is held while the token expires; nothing refreshes the snapshot.
                clock["t"] += 300.0
                raise httpx.RemoteProtocolError("gateway cut the held poll", request=request)
            if self._bearer != "Bearer minted":
                return httpx.Response(403, text="Invalid Token", request=request)
            return httpx.Response(200, json={"ok": True}, request=request)

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _ExpiringTokenClient)

    exit_code = claude_native_hook.main(["permission-request", "--bridge-dir", str(bridge_dir)])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert bearers == ["Bearer xyz", "Bearer xyz", "Bearer minted"]
    assert len(mints) == 1


@pytest.mark.parametrize(
    ("started_from", "server_url", "renewed_with"),
    [
        ({"Authorization": "Bearer old"}, "http://127.0.0.1:8787", "Bearer xyz"),
        (None, "http://127.0.0.1:8787", "Bearer minted"),
        ({"Authorization": "Bearer old"}, "https://other.example.com", "Bearer minted"),
    ],
    ids=["snapshot-rewritten-at-startup", "headers-from-argv", "snapshot-for-another-server"],
)
def test_permission_hook_reauth_takes_only_a_matching_unsent_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    started_from: dict[str, str] | None,
    server_url: str,
    renewed_with: str,
) -> None:
    """The runner's snapshot renews only a hook that started from it, for its own server."""
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = _prepare_permission_bridge(tmp_path, "conv_unsent")
    monkeypatch.setattr(
        native_policy_hook,
        "policy_hook_reauth",
        lambda *_args: lambda: {"Authorization": "Bearer minted"},
    )

    reauth = claude_native_hook._permission_hook_reauth(
        bridge_dir, server_url, {"Authorization": "Bearer old"}, started_from
    )

    renewed = reauth()
    assert renewed is not None and renewed["Authorization"] == renewed_with
    assert reauth() == {"Authorization": "Bearer minted"}, "an unchanged snapshot mints"


def _assert_chat_fallback(stdout: str) -> None:
    """
    Assert the hook denied a question with the ask-in-chat hint.

    :param stdout: Hook stdout.
    """
    assert stdout, "the hook ended without a decision, leaving the question in the terminal"
    decision = json.loads(stdout)["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "deny"
    assert "normal chat message" in decision["message"]


@pytest.mark.parametrize(
    "tool_name",
    ["AskUserQuestion", "Bash"],
    ids=["question", "approval"],
)
def test_permission_request_hook_question_answer_survives_a_server_outage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tool_name: str,
) -> None:
    """
    An answer submitted while the server returns 503s for ~150s reaches Claude.

    The web form shows "Submitted" once the server stores the answer for the
    lost poll, so both questions and approvals keep retrying until recovery.
    """
    floor = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S
    cap = 40
    held = floor + 290.0
    # Nine 503s span about 150 seconds; approvals also survive longer outages.
    failures = 9 if tool_name == "AskUserQuestion" else cap + 1
    script = [("severed", held)] + [("5xx", 0.0)] * failures + [("ok", 0.0)]

    client = _run_scripted_permission_hook(
        tmp_path, monkeypatch, tool_name=tool_name, script=script
    )

    stdout = capsys.readouterr().out
    assert stdout, "the submitted answer never reached Claude"
    assert json.loads(stdout) == {"ok": True}
    assert len(client.calls) == failures + 2
    assert client.calls[-1] - held >= 150.0


@pytest.mark.parametrize("failure", ["5xx", "connect"])
def test_permission_request_hook_never_approves_a_prompt_the_server_never_took(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    """
    A tool approval raised while the server fails ends with no decision.

    The hook must not fail open: once it stops retrying, Claude Code keeps its
    own prompt rather than running the tool when the request deadline ends.
    """
    script = [(failure, 0.0)]

    client = _run_scripted_permission_hook(tmp_path, monkeypatch, tool_name="Bash", script=script)

    assert capsys.readouterr().out == "", "a prompt the server never took must not get a verdict"
    assert client.clock["t"] == pytest.approx(
        claude_native_hook._PERMISSION_TIMEOUT_S - claude_native_hook._PERMISSION_DEADLINE_MARGIN_S
    )


@pytest.mark.parametrize("last_retry", ["5xx", "ok"], ids=["outage-continues", "answer-claimed"])
def test_permission_request_hook_moves_a_question_to_chat_after_its_answer_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    last_retry: str,
) -> None:
    """
    An outage that outlasts the server's stored answer moves the question to chat.

    The last re-POST still lands before the server drops an answer submitted
    when the poll was lost and can claim it; after that the hook denies instead
    of exiting silently.
    """
    held = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S + 290.0
    window_s = PRE_RESOLVED_ELICITATION_TTL_S - claude_native_hook._QUESTION_ANSWER_WINDOW_MARGIN_S
    # A healthy sever retries immediately; later failures back off to the window boundary.
    retries_in_window, since_loss, backoff = 0, 0.0, 1.0
    while since_loss < window_s:
        since_loss = min(since_loss + backoff, window_s)
        backoff = min(backoff * 2, claude_native_hook._PERMISSION_RETRY_MAX_BACKOFF_S)
        retries_in_window += 1
    script = [("severed", held)] + [("5xx", 0.0)] * retries_in_window + [(last_retry, 0.0)]

    client = _run_scripted_permission_hook(
        tmp_path, monkeypatch, tool_name="AskUserQuestion", script=script
    )

    stdout = capsys.readouterr().out
    if last_retry == "ok":
        assert json.loads(stdout) == {"ok": True}
    else:
        _assert_chat_fallback(stdout)
    assert len(client.calls) == 2 + retries_in_window
    last_retry_after_loss = client.calls[-1] - held
    assert last_retry_after_loss < PRE_RESOLVED_ELICITATION_TTL_S
    assert last_retry_after_loss == pytest.approx(
        PRE_RESOLVED_ELICITATION_TTL_S - claude_native_hook._QUESTION_ANSWER_WINDOW_MARGIN_S
    )


@pytest.mark.parametrize(
    ("status", "renewed"),
    [("401", False), ("403", False), ("403", True)],
    ids=["401-mint-fails", "403-mint-fails", "403-after-renewal"],
)
def test_permission_request_hook_moves_a_rejected_question_to_chat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
    renewed: bool,
) -> None:
    """
    A question the server rejects before any held poll is asked in chat.

    Without a decision, Claude leaves it in a terminal picker a web-only user
    never sees.
    """
    mints: list[int] = []

    def _reauth_factory(
        _server_url: str, headers: dict[str, str]
    ) -> Callable[[], dict[str, str] | None]:
        def _reauth() -> dict[str, str] | None:
            mints.append(1)
            return {**headers, "Authorization": "Bearer fresh"} if renewed else None

        return _reauth

    monkeypatch.setattr(native_policy_hook, "policy_hook_reauth", _reauth_factory)

    client = _run_scripted_permission_hook(
        tmp_path, monkeypatch, tool_name="AskUserQuestion", script=[(status, 0.0)]
    )

    _assert_chat_fallback(capsys.readouterr().out)
    assert len(mints) == 1
    assert len(client.calls) == (2 if renewed else 1), "a rejection must not be retried"


@pytest.mark.parametrize("tool_name", ["Bash", "AskUserQuestion"])
def test_permission_request_hook_waits_out_a_rate_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tool_name: str,
) -> None:
    """
    A rate-limited prompt gets the server's answer once the limit lifts.

    Giving up would leave a tool call at Claude's terminal-only prompt, and a
    question would be denied and moved to chat.
    """
    client = _run_scripted_permission_hook(
        tmp_path, monkeypatch, tool_name=tool_name, script=[("429", 0.0), ("ok", 0.0)]
    )

    assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert len(client.calls) == 2


def test_permission_request_hook_never_re_posts_a_rate_limited_question_early(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A question whose held poll was lost is never re-sent before the limit allows.

    Not even to claim a stored answer as its answer window ends: once the limit's
    Retry-After outlasts the window, the hook moves the question to chat instead.
    """
    held = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S + 1.0
    window_s = PRE_RESOLVED_ELICITATION_TTL_S - claude_native_hook._QUESTION_ANSWER_WINDOW_MARGIN_S
    # Three refusals fit the window; a fourth would have to go out early.
    retry_after_s = round(window_s * 0.4)
    client = _run_scripted_permission_hook(
        tmp_path,
        monkeypatch,
        tool_name="AskUserQuestion",
        script=[("severed", held), (f"429:{retry_after_s}", 0.0)],
    )

    _assert_chat_fallback(capsys.readouterr().out)
    refused = client.calls[1:]
    gaps = [later - earlier for earlier, later in itertools.pairwise(refused)]
    assert len(refused) == 3 and all(gap >= retry_after_s for gap in gaps), refused
    assert refused[-1] < held + window_s


def test_permission_request_hook_answers_a_question_before_claudes_hook_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A question whose held polls never get a reply is denied before Claude's timeout.

    Claude kills the hook a day after starting it. No request or backoff may run
    past that, or the question is left in the terminal picker.
    """
    client = _run_scripted_permission_hook(
        tmp_path, monkeypatch, tool_name="AskUserQuestion", script=[("silent", 0.0)]
    )

    _assert_chat_fallback(capsys.readouterr().out)
    # Claude's timer also covers interpreter startup before the hook's clock starts.
    assert client.clock["t"] <= claude_native_hook._PERMISSION_TIMEOUT_S - 30.0


def test_build_hook_settings_registers_policy_hooks_when_omnigent_server_url_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``build_hook_settings`` includes PreToolUse and PostToolUse policy hooks.

    Without these entries, Claude Code's native tools (Bash, Edit, Write,
    etc.) bypass policy evaluation entirely — only relay/MCP tools would
    be gated. This fails if the hook registration is dropped or guarded
    behind a different condition than ``ap_server_url``.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_abc",
        bridge_id="bridge_test",
        workspace=tmp_path,
    )
    settings = build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
    )
    hooks = settings["hooks"]
    # PreToolUse and PostToolUse must be registered alongside PermissionRequest.
    assert "PreToolUse" in hooks, (
        "PreToolUse hook not registered — native tools bypass TOOL_CALL policy evaluation"
    )
    assert "PermissionRequest" in hooks
    # Only one hook handles all tools. AskUserQuestion goes through PermissionRequest.
    assert len([entry for entry in hooks["PreToolUse"] if "matcher" not in entry]) == 1
    assert not any(
        "ask-user-question" in str(hook.get("command", ""))
        for groups in hooks.values()
        for group in groups
        for hook in group["hooks"]
    ), "an AskUserQuestion forwarder hook would surface the question twice"
    policy_entry = hooks["PreToolUse"][0]
    assert "matcher" not in policy_entry
    pre_tool_use_cmd = policy_entry["hooks"][0]["command"]
    assert "evaluate-policy" in pre_tool_use_cmd
    assert str(bridge_dir) in pre_tool_use_cmd
    # PostToolUse has observer hooks (TodoWrite, TaskUpdate) PLUS the policy
    # evaluation hook appended as a catch-all entry.
    post_tool_use_entries = hooks["PostToolUse"]
    # At least 3 entries: TodoWrite matcher, TaskUpdate matcher, catch-all policy.
    assert len(post_tool_use_entries) >= 3, (
        f"Expected >= 3 PostToolUse entries (TodoWrite + TaskUpdate + policy), "
        f"got {len(post_tool_use_entries)}"
    )
    # The last entry is the catch-all policy evaluation hook.
    policy_entry_cmd = post_tool_use_entries[-1]["hooks"][0]["command"]
    assert "evaluate-policy" in policy_entry_cmd
    # UserPromptSubmit carries the forwarder's status hook PLUS the policy
    # hook appended as a catch-all. For native sessions this is the sole
    # REQUEST-phase gate (the server-level _evaluate_input_policy skips
    # native message events), so a missing policy hook here means native
    # prompts reach the model with no request-phase policy.
    user_prompt_entries = hooks["UserPromptSubmit"]
    user_prompt_cmds = [h["command"] for entry in user_prompt_entries for h in entry["hooks"]]
    assert any("evaluate-policy" in cmd for cmd in user_prompt_cmds), (
        f"UserPromptSubmit policy hook not registered; got {user_prompt_cmds!r}"
    )
    # The forwarder's status hook must survive (the policy hook is appended).
    assert any("evaluate-policy" not in cmd for cmd in user_prompt_cmds)


def test_build_hook_settings_captures_observer_stderr(tmp_path: Path) -> None:
    """Observer process failures are persisted where the forwarder can log them."""
    bridge_dir = prepare_bridge_dir("conv_abc", workspace=tmp_path)

    settings = build_hook_settings(
        bridge_dir,
        python_executable="/venv/bin/python",
    )

    expected_redirection = f"2>> {shlex.quote(str(bridge_dir / OBSERVER_HOOK_STDERR_FILE))}"
    hooks = settings["hooks"]
    for event_name in ("SessionStart", "UserPromptSubmit", "Stop", "StopFailure"):
        command = hooks[event_name][0]["hooks"][0]["command"]
        assert command.endswith(expected_redirection)


def test_build_hook_settings_registers_message_display_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``build_hook_settings`` wires ``MessageDisplay`` to the fast appender.

    Without this entry, Claude never invokes the deltas-appender and live
    token streaming silently does nothing (the web UI falls back to the
    whole-message-on-completion behavior). It must be the /bin/sh
    one-liner appending to ``message_deltas.jsonl`` — never an
    interpreter spawn, since Claude blocks on it once per streamed
    chunk — and it must NOT depend on ``ap_server_url`` (streaming
    works for local servers too). Fails if the registration is dropped
    or pointed at something heavier.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_test", workspace=tmp_path)

    # No ap_server_url: streaming must still be registered.
    settings = build_hook_settings(bridge_dir)
    hooks = settings["hooks"]
    assert "MessageDisplay" in hooks, (
        "MessageDisplay hook not registered — live token streaming is dead"
    )
    command = hooks["MessageDisplay"][0]["hooks"][0]["command"]
    # Appends straight to this bridge dir's deltas file from shell...
    assert "message_deltas.jsonl" in command
    assert str(bridge_dir) in command
    # ...with no interpreter or server dependency on the per-chunk path.
    assert "python" not in _command_without_pinned_path(command)
    assert "evaluate-policy" not in command
    assert "permission-request" not in command


def test_build_hook_settings_omits_policy_hooks_without_omnigent_server_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``build_hook_settings`` omits policy hooks when no Omnigent URL is set.

    Without an Omnigent server there are no policies to evaluate; registering
    the hooks would cause no-op subprocesses on every tool call.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_abc",
        bridge_id="bridge_test",
        workspace=tmp_path,
    )
    settings = build_hook_settings(bridge_dir)
    hooks = settings["hooks"]
    assert "PreToolUse" not in hooks
    assert "PermissionRequest" not in hooks
    # PostToolUse still has the observer hooks (TodoWrite, TaskUpdate)
    # but NOT the policy evaluation hook.
    for entry in hooks.get("PostToolUse", []):
        cmd = entry["hooks"][0]["command"]
        assert "evaluate-policy" not in cmd, (
            "Policy evaluation hook should not be registered without Omnigent URL"
        )


def _async_policy_client(sync_client: type) -> type:
    """Expose the existing scripted HTTP boundary through the cancellable client API."""

    class AsyncPolicyClient:
        def __init__(self, **kwargs: object) -> None:
            self.client = sync_client(**kwargs)

        async def __aenter__(self) -> AsyncPolicyClient:
            self.client.__enter__()
            return self

        async def __aexit__(self, *args: object) -> None:
            self.client.__exit__(*args)

        async def post(self, *args: object, **kwargs: object) -> httpx.Response:
            return self.client.post(*args, **kwargs)

    return AsyncPolicyClient


def test_evaluate_policy_pre_tool_use_converts_and_returns_deny(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    PreToolUse payload is converted to proto schema and deny verdict is returned.

    This fails if the subprocess doesn't convert the Claude payload to
    the EvaluationRequest proto format, doesn't POST to the correct
    ``/policies/evaluate`` endpoint, or doesn't convert the
    EvaluationResponse back to Claude's PreToolUse hook output.
    """
    posted: dict[str, object] = {}

    class _FakeHttpxClient:
        """
        Minimal sync HTTP client stub for the evaluate-policy hook.

        :param headers: Headers passed to :class:`httpx.Client`.
        :param timeout: Timeout passed to :class:`httpx.Client`.
        """

        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            """
            Capture constructor inputs.

            :param headers: HTTP headers for AP.
            :param timeout: HTTP timeout object.
            :returns: None.
            """
            posted["headers"] = headers
            posted["timeout"] = timeout

        def __enter__(self) -> _FakeHttpxClient:
            """
            Enter the context manager.

            :returns: This fake client.
            """
            return self

        def __exit__(self, *args: object) -> None:
            """
            Exit the context manager.

            :param args: Exception details.
            :returns: None.
            """
            del args

        def post(self, url: str, *, json: dict[str, object]) -> object:
            """
            Record the outgoing Omnigent request and return a DENY verdict.

            :param url: Target Omnigent URL.
            :param json: Request JSON body (EvaluationRequest).
            :returns: HTTP response object with EvaluationResponse.
            """
            import httpx

            posted["url"] = url
            posted["json"] = json
            return httpx.Response(
                200,
                text=('{"result":"POLICY_ACTION_DENY","reason":"Blocked by policy"}'),
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        native_policy_hook.httpx, "AsyncClient", _async_policy_client(_FakeHttpxClient)
    )
    bridge_dir = prepare_bridge_dir(
        "conv_abc",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    write_active_session_id(bridge_dir, "conv_active")
    build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": "Bearer test-token"},
    )
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "rm -rf /"},
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(
        [
            "evaluate-policy",
            "--bridge-dir",
            str(bridge_dir),
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    # Verify the hook posted to the /policies/evaluate endpoint.
    assert posted["url"] == ("http://127.0.0.1:8787/v1/sessions/conv_active/policies/evaluate")
    # The payload is converted to proto EvaluationRequest format.
    sent = posted["json"]
    assert sent["event"]["type"] == "PHASE_TOOL_CALL"
    assert sent["event"]["data"]["name"] == "Bash"
    assert sent["event"]["data"]["arguments"] == {"command": "rm -rf /"}
    # Auth headers from permission_hook.json are sent.
    assert posted["headers"] == {
        "Authorization": "Bearer test-token",
        "User-Agent": client_user_agent(),
    }
    # The EvaluationResponse is converted back to Claude's PreToolUse format.
    result = json.loads(captured.out)
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert result["hookSpecificOutput"]["permissionDecisionReason"] == "Blocked by policy"
    assert captured.err == ""


def test_evaluate_policy_answer_for_a_switched_session_opens_no_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An answer for the session the hook read cannot open the next session's window.

    The switch lands after the hook reads the active session and before its
    request, so the server answers for the old session while the bridge
    already belongs to the new one.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        native_policy_hook.httpx,
        "AsyncClient",
        _async_policy_client(
            make_verdict_client({"result": "POLICY_ACTION_ALLOW", "allow_cache_seconds": 60.0})
        ),
    )
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_switch", workspace=tmp_path)
    write_active_session_id(bridge_dir, "conv_old")
    build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:9")
    read_session = claude_native_hook.read_active_session_id

    def read_then_switch(path: Path) -> str | None:
        session_id = read_session(path)
        write_active_session_id(path, "conv_new")
        return session_id

    monkeypatch.setattr(claude_native_hook, "read_active_session_id", read_then_switch)
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    assert claude_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)]) == 0

    assert policy_allow_cache._read_state(bridge_dir)[0] == 0


def test_evaluate_policy_no_policy_allow_lets_installed_command_answer_in_shell(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    The direct-server hook records the server's allow window for the shell guard.

    The installed command then answers the next tool call itself. Neither the
    relay nor the server is reachable, so a call that got past the guard
    would fail closed with deny output instead of exiting silently.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        native_policy_hook.httpx,
        "AsyncClient",
        _async_policy_client(
            make_verdict_client({"result": "POLICY_ACTION_ALLOW", "allow_cache_seconds": 60.0})
        ),
    )
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_allow", workspace=tmp_path)
    write_active_session_id(bridge_dir, "conv_active")
    settings = build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:9")
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    assert claude_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)]) == 0
    assert capsys.readouterr().out == ""

    command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    result = subprocess.run(
        ["/bin/sh", "-c", command],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


def test_evaluate_policy_stamps_live_model_from_context_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The hook stamps the statusLine-captured live model into the request.

    The statusLine wrapper writes the active model id into ``context.json``
    on every render. The hook must stamp it (and ``harness``) onto the
    evaluation request so the cost-budget gate sees the CURRENT model at gate
    time — not the lagging ``model_override`` mirror. Regression guard for a
    cheap-model session getting blocked over budget because the model was
    unresolved (None) and the gate failed closed.
    """
    posted: dict[str, object] = {}

    class _FakeHttpxClient:
        """Sync HTTP client stub capturing the posted EvaluationRequest."""

        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            """Record constructor inputs. :returns: None."""
            del headers, timeout

        def __enter__(self) -> _FakeHttpxClient:
            """:returns: This fake client."""
            return self

        def __exit__(self, *args: object) -> None:
            """:returns: None."""
            del args

        def post(self, url: str, *, json: dict[str, object]) -> object:
            """Record the request and return an ALLOW verdict. :returns: response."""
            import httpx

            posted["json"] = json
            return httpx.Response(
                200,
                text='{"result":"POLICY_ACTION_ALLOW"}',
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        native_policy_hook.httpx, "AsyncClient", _async_policy_client(_FakeHttpxClient)
    )
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_shared", workspace=tmp_path)
    write_active_session_id(bridge_dir, "conv_active")
    build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:8787")
    # The statusLine wrapper's capture: the live model the user is on.
    (bridge_dir / "context.json").write_text(
        json.dumps({"model": "claude-sonnet-4-6"}), encoding="utf-8"
    )
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)])

    assert exit_code == 0
    context = posted["json"]["event"]["context"]
    # The live model + harness must ride the request so the cost gate doesn't
    # fail closed on an unresolved model.
    assert context["model"] == "claude-sonnet-4-6"
    assert context["harness"] == "claude-native"


def test_evaluate_policy_post_tool_use_converts_and_returns_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    PostToolUse payload is converted to PHASE_TOOL_RESULT and deny surfaces as context.

    PostToolUse hooks are observational — they can't block the tool call.
    A DENY verdict is surfaced as ``additionalContext`` so Claude sees
    the policy warning alongside the tool result.
    """
    posted: dict[str, object] = {}

    class _FakeHttpxClient:
        """
        Minimal sync HTTP client stub for PostToolUse evaluation.

        :param headers: Headers passed to :class:`httpx.Client`.
        :param timeout: Timeout passed to :class:`httpx.Client`.
        """

        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            """
            Capture constructor inputs.

            :param headers: HTTP headers for AP.
            :param timeout: HTTP timeout object.
            :returns: None.
            """
            posted["headers"] = headers

        def __enter__(self) -> _FakeHttpxClient:
            """
            Enter the context manager.

            :returns: This fake client.
            """
            return self

        def __exit__(self, *args: object) -> None:
            """
            Exit the context manager.

            :param args: Exception details.
            :returns: None.
            """
            del args

        def post(self, url: str, *, json: dict[str, object]) -> object:
            """
            Record the outgoing Omnigent request and return a DENY verdict.

            :param url: Target Omnigent URL.
            :param json: Request JSON body (EvaluationRequest).
            :returns: HTTP response with EvaluationResponse.
            """
            import httpx

            posted["url"] = url
            posted["json"] = json
            return httpx.Response(
                200,
                text='{"result":"POLICY_ACTION_DENY","reason":"Sensitive data in output"}',
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        native_policy_hook.httpx, "AsyncClient", _async_policy_client(_FakeHttpxClient)
    )
    bridge_dir = prepare_bridge_dir(
        "conv_abc",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    write_active_session_id(bridge_dir, "conv_active")
    build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
    )
    payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "cat /etc/passwd"},
        "tool_output": "root:x:0:0:root:/root:/bin/bash",
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(
        [
            "evaluate-policy",
            "--bridge-dir",
            str(bridge_dir),
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    # Verify the proto request is PHASE_TOOL_RESULT with request_data.
    sent = posted["json"]
    assert sent["event"]["type"] == "PHASE_TOOL_RESULT"
    assert sent["event"]["data"]["result"] == "root:x:0:0:root:/root:/bin/bash"
    assert sent["event"]["request_data"]["name"] == "Bash"
    assert sent["event"]["request_data"]["arguments"] == {"command": "cat /etc/passwd"}
    # PostToolUse DENY surfaces as additionalContext warning.
    result = json.loads(captured.out)
    assert "Policy violation" in result["hookSpecificOutput"]["additionalContext"]
    assert "Sensitive data in output" in result["hookSpecificOutput"]["additionalContext"]
    assert captured.err == ""


def test_ask_user_question_subcommand_is_a_silent_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """
    The retired ``ask-user-question`` forwarder exits 0 with no output.

    Settings written before it was retired still invoke it until the
    terminal restarts. It must never reach the server — that parked a
    second elicitation for the question — and must not block the tool,
    so Claude Code proceeds to the PermissionRequest hook.
    """
    monkeypatch.setattr(
        claude_native_hook,
        "_post_hook_with_reattach",
        lambda *_args, **_kwargs: pytest.fail("retired ask-user-question hook posted"),
    )
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "AskUserQuestion",
        "tool_input": {"questions": []},
        "permission_mode": "bypassPermissions",
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["ask-user-question", "--bridge-dir", str(tmp_path)])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out == ""
    assert captured.err == ""


@pytest.mark.parametrize("mode", ["connect_error", "non_2xx", "empty_body", "malformed_json"])
def test_evaluate_policy_pre_tool_use_fails_closed_when_verdict_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    """
    A governed PreToolUse call denies when no usable verdict is returned.

    For native harnesses this hook is the sole TOOL_CALL enforcement point,
    so a server outage / non-2xx / empty / malformed response must fail
    CLOSED (deny) instead of "no opinion" — the bypass reported in #536.
    """
    monkeypatch.delenv(native_policy_hook.POLICY_UNAVAILABLE_ACTION_ENV, raising=False)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        native_policy_hook.httpx, "AsyncClient", _async_policy_client(make_failing_client(mode))
    )
    monkeypatch.setattr(native_policy_hook, "_EVALUATE_POLICY_RETRY_BUDGET_S", 0.0)
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_shared", workspace=tmp_path)
    write_active_session_id(bridge_dir, "conv_active")
    build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:8787")
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "rm -rf /"},
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    assert exit_code == 0
    result = json.loads(captured.out)
    assert result["hookSpecificOutput"]["permissionDecision"] == "ask", result
    assert result["hookSpecificOutput"]["permissionDecisionReason"]


def test_evaluate_policy_user_prompt_submit_fails_closed_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A governed UserPromptSubmit blocks when no usable verdict is returned.

    The request gate is the sole pre-turn enforcement point for native
    sessions — a server outage must not let an over-budget or otherwise-
    blocked request proceed. The output must be ``decision: "block"``.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        native_policy_hook.httpx,
        "AsyncClient",
        _async_policy_client(make_failing_client("connect_error")),
    )
    monkeypatch.setattr(native_policy_hook, "_EVALUATE_POLICY_RETRY_BUDGET_S", 0.0)
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_shared", workspace=tmp_path)
    write_active_session_id(bridge_dir, "conv_active")
    build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:8787")
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "hello"})),
    )

    exit_code = claude_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    assert exit_code == 0
    result = json.loads(captured.out)
    assert result["decision"] == "block"
    assert result["reason"]


def test_evaluate_policy_post_tool_use_fails_open_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    PostToolUse fails OPEN on a transport error — the tool already ran.

    Mirroring the runner-side ``FAIL_CLOSED_PHASES``.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        native_policy_hook.httpx,
        "AsyncClient",
        _async_policy_client(make_failing_client("connect_error")),
    )
    monkeypatch.setattr(native_policy_hook, "_EVALUATE_POLICY_RETRY_BUDGET_S", 0.0)
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_shared", workspace=tmp_path)
    write_active_session_id(bridge_dir, "conv_active")
    build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:8787")
    payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "ls"},
        "tool_output": "ok",
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out == ""


def test_build_hook_settings_omits_apikeyhelper_when_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``None`` api_key_helper writes no ``apiKeyHelper`` (the Bedrock path).

    ``ClaudeNativeUcodeConfig.api_key_helper`` is now Optional and the Bedrock
    config returns ``None`` (Bedrock authenticates from AWS_BEARER_TOKEN_BEDROCK,
    not an apiKeyHelper). The settings writer must omit the key for ``None`` and
    never write the string ``"None"`` — a regression to an unconditional
    assignment would also corrupt the existing key/gateway/local flows.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_test", workspace=tmp_path)

    assert "apiKeyHelper" not in build_hook_settings(bridge_dir, api_key_helper=None)
    with_helper = build_hook_settings(bridge_dir, api_key_helper="printf tok")
    assert with_helper["apiKeyHelper"] == "printf tok"


def test_build_hook_settings_merges_model_overrides_next_to_apikeyhelper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Canonical-to-served rewrites land next to ``apiKeyHelper``."""
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_test", workspace=tmp_path)
    overrides = {"claude-opus-4-8": "databricks-claude-opus-4-8"}

    settings = build_hook_settings(
        bridge_dir,
        api_key_helper="printf tok",
        model_overrides=overrides,
    )

    assert settings["apiKeyHelper"] == "printf tok"
    assert settings["modelOverrides"] == overrides


def test_build_hook_settings_omits_model_overrides_when_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty map leaves Claude Code as it behaves today."""
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_test", workspace=tmp_path)

    assert "modelOverrides" not in build_hook_settings(bridge_dir)
    assert "modelOverrides" not in build_hook_settings(bridge_dir, model_overrides=None)
    assert "modelOverrides" not in build_hook_settings(bridge_dir, model_overrides={})


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (503, "upstream down"),
        (
            499,
            '{"error":{"code":"upstream_cancelled",'
            '"message":"The backing service cancelled the call; please retry."}}',
        ),
    ],
    ids=["5xx", "upstream_cancelled"],
)
def test_evaluate_policy_retries_transient_server_errors_and_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    body: str,
) -> None:
    """
    A transient 5xx or 499 from the policy server is retried and the eventual 200 is used.

    Regression guard for DB-hosted deployments where brief server hiccups
    previously caused a spurious fail-closed ask on every affected tool call,
    which an unattended session cannot answer.
    """
    call_count = 0

    class _FlakyThenOkClient:
        def __init__(self, *, headers: object, timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _FlakyThenOkClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: object = None) -> httpx.Response:
            del json
            nonlocal call_count
            call_count += 1
            req = httpx.Request("POST", url)
            if call_count < 3:
                return httpx.Response(status, text=body, request=req)
            return httpx.Response(
                200,
                text='{"result":"POLICY_ACTION_ALLOW"}',
                request=req,
            )

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    # Sleep is a no-op so retries are instant.
    monkeypatch.setattr(native_policy_hook.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        native_policy_hook.httpx, "AsyncClient", _async_policy_client(_FlakyThenOkClient)
    )
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_shared", workspace=tmp_path)
    write_active_session_id(bridge_dir, "conv_active")
    build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:8787")
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "ls"},
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    assert exit_code == 0
    # ALLOW verdict → no hook output (hook defers to Claude's own permission system).
    assert captured.out == ""
    # Two transient failures then one 200 = 3 total attempts.
    assert call_count == 3


def test_evaluate_policy_reauths_on_expired_token_instead_of_failing_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    An expired hook token self-heals: 302→/oidc re-mints and the tool is allowed.

    End-to-end repro of the production bug — an "old" native session (token
    past the ~1h Databricks OAuth lifetime) hits the Apps front-door
    ``302 → /oidc`` on every tool call and used to fail CLOSED ("policy
    evaluation unavailable"). The hook must now re-mint through the token
    factory and retry, returning the real ALLOW verdict (no deny output).
    """
    attempts: list[dict[str, str]] = []

    class _RedirectThenOkClient:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del timeout
            self._headers = headers

        def __enter__(self) -> _RedirectThenOkClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: object = None) -> httpx.Response:
            del json
            attempts.append(dict(self._headers))
            req = httpx.Request("POST", url)
            if len(attempts) == 1:
                return httpx.Response(
                    302,
                    headers={"Location": "https://w.example.com/oidc/oauth2/v2.0/authorize"},
                    request=req,
                )
            return httpx.Response(200, text='{"result":"POLICY_ACTION_ALLOW"}', request=req)

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        native_policy_hook.httpx, "AsyncClient", _async_policy_client(_RedirectThenOkClient)
    )
    # The hook re-mints through the runner's token factory; stub a fresh token.
    monkeypatch.setattr(
        "omnigent.runner._entry._make_auth_token_factory",
        lambda server_url=None, **_kwargs: lambda: "fresh-token",
    )
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_shared", workspace=tmp_path)
    write_active_session_id(bridge_dir, "conv_active")
    build_hook_settings(
        bridge_dir,
        ap_server_url="https://omnigents.example.databricksapps.com",
        ap_auth_headers={"Authorization": "Bearer stale-token", "X-Databricks-Org-Id": "o1"},
    )
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "ls"},
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    assert exit_code == 0
    # Two attempts: first with the lapsed token, retry with the fresh one.
    assert len(attempts) == 2
    assert attempts[0]["Authorization"] == "Bearer stale-token"
    assert attempts[1]["Authorization"] == "Bearer fresh-token"
    # Routing header survives the re-mint.
    assert attempts[1]["X-Databricks-Org-Id"] == "o1"
    # ALLOW verdict → no hook output → the tool is NOT denied (no fail-closed).
    assert captured.out == ""
    assert "re-minted token and retrying" in captured.err


def test_evaluate_policy_reauths_on_403_invalid_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A 403 "Invalid Token" self-heals: re-mints the bearer and the tool is allowed.

    Databricks Apps returns 403 (not 401) for an expired bearer. End-to-end
    regression guard for the fix that added 403 to the re-auth signal set.
    The first attempt carries the stale token (403), the retry carries the
    fresh token and gets the ALLOW verdict.
    """
    attempts: list[dict[str, str]] = []

    class _ForbiddenThenOkClient:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del timeout
            self._headers = headers

        def __enter__(self) -> _ForbiddenThenOkClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: object = None) -> httpx.Response:
            del json
            attempts.append(dict(self._headers))
            req = httpx.Request("POST", url)
            if len(attempts) == 1:
                return httpx.Response(403, text="Invalid Token", request=req)
            return httpx.Response(200, text='{"result":"POLICY_ACTION_ALLOW"}', request=req)

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        native_policy_hook.httpx, "AsyncClient", _async_policy_client(_ForbiddenThenOkClient)
    )
    monkeypatch.setattr(
        "omnigent.runner._entry._make_auth_token_factory",
        lambda server_url=None, **_kwargs: lambda: "fresh-token",
    )
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_shared", workspace=tmp_path)
    write_active_session_id(bridge_dir, "conv_active")
    build_hook_settings(
        bridge_dir,
        ap_server_url="https://omnigents.example.databricksapps.com",
        ap_auth_headers={"Authorization": "Bearer stale-token", "X-Databricks-Org-Id": "o1"},
    )
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "tool_input": {"command": "ls"},
                }
            )
        ),
    )

    exit_code = claude_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert len(attempts) == 2
    assert attempts[0]["Authorization"] == "Bearer stale-token"
    assert attempts[1]["Authorization"] == "Bearer fresh-token"
    assert attempts[1]["X-Databricks-Org-Id"] == "o1"
    assert captured.out == ""
    assert "re-minted token and retrying" in captured.err


def test_evaluate_policy_fails_closed_when_reauth_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    If the token can't be re-minted, the tool still fails CLOSED (safety net).

    Re-auth is best-effort. When no refresh mechanism is available, the
    authoritative PreToolUse gate must still DENY rather than let an
    unevaluated tool through — preserving the fail-closed guarantee from #163.
    """
    monkeypatch.delenv(native_policy_hook.POLICY_UNAVAILABLE_ACTION_ENV, raising=False)

    class _RedirectClient:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _RedirectClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: object = None) -> httpx.Response:
            del json
            return httpx.Response(
                302,
                headers={"Location": "https://w.example.com/oidc/x"},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        native_policy_hook.httpx, "AsyncClient", _async_policy_client(_RedirectClient)
    )
    monkeypatch.setattr(
        "omnigent.runner._entry._make_auth_token_factory",
        lambda server_url=None, **_kwargs: None,
    )
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_shared", workspace=tmp_path)
    write_active_session_id(bridge_dir, "conv_active")
    build_hook_settings(
        bridge_dir,
        ap_server_url="https://omnigents.example.databricksapps.com",
        ap_auth_headers={"Authorization": "Bearer stale-token"},
    )
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "ls"},
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    exit_code = claude_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)])

    captured = capsys.readouterr()
    assert exit_code == 0
    result = json.loads(captured.out)
    assert result["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert result["hookSpecificOutput"]["permissionDecisionReason"].startswith(
        native_policy_hook._EVAL_UNAVAILABLE_ASK_REASON
    )


@pytest.mark.parametrize("mode", ["deny", "late_relay_failure"])
def test_generated_policy_command_delivers_its_verdict_through_the_fast_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """
    The generated PreToolUse command still prints a deny verdict before exiting.

    The hook leaves through ``os._exit`` with stdout on a pipe, so a verdict
    still buffered there would be lost and Claude Code would run the tool.
    """
    monkeypatch.delenv(native_policy_hook.POLICY_UNAVAILABLE_ACTION_ENV, raising=False)
    # The late-failure mode injects a fake date through PATH; the guard
    # prefixes hook commands with the runner PATH, hiding it.
    monkeypatch.setenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", "0")

    # A late curl failure must not buy the Python fallback a fresh hook timeout.
    requests: list[str] = []

    class _DenyEveryPolicyRequest(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            requests.append(self.path)
            if mode == "late_relay_failure":
                if self.path == "/hook/claude/evaluate-policy":
                    time.sleep(0.3)
                    self.connection.close()
                    return
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b'{"result":"POLICY_ACTION_DENY","reason":"Blocked by policy"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    # The command runs the hook with TMPDIR set to the trusted parent, so the
    # child derives this same bridge root.
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT",
        tmp_path / f"omnigent-{stable_user_id()}" / "claude-native",
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), _DenyEveryPolicyRequest) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_shared", workspace=tmp_path)
        write_active_session_id(bridge_dir, "conv_active")
        settings = build_hook_settings(
            bridge_dir,
            ap_server_url=f"http://127.0.0.1:{server.server_port}",
            ap_auth_headers={"Authorization": "Bearer test-token"},
        )
        [command] = [
            hook["command"]
            for group in settings["hooks"]["PreToolUse"]
            if "matcher" not in group
            for hook in group["hooks"]
        ]
        env = os.environ.copy()
        if mode == "late_relay_failure":
            (bridge_dir / "tool_relay.env").write_text(
                f"OMNIGENT_RELAY_URL='http://127.0.0.1:{server.server_port}'\n"
                "OMNIGENT_RELAY_TOKEN='test'\n"
            )
            clock_dir = tmp_path / "clock"
            clock_dir.mkdir()
            date = clock_dir / "date"
            date.write_text(f"#!/bin/sh\necho {int(time.time()) - 539}\n")
            date.chmod(0o755)
            env["PATH"] = str(clock_dir) + os.pathsep + env["PATH"]
        process = subprocess.Popen(
            ["/bin/sh", "-c", command],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=env,
            text=True,
        )
        try:
            stdout, stderr = process.communicate(
                json.dumps(
                    {
                        "hook_event_name": "PreToolUse",
                        "tool_name": "Bash",
                        "tool_input": {"command": "rm -rf /"},
                    }
                ),
                timeout=3 if mode == "late_relay_failure" else 60,
            )
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            server.shutdown()

    assert process.returncode == 0, stderr
    verdict = json.loads(stdout)
    assert verdict["hookSpecificOutput"]["permissionDecision"] == (
        "ask" if mode == "late_relay_failure" else "deny"
    )
    if mode == "late_relay_failure":
        assert requests[0] == "/hook/claude/evaluate-policy"
    else:
        assert verdict["hookSpecificOutput"]["permissionDecisionReason"] == "Blocked by policy"


def test_policy_hook_fast_exit_finalizes_in_interpreter_order() -> None:
    """
    The fast exit finishes non-daemon threads, then exit handlers, then exits with the hook's code.

    It skips only module teardown, so work a hook leaves on a thread or in an
    ``atexit`` callback still completes.
    """
    code = "\n".join(
        (
            "import atexit, threading, time",
            "from omnigent.harnesses.claude_native import hook",
            "def late_writer():",
            "    time.sleep(0.1)",
            "    print('non-daemon thread finished', flush=True)",
            "threading.Thread(target=late_writer).start()",
            "atexit.register(print, 'exit handler ran')",
            "hook._exit_without_teardown(3)",
        )
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 3, result.stderr
    assert result.stdout.splitlines() == ["non-daemon thread finished", "exit handler ran"]


def _scripted_client(
    *,
    script: list[tuple[str, float]],
    monkeypatch: pytest.MonkeyPatch,
    sleep_advances_clock: bool = False,
) -> type:
    """Build an httpx.Client stub whose POSTs fail per a scripted plan.

    Each entry is ``(kind, held_s)``: ``kind`` selects the failure raised and
    ``held_s`` is how long that attempt "took" (advanced on a fake clock, so
    tests run instantly). Past the end, the last entry repeats.

    ``kind`` values:
      * ``"connect"`` — :class:`httpx.ConnectError` (server never reached: hard)
      * ``"severed"`` — :class:`httpx.RemoteProtocolError` (established then
        dropped: a held-poll sever iff ``held_s`` >= the floor)
      * ``"silent"``  — :class:`httpx.ReadTimeout` once the attempt's read
        timeout elapses (a held poll whose reply never arrives; ignores ``held_s``)
      * ``"5xx"``     — a 503 response (hard iff ``held_s`` < the floor; a
        gateway 5xx ending a held poll is a sever)
      * ``"5xx:<s>"`` — a 503 response with ``Retry-After: <s>``
      * ``"401"`` / ``"403"`` — an auth rejection
      * ``"429"`` / ``"429:<s>"`` — a rate limiter's 429 with ``Retry-After: 7``
        (or ``<s>``)
      * ``"banned"``  — the administrator ban's 403
      * ``"ok"``      — a 200 response (the human answered: final)

    :param script: Per-attempt ``(kind, held_s)`` plan.
    :param monkeypatch: Installs the fake clock and sleep.
    :param sleep_advances_clock: Whether backoff sleeps advance the fake clock;
        by default they are no-ops.
    :returns: A drop-in ``httpx.Client`` class; ``.calls`` holds each POST's
        fake-clock start time, ``.bodies`` its JSON body and ``.clock["t"]`` the
        current time.
    """
    clock = {"t": 0.0}
    calls: list[float] = []
    bodies: list[dict[str, object]] = []

    def _sleep(seconds: float) -> None:
        if sleep_advances_clock:
            clock["t"] += seconds

    monkeypatch.setattr(claude_native_hook.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(claude_native_hook.time, "sleep", _sleep)

    class _ScriptedClient:
        calls: list[float] = []
        bodies: list[dict[str, object]] = []
        clock: dict[str, float] = {}

        def __init__(
            self, *, headers: dict[str, str], timeout: httpx.Timeout, **_kwargs: object
        ) -> None:
            del headers
            self._timeout = timeout

        def __enter__(self) -> _ScriptedClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            i = len(calls)
            calls.append(clock["t"])
            bodies.append(dict(json))
            kind, held_s = script[i] if i < len(script) else script[-1]
            if kind == "silent":
                held_s = self._timeout.read or 0.0
            clock["t"] += held_s  # this attempt "took" held_s before failing
            req = httpx.Request("POST", url)
            if kind == "connect":
                raise httpx.ConnectError("AP unreachable", request=req)
            if kind == "severed":
                raise httpx.RemoteProtocolError("server dropped the poll", request=req)
            if kind == "silent":
                raise httpx.ReadTimeout("no reply before the read timeout", request=req)
            if kind == "5xx":
                return httpx.Response(503, text="upstream down", request=req)
            if kind.startswith("5xx:"):
                return httpx.Response(
                    503,
                    headers={"Retry-After": kind.partition(":")[2]},
                    text="upstream down",
                    request=req,
                )
            if kind in ("401", "403"):
                return httpx.Response(int(kind), text="Invalid Token", request=req)
            if kind.startswith("429"):
                return httpx.Response(
                    429,
                    headers={"Retry-After": kind.partition(":")[2] or "7"},
                    json={"error": {"code": "rate_limited"}},
                    request=req,
                )
            if kind == "banned":
                return httpx.Response(403, json={"detail": BAN_DETAIL}, request=req)
            if kind == "ok":
                return httpx.Response(200, json={"ok": True}, request=req)
            raise AssertionError(f"unknown scripted kind {kind!r}")

    _ScriptedClient.calls = calls
    _ScriptedClient.bodies = bodies
    _ScriptedClient.clock = clock
    return _ScriptedClient


def test_reattach_proxy_severed_held_poll_never_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    """A proxy severing a HELD poll must never cap a slow human (#1782 review).

    This is the exact scenario Polly flagged: a legitimately-parked approval
    behind a proxy that severs the idle long-poll every ~60s. Each sever is an
    established-then-dropped ``RemoteProtocolError`` held past the floor — a
    held-poll sever, NOT a hard failure — so the counter resets every time and
    the human is never fail-asked. We script far more severs than the cap and
    assert the loop keeps retrying, then a real 2xx (the human answers) returns.
    """
    cap = 40
    held = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S + 50.0  # ~60s proxy idle
    # 3x the cap in held-poll severs, then a success — if severs counted, it
    # would have fail-asked long before reaching the success.
    n_severs = cap * 3
    clock = {"t": 0.0}
    calls: list[str] = []
    monkeypatch.setattr(claude_native_hook.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(claude_native_hook.time, "sleep", lambda _s: None)

    class _SeverThenAnswerClient:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _SeverThenAnswerClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            i = len(calls)
            calls.append(url)
            req = httpx.Request("POST", url)
            if i < n_severs:
                clock["t"] += held  # poll was held for the proxy idle interval
                raise httpx.RemoteProtocolError("proxy severed idle poll", request=req)
            return httpx.Response(200, json={"ok": True}, request=req)

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _SeverThenAnswerClient)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PreToolUse"},
        hook_label="permission",
    )

    assert resp is not None and resp.status_code == 200, (
        "a slow human behind a severing proxy was capped — the #1782 regression"
    )
    assert len(calls) == n_severs + 1  # retried through every sever, then answered


def test_reattach_gateway_5xx_after_held_poll_never_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gateway 5xx that ends a HELD poll is a sever, not a sick server.

    The Databricks front door answers an idle long-poll with 504 after 300s.
    Counting those as hard failures fail-asked a parked approval into the
    unwatched TUI after ``cap`` severs (40 minutes). Held past the floor, a
    5xx must reset the counter exactly like a torn connection does.
    """
    cap = 40
    held = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S + 290.0
    client = _scripted_client(
        script=[("5xx", held)] * (cap * 3) + [("ok", 0.0)],
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(native_policy_hook.httpx, "Client", client)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PreToolUse"},
        hook_label="permission",
    )

    assert resp is not None and resp.status_code == 200, (
        "a slow human behind a 504-answering gateway was capped"
    )
    assert len(client.calls) == cap * 3 + 1


def test_reattach_held_poll_sever_resets_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a held-poll sever the next re-POST happens immediately.

    The server clears the approval card ``_HARNESS_ELICITATION_REPARK_GRACE_S``
    (30s) after a severed wait unless the same id re-parks first, so a
    backoff that kept doubling towards its 30s cap flipped the card to
    "Resolved elsewhere" on every proxy sever. Growth is reserved for hard
    failures.
    """
    floor = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S
    client = _scripted_client(
        script=[("connect", 0.0)] * 3
        + [("severed", floor + 290.0)] * 2
        + [("severed", 0.0)] * 3
        + [("ok", 0.0)],
        monkeypatch=monkeypatch,
    )
    sleeps: list[float] = []
    monkeypatch.setattr(claude_native_hook.time, "sleep", sleeps.append)
    monkeypatch.setattr(native_policy_hook.httpx, "Client", client)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PreToolUse"},
        hook_label="permission",
    )

    assert resp is not None and resp.status_code == 200
    initial = claude_native_hook._PERMISSION_RETRY_INITIAL_BACKOFF_S
    # Fast connects and instant torn connections back off; healthy held severs reset it.
    assert sleeps == [initial, initial * 2, initial * 4] * 2


@pytest.mark.parametrize("answer_window_s", [None, 270.0], ids=["approval", "question"])
def test_reattach_parked_wait_rides_out_a_host_network_outage(
    monkeypatch: pytest.MonkeyPatch, answer_window_s: float | None
) -> None:
    """A parked prompt keeps retrying while the host cannot reach the server.

    The server already published the card; giving up after a few unreachable
    connects left Claude's prompt blocking the session with no card to answer,
    so web messages stayed buffered until the turn failed. A question's answer
    window doesn't end this wait, since reconnecting re-publishes its card.
    """
    cap = 40
    held = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S + 290.0
    client = _scripted_client(
        script=[("5xx", held)] + [("connect", 30.0)] * (cap * 3) + [("ok", 0.0)],
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(native_policy_hook.httpx, "Client", client)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PreToolUse"},
        hook_label="permission",
        answer_window_s=answer_window_s,
    )

    assert resp is not None and resp.status_code == 200, (
        "a parked prompt fail-asked during a network outage"
    )
    assert len(client.calls) == cap * 3 + 2


def test_reattach_question_rides_out_a_network_outage_after_failures_in_its_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fast 5xx counted inside a question's window don't end a later network outage.

    The window lets a question pass the hard-failure cap; once it closes, a
    host that can no longer reach the server must keep riding out the outage
    like any parked wait, since reconnecting re-publishes the card.
    """
    cap = 40
    held = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S + 290.0
    window_s = PRE_RESOLVED_ELICITATION_TTL_S - claude_native_hook._QUESTION_ANSWER_WINDOW_MARGIN_S
    connects_past_window = int(window_s // 30.0) + cap
    client = _scripted_client(
        script=[("5xx", held)]
        + [("5xx", 0.0)] * (cap + 1)
        + [("connect", 30.0)] * connects_past_window
        + [("ok", 0.0)],
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(native_policy_hook.httpx, "Client", client)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PreToolUse"},
        hook_label="permission",
        answer_window_s=window_s,
    )

    assert resp is not None and resp.status_code == 200, (
        "counted 5xx from the answer window ended the parked network-outage wait"
    )
    assert len(client.calls) == 1 + (cap + 1) + connects_past_window + 1


def test_reattach_re_posts_a_held_poll_whose_reply_never_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held poll on a dead socket is re-POSTed instead of blocking for a day.

    After a host network outage the gateway's idle-cut reply is lost, so the
    connection stays open with nothing left to read. The hook must time the
    read out and re-park the same elicitation once the server answers again.
    """
    monkeypatch.setattr(claude_native_hook, "_PERMISSION_POLL_READ_TIMEOUT_S", 0.3)
    monkeypatch.setattr(claude_native_hook, "_PERMISSION_HELD_POLL_FLOOR_S", 0.1)
    monkeypatch.setattr(claude_native_hook, "_PERMISSION_RETRY_INITIAL_BACKOFF_S", 0.0)
    elicitation_ids: list[object] = []
    release = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            elicitation_ids.append(body.get("_omnigent_elicitation_id"))
            if len(elicitation_ids) == 1:
                release.wait(10.0)  # the reply that a dead network swallows
                return
            payload = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    result: dict[str, httpx.Response | None] = {}

    def _run() -> None:
        result["resp"] = claude_native_hook._post_hook_with_reattach(
            url=f"http://127.0.0.1:{server.server_port}/v1/sessions/conv_x/hooks/permission-request",
            headers={},
            payload={"hook_event_name": "PermissionRequest"},
            hook_label="permission",
        )

    worker = threading.Thread(target=_run, daemon=True)
    try:
        worker.start()
        worker.join(5.0)
        assert not worker.is_alive(), "the hook stayed blocked on a poll that never answers"
    finally:
        release.set()
        server.shutdown()
        server.server_close()
    resp = result["resp"]
    assert resp is not None and resp.status_code == 200
    assert len(elicitation_ids) == 2 and elicitation_ids[0] == elicitation_ids[1]


def test_reattach_holds_the_approval_wait_marker_until_the_wait_ends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parked hook keeps its approval-wait marker fresh on every attempt.

    A pane parked on a permission prompt emits nothing and reports no active
    turn, so the idle pane reaper reads it as abandoned and kills the prompt.
    This marker is the pane's only evidence of the wait, so it must be fresh
    for every re-POST across a severed poll — and gone once the wait ends, so
    the pane returns to normal idle accounting instead of lingering.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._APPROVAL_WAIT_ROOT", tmp_path / "approval-waits"
    )
    session_id = "conv_marked"
    marker = approval_wait_marker_path(session_id)
    marker.parent.mkdir(parents=True, exist_ok=True)
    held = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S + 290.0
    fresh_per_attempt: list[bool] = []
    clock = {"t": 0.0}
    monkeypatch.setattr(claude_native_hook.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(claude_native_hook.time, "sleep", lambda _s: None)

    class _ObservingClient:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _ObservingClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            fresh_per_attempt.append(approval_wait_is_fresh(session_id))
            req = httpx.Request("POST", url)
            if len(fresh_per_attempt) <= 2:
                clock["t"] += held
                raise httpx.RemoteProtocolError("gateway severed the poll", request=req)
            return httpx.Response(200, json={"ok": True}, request=req)

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _ObservingClient)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_marked/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PreToolUse"},
        hook_label="permission",
        wait_marker=marker,
    )

    assert resp is not None and resp.status_code == 200
    assert fresh_per_attempt == [True, True, True], (
        "the marker must read fresh on every attempt, including after a sever"
    )
    assert not approval_wait_marker_path(session_id).exists()


def test_reattach_marker_stays_fresh_through_an_unsevered_held_poll(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    One long held POST keeps the marker fresh past the TTL while in flight.

    A direct server (no front door) holds the poll for the whole wait, so the
    single touch a per-attempt refresh made went stale after the TTL and the
    idle reaper killed the parked pane an hour later. Real clock, scaled refresh.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._APPROVAL_WAIT_ROOT", tmp_path / "approval-waits"
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.APPROVAL_WAIT_MARKER_REFRESH_S", 0.05
    )
    session_id = "conv_direct"
    marker = approval_wait_marker_path(session_id)
    marker.parent.mkdir(parents=True)
    refreshed: list[bool] = []

    class _HoldingClient:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _HoldingClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            started = marker.stat().st_mtime
            deadline = time.monotonic() + 30
            for held_s in (0.5, 1.0, 1.5):
                # Compare touch times, not the clock: the test process itself can pause.
                while marker.stat().st_mtime < started + held_s and time.monotonic() < deadline:
                    time.sleep(0.01)
                refreshed.append(marker.stat().st_mtime >= started + held_s)
                assert approval_wait_is_fresh(session_id)
            return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _HoldingClient)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_direct/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PreToolUse"},
        hook_label="permission",
        wait_marker=marker,
    )

    assert resp is not None and resp.status_code == 200
    assert refreshed == [True, True, True], "the marker must stay fresh for the whole held poll"
    assert not marker.exists()


def test_reattach_reauths_again_after_a_held_poll_sever(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Every token lapse across a long wait is re-minted, not only the first.

    A parked approval outlives the ~1h token: the server bounces the lapsed
    bearer, the hook re-mints once, the gateway severs the next held poll, and
    an hour later the fresh token lapses too. The held poll must re-arm the
    one-shot re-mint, or the second bounce fail-asks into the unwatched TUI.
    """
    floor = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S
    clock = {"t": 0.0}
    monkeypatch.setattr(claude_native_hook.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(claude_native_hook.time, "sleep", lambda _s: None)
    # Per attempt: a bounce, a gateway sever after a held poll, a second bounce,
    # then the verdict.
    script = [("302", 0.0), ("severed", floor + 290.0), ("302", 0.0), ("ok", 0.0)]
    seen_auth: list[str] = []

    class _Client:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del timeout
            self._headers = headers

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            seen_auth.append(self._headers.get("Authorization", ""))
            kind, held_s = script[len(seen_auth) - 1]
            clock["t"] += held_s
            req = httpx.Request("POST", url)
            if kind == "302":
                return httpx.Response(
                    302,
                    headers={"Location": "https://w.example.com/oidc/oauth2/v2.0/authorize"},
                    request=req,
                )
            if kind == "severed":
                raise httpx.RemoteProtocolError("gateway severed the poll", request=req)
            return httpx.Response(200, json={"ok": True}, request=req)

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _Client)
    minted: list[int] = []

    def _reauth() -> dict[str, str]:
        """
        Mint a distinguishable fresh bearer.

        :returns: Headers carrying the new token.
        """
        minted.append(len(minted) + 1)
        return {"Authorization": f"Bearer fresh{len(minted)}"}

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={"Authorization": "Bearer stale"},
        payload={"hook_event_name": "PreToolUse"},
        hook_label="permission",
        reauth=_reauth,
    )

    assert resp is not None and resp.status_code == 200
    assert minted == [1, 2], "the second lapse must be re-minted too"
    assert seen_auth == ["Bearer stale", "Bearer fresh1", "Bearer fresh1", "Bearer fresh2"]


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("parked", [True, False], ids=["parked", "never-parked"])
def test_reattach_auth_rejection_without_renewal(
    monkeypatch: pytest.MonkeyPatch, status: int, parked: bool
) -> None:
    """
    A parked prompt outlives a login that can't be renewed yet; a new one fails fast.

    After a held poll the server has accepted this hook, so a rejection it
    can't re-mint past is a lapse: retry until a credential is available.
    Before any held poll the same rejection is final.
    """
    floor = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S
    clock = {"t": 0.0}
    monkeypatch.setattr(claude_native_hook.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(claude_native_hook.time, "sleep", lambda _s: None)
    script = [("severed", floor + 290.0)] if parked else []
    script += [("rejected", 0.0)] * 3 + [("ok", 0.0)]
    seen_auth: list[str] = []

    class _Client:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del timeout
            self._headers = headers

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            seen_auth.append(self._headers.get("Authorization", ""))
            kind, held_s = script[len(seen_auth) - 1]
            clock["t"] += held_s
            req = httpx.Request("POST", url)
            if kind == "severed":
                raise httpx.RemoteProtocolError("gateway severed the poll", request=req)
            if kind == "rejected":
                return httpx.Response(status, request=req)
            return httpx.Response(200, json={"ok": True}, request=req)

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _Client)
    failed_mints = {"left": 2}

    def _reauth() -> dict[str, str] | None:
        """
        Fail to mint until the user has signed in again.

        :returns: Fresh headers once signed in, else ``None``.
        """
        failed_mints["left"] -= 1
        return None if failed_mints["left"] >= 0 else {"Authorization": "Bearer fresh"}

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={"Authorization": "Bearer stale"},
        payload={"hook_event_name": "PreToolUse"},
        hook_label="permission",
        reauth=_reauth,
    )

    if parked:
        assert resp is not None and resp.status_code == 200
        assert seen_auth == ["Bearer stale"] * 4 + ["Bearer fresh"], seen_auth
    else:
        assert resp is None
        assert seen_auth == ["Bearer stale"], "a rejection before any held poll must not retry"


@pytest.mark.parametrize("answer_window_s", [None, 270.0], ids=["approval", "question"])
def test_reattach_auth_lapse_retry_stops_at_deadline(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer_window_s: float | None,
) -> None:
    """
    A parked prompt whose login is never renewed backs off, capped, then fails ask.

    Approvals retry until the deadline; a question stops when its answer window
    ends, since the server no longer holds an answer submitted meanwhile.
    """
    floor = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S
    clock = {"t": 0.0}
    sleeps: list[float] = []

    def _sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["t"] += seconds

    monkeypatch.setattr(claude_native_hook.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(claude_native_hook.time, "sleep", _sleep)
    attempts = {"n": 0}

    class _Client:
        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            attempts["n"] += 1
            req = httpx.Request("POST", url)
            if attempts["n"] == 1:
                clock["t"] += floor + 290.0
                raise httpx.RemoteProtocolError("gateway severed the poll", request=req)
            return httpx.Response(401, request=req)

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _Client)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={"Authorization": "Bearer stale"},
        payload={"hook_event_name": "PreToolUse"},
        hook_label="permission",
        reauth=lambda: None,
        answer_window_s=answer_window_s,
    )

    assert resp is None
    if answer_window_s is None:
        budget = (
            claude_native_hook._PERMISSION_TIMEOUT_S
            - claude_native_hook._PERMISSION_DEADLINE_MARGIN_S
        )
        assert clock["t"] == pytest.approx(budget)
        assert f"retry budget exhausted ({budget:.0f}s)" in capsys.readouterr().err
    else:
        assert clock["t"] == pytest.approx(floor + 290.0 + answer_window_s)
        assert "within the answer window" in capsys.readouterr().err
    assert sleeps[:6] == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0], sleeps[:6]
    assert max(sleeps) == claude_native_hook._PERMISSION_RETRY_MAX_BACKOFF_S


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3.5", 3.5),
        ("0", 0.1),
        ("not-a-number", 10.0),
        ("inf", 10.0),
    ],
)
def test_held_poll_floor_is_env_overridable(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: float
) -> None:
    # A zero floor must not classify instant failures as healthy and spin without backoff.
    import importlib

    monkeypatch.setenv("OMNIGENT_HOOK_HELD_POLL_FLOOR_S", raw)
    reloaded = importlib.reload(claude_native_hook)
    try:
        assert expected == reloaded._PERMISSION_HELD_POLL_FLOOR_S
    finally:
        monkeypatch.delenv("OMNIGENT_HOOK_HELD_POLL_FLOOR_S", raising=False)
        importlib.reload(claude_native_hook)


def test_reattach_never_resolving_severs_are_bounded_by_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sick backend behind a holding proxy still terminates (#1782 review).

    The known residual: a dead backend behind a proxy that accepts then
    silently severs a held connection (>= the floor) is transport-
    indistinguishable from a proxy severing a genuinely-parked human poll, so
    every sever RESETS the consecutive-hard-failure counter and the cap is
    never reached. This must NOT be an infinite loop — the absolute
    ``_PERMISSION_TIMEOUT_S`` deadline has to bound it. Here every attempt is a
    ~15s held sever that never resolves; the loop must eventually return
    ``None`` (fail-ask) once the day-long budget elapses, not spin forever.
    """
    # Each attempt: an established connection held ~15s (> floor) then severed,
    # never a success. The counter resets every time, so only the deadline can
    # stop it. Fake clock advances 15s per attempt + 30s backoff.
    held = claude_native_hook._PERMISSION_HELD_POLL_FLOOR_S + 5.0  # 15s: a held sever
    client = _scripted_client(script=[("severed", held)], monkeypatch=monkeypatch)
    monkeypatch.setattr(native_policy_hook.httpx, "Client", client)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PreToolUse"},
        hook_label="permission",
    )

    assert resp is None, "a never-resolving held-sever spin must fail-ask, not loop forever"
    # It resets the counter every time (never hits the cap of 8), so it ran far
    # more than the cap and stopped only when the ~1-day deadline elapsed.
    assert len(client.calls) > 40, (
        "held severs must reset the cap; the deadline (not the cap) bounds this path"
    )
    # And it is genuinely bounded by the deadline. In this harness only post()
    # advances the fake clock (by ``held``); the backoff sleep is a no-op, so
    # the loop runs ~deadline/held times. (In production the real backoff sleep
    # also elapses, so the real-world count is strictly lower.) Assert the
    # count matches that ceiling — proving the deadline, not an accident, stops
    # it — and stays comfortably below a runaway.
    max_expected = claude_native_hook._PERMISSION_TIMEOUT_S / held + 2
    assert len(client.calls) <= max_expected, "deadline did not bound the reset-forever path"


def test_reattach_waits_out_a_rate_limit_and_re_posts_the_same_elicitation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 429 is sent again after at least its Retry-After, with the same elicitation id.

    The rate limiter turned the request away before the server parked it, so giving
    up would leave the prompt in a terminal no one watches.
    """
    client = _scripted_client(
        script=[("429", 0.0), ("429", 0.0), ("ok", 0.0)],
        monkeypatch=monkeypatch,
        sleep_advances_clock=True,
    )
    monkeypatch.setattr(native_policy_hook.httpx, "Client", client)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PermissionRequest", "tool_name": "Bash"},
        hook_label="claude permission",
    )

    assert resp is not None and resp.status_code == 200
    waits = [later - earlier for earlier, later in itertools.pairwise(client.calls)]
    # Retry-After (7 s) is the floor, with at most 20% jitter on top.
    assert len(waits) == 2 and all(7.0 <= wait <= 7.0 * 1.2 for wait in waits), waits
    assert len({body["_omnigent_elicitation_id"] for body in client.bodies}) == 1


@pytest.mark.parametrize("kind", ["5xx:600", "5xx:3600"])
def test_reattach_caps_a_huge_503_retry_after_at_the_interactive_cap(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A 503 Retry-After far past the 60 s interactive cap holds the prompt at most the cap.

    Policy caps an interactive call's 5xx hint at 60 s (plus up to 20% spread) even
    though the human-answer window is a day long. A 429's hint is honored in full.
    """
    client = _scripted_client(
        script=[(kind, 0.0), (kind, 0.0), ("ok", 0.0)],
        monkeypatch=monkeypatch,
        sleep_advances_clock=True,
    )
    monkeypatch.setattr(native_policy_hook.httpx, "Client", client)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PermissionRequest", "tool_name": "Bash"},
        hook_label="claude permission",
    )

    assert resp is not None and resp.status_code == 200
    waits = [later - earlier for earlier, later in itertools.pairwise(client.calls)]
    cap_s = claude_native_hook._PERMISSION_MAX_RETRY_AFTER_S
    assert cap_s == 60.0
    assert len(waits) == 2 and all(cap_s <= wait <= cap_s * 1.2 for wait in waits), waits


def test_reattach_gives_up_on_a_503_retry_after_past_the_time_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503 whose Retry-After outlasts the time left to answer ends the wait at once."""
    hint_s = int(claude_native_hook._PERMISSION_TIMEOUT_S) + 60
    client = _scripted_client(
        script=[(f"5xx:{hint_s}", 0.0), ("ok", 0.0)],
        monkeypatch=monkeypatch,
        sleep_advances_clock=True,
    )
    monkeypatch.setattr(native_policy_hook.httpx, "Client", client)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PermissionRequest", "tool_name": "Bash"},
        hook_label="claude permission",
    )

    assert resp is None
    assert len(client.calls) == 1
    assert client.clock["t"] < 1.0


def test_reattach_keeps_the_backoff_over_a_short_503_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503's hint is only a floor: a short one never undercuts the grown backoff."""
    client = _scripted_client(
        script=[("5xx:1", 0.0)] * 4 + [("ok", 0.0)],
        monkeypatch=monkeypatch,
        sleep_advances_clock=True,
    )
    monkeypatch.setattr(native_policy_hook.httpx, "Client", client)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PermissionRequest", "tool_name": "Bash"},
        hook_label="claude permission",
    )

    assert resp is not None and resp.status_code == 200
    waits = [later - earlier for earlier, later in itertools.pairwise(client.calls)]
    assert [round(w) for w in waits[:3]] == [1, 2, 4], waits


def test_reattach_ban_after_a_rate_limit_is_final(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the rate limit is waited out: the administrator ban that follows ends the wait."""
    client = _scripted_client(
        script=[("429", 0.0), ("banned", 0.0)],
        monkeypatch=monkeypatch,
        sleep_advances_clock=True,
    )
    monkeypatch.setattr(native_policy_hook.httpx, "Client", client)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PermissionRequest", "tool_name": "Bash"},
        hook_label="claude permission",
    )

    assert resp is None
    assert len(client.calls) == 2


def test_reattach_returns_response_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 2xx on the first try returns immediately (no regression).

    The spin-loop bound must not perturb the happy path: one successful POST
    returns its response without retry.
    """
    monkeypatch.setattr(claude_native_hook.time, "sleep", lambda _s: None)

    class _OkClient:
        calls = 0

        def __init__(self, *, headers: dict[str, str], timeout: object, **_kwargs: object) -> None:
            del headers, timeout

        def __enter__(self) -> _OkClient:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            del json
            type(self).calls += 1
            return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _OkClient)

    resp = claude_native_hook._post_hook_with_reattach(
        url="http://127.0.0.1:8787/v1/sessions/conv_x/hooks/permission-request",
        headers={},
        payload={"hook_event_name": "PreToolUse"},
        hook_label="permission",
    )

    assert resp is not None
    assert resp.status_code == 200
    assert _OkClient.calls == 1


# ── route-turn (first-message model routing) ────────────────────────


def _turn_routing_bridge_dir(tmp_path: Path) -> Path:
    """
    Create a bridge dir whose active session is ``conv_active``.

    :param tmp_path: Per-test temp directory.
    :returns: The bridge directory.
    """
    bridge_dir = prepare_bridge_dir("conv_active", bridge_id="bridge_turn", workspace=tmp_path)
    write_active_session_id(bridge_dir, "conv_active")
    return bridge_dir


def _advertise_turn_router(bridge_dir: Path, *, session_id: str | None = "conv_active") -> None:
    """
    Write a live ``turn_router.json`` advertisement into *bridge_dir*.

    :param bridge_dir: The session's bridge directory.
    :param session_id: Session id to advertise, or ``None`` to omit it so
        the hook has to fall back to the bridge's active session.
    :returns: None.
    """
    import os

    from omnigent.runner.turn_routing import ADVERTISEMENT_FILE

    payload: dict[str, object] = {
        "url": "http://127.0.0.1:54321",
        "token": "turn-token",
        "pid": os.getpid(),
    }
    if session_id is not None:
        payload["session_id"] = session_id
    (bridge_dir / ADVERTISEMENT_FILE).write_text(json.dumps(payload), encoding="utf-8")


def _run_route_turn(
    bridge_dir: Path, payload: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> int:
    """
    Feed *payload* on stdin and run the ``route-turn`` subcommand.

    :param bridge_dir: The session's bridge directory.
    :param payload: The claude ``UserPromptSubmit`` hook payload.
    :param monkeypatch: pytest monkeypatch fixture.
    :returns: The hook process exit code.
    """
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    return claude_native_hook.main(
        ["route-turn", "--bridge-dir", str(bridge_dir), "--harness", "claude-native"]
    )


def test_route_turn_fast_skips_on_the_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A consumed marker short-circuits before any network call.

    This is the re-entrancy guard the replayed prompt relies on: the replay
    re-fires ``UserPromptSubmit``, and a second block would erase it.
    """
    from omnigent.runner.turn_routing import write_turn_routing_marker

    bridge_dir = _turn_routing_bridge_dir(tmp_path)
    _advertise_turn_router(bridge_dir)
    write_turn_routing_marker(bridge_dir, session_id="conv_active", decision_id="d1")

    def _boom(*args: object, **kwargs: object) -> dict[str, object]:
        raise AssertionError("the marker must skip the route-turn round trip")

    monkeypatch.setattr(claude_native_hook, "_route_turn_post", _boom)

    assert _run_route_turn(bridge_dir, {"prompt": "hello"}, monkeypatch) == 0
    assert capsys.readouterr().out == ""


def test_route_turn_blocks_on_a_routed_verdict_without_touching_the_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A routed verdict writes the marker and blocks — and switches nothing.

    Claude's pane is frozen waiting on this very subprocess, so keystrokes
    sent from here would queue behind the block. The runner owns the switch;
    the hook's only job is the marker (its "you owe me a replay" handshake)
    and the block itself.
    """
    from omnigent.runner.turn_routing import MARKER_FILE

    bridge_dir = _turn_routing_bridge_dir(tmp_path)
    _advertise_turn_router(bridge_dir)
    # The live model is read from the statusLine snapshot, never a config file.
    (bridge_dir / "context.json").write_text(
        json.dumps({"model": "databricks-claude-opus-4-8", "context_window_size": 200000}),
        encoding="utf-8",
    )
    sent: dict[str, object] = {}

    def _post(url: str, token: str, body: dict[str, object], timeout: float) -> dict[str, object]:
        sent.update({"url": url, "token": token, "body": body, "timeout": timeout})
        return {
            "action": "route",
            "model": "databricks-claude-sonnet-5",
            "rationale": "short lookup",
            "terminal": True,
        }

    monkeypatch.setattr(claude_native_hook, "_route_turn_post", _post)
    monkeypatch.setattr(
        claude_native_hook,
        "inject_slash_command",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("the hook must not drive tmux")),
        raising=False,
    )

    exit_code = _run_route_turn(
        bridge_dir,
        {"hook_event_name": "UserPromptSubmit", "prompt": "what test runner is this?"},
        monkeypatch,
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert sent["url"] == "http://127.0.0.1:54321/v1/sessions/conv_active/route-turn"
    assert sent["token"] == "turn-token"
    assert sent["body"] == {
        "harness": "claude-native",
        "prompt": "what test runner is this?",
        # Claude's payload carries no turn id, and a blocked prompt starts
        # no turn for the replay to wait out.
        "turn_id": None,
        "model": "databricks-claude-opus-4-8",
    }
    assert (bridge_dir / MARKER_FILE).exists()
    result = json.loads(captured.out)
    assert result["decision"] == "block"
    assert "databricks-claude-sonnet-5" in result["reason"]


def test_route_turn_marks_a_terminal_allow_so_it_stops_asking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A terminal ``allow`` consumes the marker but never blocks the prompt.

    That is the already-routed / already-pinned session: nothing will route
    it again, so later prompts should not pay for the round trip.
    """
    from omnigent.runner.turn_routing import MARKER_FILE

    bridge_dir = _turn_routing_bridge_dir(tmp_path)
    _advertise_turn_router(bridge_dir)
    monkeypatch.setattr(
        claude_native_hook,
        "_route_turn_post",
        lambda *a, **k: {"action": "allow", "terminal": True, "rationale": "already routed"},
    )

    assert _run_route_turn(bridge_dir, {"prompt": "hello"}, monkeypatch) == 0
    assert capsys.readouterr().out == ""
    assert (bridge_dir / MARKER_FILE).exists()


def test_route_turn_keeps_asking_after_a_non_terminal_allow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A non-terminal ``allow`` leaves no marker.

    Routing being off is not permanent — it can be toggled on before the
    next prompt — so the hook must keep asking.
    """
    from omnigent.runner.turn_routing import MARKER_FILE

    bridge_dir = _turn_routing_bridge_dir(tmp_path)
    _advertise_turn_router(bridge_dir)
    monkeypatch.setattr(
        claude_native_hook,
        "_route_turn_post",
        lambda *a, **k: {"action": "allow", "terminal": False, "rationale": "routing is off"},
    )

    assert _run_route_turn(bridge_dir, {"prompt": "hello"}, monkeypatch) == 0
    assert not (bridge_dir / MARKER_FILE).exists()


def test_route_turn_does_not_block_when_the_marker_cannot_be_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    Without a marker on disk the prompt must run, not be blocked.

    The marker is what tells the runner to replay. Blocking without one
    would drop the user's prompt entirely.
    """
    bridge_dir = _turn_routing_bridge_dir(tmp_path)
    _advertise_turn_router(bridge_dir)
    monkeypatch.setattr(
        claude_native_hook,
        "_route_turn_post",
        lambda *a, **k: {"action": "route", "model": "databricks-claude-sonnet-5"},
    )
    monkeypatch.setattr(claude_native_hook, "_write_turn_routing_marker", lambda *_args: False)

    assert _run_route_turn(bridge_dir, {"prompt": "hello"}, monkeypatch) == 0
    assert capsys.readouterr().out == ""


def test_route_turn_falls_back_to_the_bridges_active_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An advertisement with no session id uses the bridge's active session.

    Claude's hook payload carries claude's own session id, never omnigent's,
    so the bridge is the only other place the id can come from.
    """
    bridge_dir = _turn_routing_bridge_dir(tmp_path)
    _advertise_turn_router(bridge_dir, session_id=None)
    urls: list[str] = []

    def _post(url: str, token: str, body: dict[str, object], timeout: float) -> None:
        urls.append(url)
        return

    monkeypatch.setattr(claude_native_hook, "_route_turn_post", _post)

    assert _run_route_turn(bridge_dir, {"prompt": "hello"}, monkeypatch) == 0
    assert urls == ["http://127.0.0.1:54321/v1/sessions/conv_active/route-turn"]


@pytest.mark.parametrize(
    "payload",
    [
        {"prompt": "   "},
        {"prompt": 42},
        {},
    ],
)
def test_route_turn_no_ops_without_a_usable_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: dict[str, object],
) -> None:
    bridge_dir = _turn_routing_bridge_dir(tmp_path)
    _advertise_turn_router(bridge_dir)
    monkeypatch.setattr(
        claude_native_hook,
        "_route_turn_post",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no prompt, no round trip")),
    )

    assert _run_route_turn(bridge_dir, payload, monkeypatch) == 0
    assert capsys.readouterr().out == ""


def test_route_turn_no_ops_without_an_advertisement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    No advertised endpoint means routing is not installed — fail open.
    """
    bridge_dir = _turn_routing_bridge_dir(tmp_path)

    assert _run_route_turn(bridge_dir, {"prompt": "hello"}, monkeypatch) == 0
    assert capsys.readouterr().out == ""


def test_route_turn_no_ops_when_the_endpoint_is_unreachable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A dead loopback endpoint lets the prompt run on the current model.

    The real ``_route_turn_post`` is exercised here (nothing is listening on
    the advertised port), so the fail-open path is the transport's own.
    """
    from omnigent.runner.turn_routing import MARKER_FILE

    bridge_dir = _turn_routing_bridge_dir(tmp_path)
    _advertise_turn_router(bridge_dir)

    assert _run_route_turn(bridge_dir, {"prompt": "hello"}, monkeypatch) == 0
    assert capsys.readouterr().out == ""
    assert not (bridge_dir / MARKER_FILE).exists()


def test_route_turn_falls_open_on_the_ladders_own_request_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    The hook waits ``HOOK_REQUEST_TIMEOUT_S`` for a verdict, and no longer.

    The user-visible cost of a wedged router: the typed prompt sits in the pane
    until this expires. Asserted against the constant rather than a wall clock,
    so the test pins the ladder instead of timing the machine it runs on.
    """
    from omnigent.runner.turn_routing import HOOK_REQUEST_TIMEOUT_S, MARKER_FILE

    bridge_dir = _turn_routing_bridge_dir(tmp_path)
    _advertise_turn_router(bridge_dir)
    seen: list[float] = []

    def _timed_out(url: str, token: str, body: object, timeout: float) -> None:
        del url, token, body
        seen.append(timeout)
        return

    monkeypatch.setattr(claude_native_hook, "_route_turn_post", _timed_out)

    assert _run_route_turn(bridge_dir, {"prompt": "hello"}, monkeypatch) == 0
    assert seen == [HOOK_REQUEST_TIMEOUT_S]
    # Single digits: a fail-open the user waits half a minute for is blocking
    # in practice, whatever the code path says.
    # Must outlast a healthy route (catalog prep + router call), capped at the
    # owner's 15s ceiling.
    assert HOOK_REQUEST_TIMEOUT_S <= 15.0
    # Nothing blocked and nothing marked, so the prompt ran.
    assert capsys.readouterr().out == ""
    assert not (bridge_dir / MARKER_FILE).exists()


def test_build_hook_settings_registers_the_route_turn_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``UserPromptSubmit`` carries the ``route-turn`` command.

    Without it a bare ``omnigent claude --smart-routing`` launch never routes:
    nothing else can see a prompt typed straight into the TUI. It must ride
    the same bridge dir the runner advertises into, name the harness, and
    carry the timeout ladder's outermost budget.
    """
    from omnigent.runner.turn_routing import HARNESS_HOOK_TIMEOUT_S

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_rt", workspace=tmp_path)

    settings = build_hook_settings(bridge_dir, turn_routing=True)
    entries = [
        hook
        for group in settings["hooks"]["UserPromptSubmit"]
        for hook in group["hooks"]
        if "route-turn" in hook["command"]
    ]
    assert len(entries) == 1, "route-turn must be registered exactly once"
    command = entries[0]["command"]
    assert "omnigent.harnesses.claude_native.hook" in command
    assert str(bridge_dir) in command
    assert "claude-native" in command
    assert entries[0]["timeout"] == HARNESS_HOOK_TIMEOUT_S
    # The spike scaffolding this replaced must be gone.
    assert "spike-userprompt" not in json.dumps(settings)


def test_route_turn_ignores_a_marker_another_session_left_in_the_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A ``/clear`` rotation hands this bridge dir to a NEW conversation.

    ``_create_clear_replacement_session`` re-keys the superseded session onto
    ``{id}-cleared`` and gives the new one the same live dir, which
    ``prepare_bridge_dir`` does not wipe the marker from. A bare marker
    therefore stopped every later conversation in the pane from routing its
    first message.
    """
    from omnigent.runner.turn_routing import turn_routing_marker_session, write_turn_routing_marker

    bridge_dir = _turn_routing_bridge_dir(tmp_path)
    _advertise_turn_router(bridge_dir)
    write_turn_routing_marker(bridge_dir, session_id="conv_superseded", decision_id="d0")
    asked: list[str] = []

    def _post(url: str, token: str, body: dict[str, object], timeout: float) -> dict[str, object]:
        del token, body, timeout
        asked.append(url)
        return {"action": "allow", "rationale": "already pinned", "terminal": True}

    monkeypatch.setattr(claude_native_hook, "_route_turn_post", _post)

    assert _run_route_turn(bridge_dir, {"prompt": "hello"}, monkeypatch) == 0
    assert asked == ["http://127.0.0.1:54321/v1/sessions/conv_active/route-turn"]
    # The terminal answer re-keys the marker onto THIS session, so its own
    # later prompts still fast-skip.
    assert turn_routing_marker_session(bridge_dir) == "conv_active"


def test_build_hook_settings_omits_the_route_turn_hook_when_routing_is_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A session that cannot route registers no first-message routing hook.

    Registered unconditionally, every submit of every claude-native session
    paid the hook's routing round trip (25s worst case on a degraded server)
    only to be told the session does not route. The forwarder's status hook and
    the request-phase policy gate stay on ``UserPromptSubmit`` either way.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_off", bridge_id="bridge_off", workspace=tmp_path)

    settings = build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:8787")

    commands = [
        hook["command"]
        for group in settings["hooks"]["UserPromptSubmit"]
        for hook in group["hooks"]
    ]
    assert not any("route-turn" in command for command in commands)
    assert any("evaluate-policy" in command for command in commands)
    assert commands, "the forwarder's own UserPromptSubmit hooks must survive"


def test_route_turn_follows_a_clear_rotation_onto_the_new_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    After ``/clear`` the hook asks — and marks — as the NEW conversation.

    ``turn_router.json`` is written once at launch, so its session id goes
    stale the moment ``_create_clear_replacement_session`` re-keys the pane.
    Reading it made the replacement conversation ask (and fast-skip) under the
    superseded session's id, so the marker the old session wrote silenced it
    and its routing — had any happened — would have been pinned on the wrong
    conversation. The bridge's active session is the live source, exactly as
    the permission hook reads it.
    """
    from omnigent.runner.turn_routing import turn_routing_marker_session, write_turn_routing_marker

    bridge_dir = _turn_routing_bridge_dir(tmp_path)
    _advertise_turn_router(bridge_dir, session_id="conv_active")
    # What the /clear rotation leaves behind: the old session's marker, and the
    # bridge pointed at the replacement conversation.
    write_turn_routing_marker(bridge_dir, session_id="conv_active", decision_id="d0")
    write_active_session_id(bridge_dir, "conv_replacement")
    urls: list[str] = []

    def _post(url: str, token: str, body: dict[str, object], timeout: float) -> dict[str, object]:
        del token, body, timeout
        urls.append(url)
        return {"action": "allow", "rationale": "already pinned", "terminal": True}

    monkeypatch.setattr(claude_native_hook, "_route_turn_post", _post)

    assert _run_route_turn(bridge_dir, {"prompt": "hello"}, monkeypatch) == 0
    assert urls == ["http://127.0.0.1:54321/v1/sessions/conv_replacement/route-turn"]
    assert turn_routing_marker_session(bridge_dir) == "conv_replacement"


@pytest.mark.parametrize("mode", ["form", "url"])
def test_mcp_elicitation_hook_forwards_form_and_returns_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    bridge = prepare_bridge_dir("conv_mcp", workspace=tmp_path)
    write_active_session_id(bridge, "conv_mcp")
    settings = build_hook_settings(bridge, ap_server_url="http://127.0.0.1:8787")
    command = settings["hooks"]["Elicitation"][0]["hooks"][0]["command"]
    assert "elicitation" in shlex.split(command)
    payload = {"mode": mode, "message": "Choose", "requested_schema": {"type": "object"}}
    if mode == "url":
        payload["url"] = "https://example.com/authorize"
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    seen: list[tuple[str, dict[str, object]]] = []
    expected = {
        "hookSpecificOutput": {
            "hookEventName": "Elicitation",
            "action": "accept",
            "content": {"answer": "prod"},
        }
    }

    def post(
        url: str, headers: dict[str, str], body: dict[str, object], label: str, **kwargs: object
    ) -> httpx.Response:
        seen.append((url, body))
        return httpx.Response(200, json=expected)

    monkeypatch.setattr(claude_native_hook, "_post_hook_with_reattach", post)
    assert claude_native_hook.main(["elicitation", "--bridge-dir", str(bridge)]) == 0
    assert seen == [
        ("http://127.0.0.1:8787/v1/sessions/conv_mcp/hooks/claude-elicitation", payload)
    ]
    assert json.loads(capsys.readouterr().out) == expected


@pytest.mark.asyncio
async def test_parent_answer_reaches_native_question_hook(db_uri: str) -> None:
    import asyncio

    async with question_family(db_uri, "claude-native") as family:
        request = asyncio.create_task(
            family.client.post(
                f"/v1/sessions/{family.child_id}/hooks/permission-request",
                json={
                    "tool_name": "AskUserQuestion",
                    "tool_input": {
                        "questions": [{"question": "Color?", "options": [{"label": "Blue"}]}]
                    },
                },
            )
        )
        try:
            await asyncio.wait_for(family.delivered.wait(), 3)
            assert await family.answer() == {"status": "answered"}
            response = await asyncio.wait_for(request, 3)
            assert response.json()["hookSpecificOutput"]["decision"]["updatedInput"][
                "answers"
            ] == {"Color?": "Blue"}
        finally:
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
